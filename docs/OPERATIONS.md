# 运维手册

面向“已经跑起来、现在要长期维护”的人。第一次部署看 README 的“部署”章节。

---

## 1. 日常巡检（1 分钟）

```bash
docker compose ps                          # manager 是不是 Up (healthy)
curl -s http://127.0.0.1:55221/readyz      # 依赖就绪
curl -s http://127.0.0.1:55221/api/host -H "Authorization: Bearer $KEY" | jq .
curl -s http://127.0.0.1:55221/api/maintenance -H "Authorization: Bearer $KEY" | jq '{disk, idle_stop, backups}'
```

看三件事：`readyz` 200、磁盘水位低于 `SANDBOX_DISK_WARN_PERCENT`（默认 80%）、备份时间在一天内。
`/metrics` 里有 `sandbox_manager_backup_age_seconds`，接 Grafana 就能自动告警。

---

## 2. 升级

### 2.1 控制台里点（最省事）

控制台 → 右上“更新”按钮 → 有新版会提示本地/远端 digest → 确认后 manager 自己 pull 并 recreate。
或纯 API：

```bash
curl -s $API/api/update -H "Authorization: Bearer $KEY" | jq '{update_available, local_digest, remote_digest}'
curl -s -X POST $API/api/update -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' -d '{"restart":true}'
```

重启期间接口会断 30–60 秒，正在跑的沙箱**不受影响**（它们是独立容器）。

### 2.2 服务器上手动

```bash
cd /opt/stacks/sandbox-manager    # 或你的 stack 目录
docker compose pull
docker compose up -d
docker compose logs -f manager    # 看到 ready 再 Ctrl-C
```

---

## 3. 回滚

镜像按 digest 不可变，回滚就是“指回旧 digest”：

```bash
docker images ghcr.io/forallcodesouls/sandbox-manager --digests | head
# 挑一个旧 digest，改 compose 的 image 行：
#   image: "ghcr.io/forallcodesouls/sandbox-manager@sha256:<旧digest>"
docker compose up -d
```

数据库结构只会**加列**（`ALTER TABLE ADD COLUMN`），老版本能读新库；但新版本写的列老版本忽略，所以回滚不会炸库。仍建议回滚前先 `POST /api/maintenance/backup`。

沙箱镜像同理：`SANDBOX_IMAGE` 指到旧 tag 或 digest，只影响**之后新建**的沙箱，已有沙箱继续用旧镜像跑。

---

## 4. 备份与恢复演练

### 4.1 打备份

```bash
curl -s -X POST $API/api/maintenance/backup -H "Authorization: Bearer $KEY" | jq .
curl -s -X POST "$API/api/maintenance/backup?full=true" -H "Authorization: Bearer $KEY" | jq .
```

- 纯库备份：`sandbox-YYYYMMDDTHHMMSSZ.db`，只含元数据（沙箱记录、密钥哈希、快照索引、任务）。
- 完整包：`bundle-*.tar.gz`，含 db + 录制 + 快照归档 + 审计日志 + TLS 证书。
- 每份都配 `.sha256` 旁车，`GET /api/maintenance/backups/{name}` 下载时响应头也带 `X-SHA256`。
- 轮转：保留 `SANDBOX_BACKUP_KEEP`（默认 7 份）+ 总字节上限 `SANDBOX_BACKUP_MAX_BYTES`（默认 10 GiB），超了从最旧的删。

### 4.2 恢复（换机器 / 容器炸了）

```bash
# 1) 停 manager，拿到旧数据卷
docker compose down
docker volume ls | grep manager-data

# 2) 起一个一次性容器，把备份塞回卷里
docker run --rm -v sandbox-manager_manager-data:/data \
  -v /path/to/backup:/backup:ro alpine sh -c \
  'cp /backup/sandbox-2026*.db /data/sandbox.db && chown 0:0 /data/sandbox.db'

# 3) 起回来
docker compose up -d
curl -s $API/readyz
```

完整包里还有 `snapshots/` 和 `recordings/`，解到对应卷（`sandbox-manager-snapshots`）才能把快照恢复功能也带回来：

```bash
tar -xzf bundle-2026*.tar.gz -C /tmp/restore
docker run --rm -v sandbox-manager-snapshots:/snaps -v /tmp/restore:/r:ro alpine \
  sh -c 'cp -a /r/snapshots/. /snaps/'
```

恢复后务必跑一遍：

```bash
curl -s $API/api/audit/verify -H "Authorization: Bearer $KEY" | jq .
curl -s $API/api/maintenance/backups -H "Authorization: Bearer $KEY" | jq '.count'
```

`audit/verify` 里 `legacy` 是哈希链上线前的历史行数，正常；`ok=false` 才说明库被外部改过。

### 4.3 审计 JSONL 的文件名是合同

`SANDBOX_AUDIT_JSONL`（默认 `/data/audit.jsonl`）按 `SANDBOX_AUDIT_JSONL_MAX_BYTES`（默认 32 MiB）滚动成
`.1` … `.4`，最旧的被丢掉，所以磁盘占用上界是 5 份。出事后大家会 `tail -f` 第一个路径，因此有两件事 1.9.10 之前是坏的：

- **滚动之后 `/data/audit.jsonl` 必须还在**。旧实现在改名之后继续用同一个追加句柄写，新行全进了 `.1`，
  `audit.jsonl` 反而消失，而且下一次尺寸检查直接失败 → 再也不会滚动，`.1` 一直涨。现在滚动完就关句柄重开。
- **文件被删掉/被外部 logrotate 移走时，进程自己重建**。不用重启，下一次写就把文件建回来。

自查一行就够：

```bash
ls -l /data/audit.jsonl*        # 应看到 audit.jsonl + 若干 .1 .2 .3 .4，每个都不超过上限
```

### 4.4 审计锚点：链被整体重算过时怎么读

`audit.anchor` 是数据库旁边的一行 JSON：

```json
{"v":1,"ts":1798122749,"id":1734,"hash":"572ae711…"}
```

它每 `SANDBOX_AUDIT_ANCHOR_SECONDS`（默认 30 秒）覆盖一次，写的时候是 tmp + rename，所以读到的永远是完整的一行。
它不在 sqlite 里，这就是全部价值：把表里的 `prev`/`hash` 全部重算一遍的人，不会顺手改写这个文件。

```bash
python3 scripts/sandboxctl.py audit            # 退出码 0 = 两边都过得去
python3 scripts/sandboxctl.py audit --strict   # 没有锚点也算失败（新装的机器上先跑一次再加 --strict）
python3 scripts/sandboxctl.py audit --json | jq .anchor
```

怎么读那六种 `anchor.state`：

| state | 含义 | 该做什么 |
| --- | --- | --- |
| `match` | 锚点指的那一行还在，哈希也对得上 | 没事 |
| `mismatch` | 那一行的哈希和锚点记的不一样 | 表被重算过：把 `/data` 整卷拷走留证，别再在旧机上继续操作，换机器恢复干净备份 |
| `behind` | 锚点比表还新 | 数据库被换成了旧备份（或从别的机器搬来了旧库），按备份恢复流程走一遍 |
| `trimmed` | 锚点那一行被 `SANDBOX_AUDIT_LIMIT` 裁掉了 | 正常，长跑的机器都会这样；不是结论 |
| `missing` | 还没写出来（第一次批量刷盘之前），或被删了 | 新机器上正常；跑了一阵还是 `missing` 就查 `errors` 与目录权限 |
| `disabled` | `SANDBOX_AUDIT_ANCHOR=off` | 有意关的就没关系，但「校验链条」只剩链自己 |

两条容易误读的：
- `mismatch` 不等于「有人进来了」，它只说明**链的头**和当时落盘的值不同；先查有没有人手改库、有没有拿旧库覆盖。
- 锚点是「当时存在过」的证明，不是「内容没变」的证明：只改字段、不动 `hash` 列的编辑由链来抓，这两者是分工，不是互相替代。

### 4.5 演练建议

每季度做一次：起一台临时机器 → 用最新 bundle 恢复 → 建一个沙箱 → 跑 `echo ok` → 销毁。全程 10 分钟，能提前发现“备份在但恢复不了”的问题。

---

## 5. 迁移到新服务器

1. 新机装 docker + compose，拉同一份 `compose.dockge.yaml`。
2. 老机 `POST /api/maintenance/backup?full=true`，把 `bundle-*.tar.gz` 拷过去。
3. 新机按 4.2 恢复 db + snapshots 卷。
4. `.env` 里 `SANDBOX_API_KEY` 保持不变（key 哈希在库里，换 key 会导致所有调用方 401）。
5. 域名/端口切换后，旧机 `docker compose down` 再删卷。

如果配了 `SANDBOX_S3_BUCKET`，更省事：新机填同一个 bucket，快照记录里的 `remote` 还在，旧机打的快照在新机上直接 `restore` 就行——本地档不存在会自动从 S3 回拉（见 README 7.10）。

注意：**沙箱本身不迁移**。沙箱是容器 + 两个卷，跨机器搬需要 `docker save` / 卷打包，成本高；更实际的做法是新机重建，需要保留的东西在旧机上先 `snapshot`，把 tar 拷过去再 `restore` 到新沙箱。

### 5.1 克隆自检（真机 2 分钟）

`tests/test_e2e.py` 跑在假引擎上，能验证接口和卷的分配，但**验证不了归档里的字节**（假引擎把卷做成软链接镜像，tar 只能存到链接本身）。上线后按下面三步在真 daemon 上过一遍，克隆这条路就算真正验收了：

```bash
# 1) 一个装了东西的源沙箱 + 一份快照（把 KEY 和 IP 换成自己的）
SRC=$(curl -s -X POST http://IP:55221/api/sandboxes \
  -H "Authorization: Bearer KEY" -H 'Content-Type: application/json' \
  -d '{"name":"clone-src","ttl_seconds":900}' | python3 -c 'import json,sys;print(json.load(sys.stdin)["id"])')
curl -s -X PUT "http://IP:55221/api/sandboxes/$SRC/files?path=marker.txt" \
  -H "Authorization: Bearer KEY" --data-binary 'cloned bytes'
SNAP=$(curl -s -X POST "http://IP:55221/api/sandboxes/$SRC/snapshots" \
  -H "Authorization: Bearer KEY" -H 'Content-Type: application/json' \
  -d '{"label":"smoke"}' | python3 -c 'import json,sys;print(json.load(sys.stdin)["id"])')

# 2) 克隆
NEW=$(curl -s -X POST "http://IP:55221/api/sandboxes/$SRC/clone" \
  -H "Authorization: Bearer KEY" -H 'Content-Type: application/json' \
  -d "{\"snapshot_id\":\"$SNAP\",\"name\":\"clone-dst\",\"ttl_seconds\":900}" \
  | python3 -c 'import json,sys;print(json.load(sys.stdin)["id"])')

# 3) 归档的字节必须原样到位
curl -s "http://IP:55221/api/sandboxes/$NEW/files?path=marker.txt" -H "Authorization: Bearer KEY"
# 期望输出: cloned bytes
```

克隆出来如果不带源的东西（文件 404），先看 `docker logs` 里 `restored ... into ...` 那行的归档路径对不对——克隆是从**源沙箱的快照目录**取档，不是新沙箱的。

---

## 6. 容量与限额

| 资源 | 相关开关 | 建议 |
|---|---|---|
| 同时在线沙箱 | `SANDBOX_MAX_TOTAL`（默认 20） | 按 `内存 / 单沙箱内存` 估，留 20% 余量 |
| 单沙箱资源 | `SANDBOX_DEFAULT_CPUS` / `MEMORY` / `PIDS` | 默认 1 核 1g 256 pids，跑编译可提到 2g。**1.9.0 起不用猜**：卡片上点「建议」，弹窗给实测峰值与「重建该开多少」（核数 / 内存 / TTL / 置信度），点「按这个建一个」把数字填进新建框（只填表、不提交，也不会动正在跑的那一台）；命令行等价物是 `sandboxctl.py profile <id>`。弹窗里三行差值（省/多/持平）就是「要不要动配额」的判断依据：**多**出来的一般是它曾经贴着上限跑，下次重建别再用这一档；**省**下来的可以放心缩。习惯键盘的用命令面板：`Ctrl/⌘+K` 输入「建议」，选中「按建议重建 · <名字>」回车，跳过弹窗直接进填好的新建框 |
| 镜像层占用 | `SANDBOX_KEEP_IMAGES`（默认 2） | 每次 CI 出新镜像都会堆一层，2 周跑一次 `prune`。**1.8.7 起只删「没人用」的旧标签**：默认镜像、模板镜像、任何沙箱正在用的镜像一律保护，`KEEP_IMAGES` 数不到它们头上；`prune` 响应里的 `stale_image_tags` 就是真正会被 untag 的清单，按从旧到新排列，先 `?dry_run=true` 看一眼再动手 |
| 快照 | `SANDBOX_SNAPSHOT_MAX_BYTES` / `TTL` | 单档 2 GB 上限，30 天过期 |
| 宿主上的残留卷/网络 | `prune` / 手工 `docker volume rm` | 1.8.8 起删除沙箱不会因为卷被占用而失败，被拒的卷会留在宿主上并在日志与 `sandbox_leftovers` 告警里点名；`GET /api/maintenance/drift` 的「无主卷」就是它们的总账 |
| 备份 | `BACKUP_KEEP` / `BACKUP_MAX_BYTES` | 7 份 / 10 GiB，按库大小调整 |
| 录制 | `RECORD_TTL` / `RECORD_KEEP` | 7 天 / 200 个 |
| 指标历史 | `SANDBOX_HISTORY_INTERVAL` / `POINTS` | 只在内存里，720 × 20 秒 ≈ 4 小时，几十 KB；嫌吵设 0 |
| 健康巡检 | `SANDBOX_HEALTH_INTERVAL` | 每 60 秒只 inspect 一台（最久没查的），结论存内存、上限 512 条；0 = 关巡检，卡片不再有健康 chip |

磁盘告警时优先 `POST /api/maintenance/prune {"images":true,"snapshots":true,"dry_run":true}` 看能回收多少，再决定真删。

---

## 7. 排查手册

| 现象 | 先看 | 常见原因 |
|---|---|---|
| 控制台打不开 | `docker compose ps`、`docker compose logs manager` | manager 没起；55221 被占；防火墙 |
| 一直 401 | key 有没有多余空格、是不是用了旧 key | 换 key 后旧 key 立即失效 |
| 建沙箱 500 | `GET /api/logs?tail=120` | 拉不到镜像（GHCR private / 网络）；磁盘满 |
| 建沙箱 409 | `GET /api/sandboxes` | 到 `SANDBOX_MAX_TOTAL` 或 key 配额 |
| exec 超时 | 调 `timeout` 或 `SANDBOX_EXEC_MAX_TIMEOUT` | 死循环、装包太慢 |
| 上传 413 | `SANDBOX_MAX_TRANSFER_BYTES` | 默认 32 MB |
| 反代 502 | `GET /api/sandboxes/{id}` 看状态、日志 | 沙箱里服务没起；`network=none`；端口写错 |
| 快照 restore 后文件没变 | `restore` 会重启容器，等 3–5 秒 | 还在跑；快照选错沙箱 |
| 备份 verify 报哈希不符 | 文件被改/传坏 | 重新打一份，别用这份 |
| `readyz` 503 | `GET /api/logs` | DB 锁、卷权限、docker socket 不可用 |
| 沙箱列表里有，但 exec/file 全 404 | `POST /api/maintenance/reconcile` | 容器被人删了（漂移），见 7.1 |
| 删沙箱返回 200/204，但日志里有 `host leftovers not cleaned yet` | `docker volume ls -qf name=sbx-`、`GET /api/maintenance/docker`、`GET /api/maintenance/drift` | 卷还被别的容器占着（预删快照助手、崩过一轮的 restore/clone 助手）。**1.8.8 起删沙箱一定成功**：记录照删、容器照删，只剩卷/网络留在宿主上，警告与 `sandbox_leftovers` 告警各一条；等占用方消失后再 `prune` 或删卷 |
| 分享链接报 404 但没过期 | `GET /api/sandboxes/{id}/shares` 看 `state` | 被人撤了（`revoked`），或者沙箱已删 |
| 分享链接报 410 | 同上，看 `expires_at` | 过期了；重发一条，别把 TTL 设成 0 |

### 7.1 exec 一直 404，但沙箱明明在列表里

这是**漂移**：数据库里还有那行记录，docker 里那个容器已经不在了。常见于有人手动 `docker rm -f`、`docker system prune`、或宿主重启后容器没起来。

先看，不动：

```bash
curl -s -X POST "$API/api/maintenance/reconcile" -H "Authorization: Bearer $KEY" | jq .
```

`missing` 里列出「有记录、没容器」的沙箱；`orphan_containers` / `orphan_volumes` 是反过来「有容器/卷、没记录」。

确认要清掉再修（**会删卷，卷里的数据回不来**）：

```bash
curl -s -X POST "$API/api/maintenance/reconcile?repair=true" -H "Authorization: Bearer $KEY" \
  | jq '{drifted, repaired, repair_incomplete, repair_detail}'
```

三个字段别读混（1.9.22–1.9.24 起）：

| 字段 | 含义 |
|---|---|
| `repaired` | 这轮**跑过**修复（布尔）。`true` 不等于「修好了」，它只说清扫动作被执行过 |
| `repair_incomplete` | 还有活没干：docker 中途没响应、某个东西删不掉。看到它就别急着说干净 |
| `repair_detail` | `{rows, containers, volumes, skipped}`——删掉的记录 / 容器 / 卷逐个列名，`skipped` 是没干成的原因（人话） |

所以要判断「现在到底干净了没有」，看 `repair_incomplete`；想知道「刚才删了什么」，看 `repair_detail`。

还有一类不是「没删干净」而是「没看清」：`unread`（1.9.28 起）是 docker 答不出来的记录条数。这些记录保留不删，
但 `drifted` 会因它变真，控制台那行会写「N 条记录没查成（docker 报错），按现状算」。连续几轮都非 0，说明是 daemon
本身不稳，而不是宿主脏——先去查 docker，再谈修复。

```bash
curl -s "$API/api/maintenance/drift?fresh=true" -H "Authorization: Bearer $KEY" \
  | jq '{unread, drifted, missing: (.missing | length)}'
```

### 7.1b 「到底能不能连上 dockerd？」（1.8.0 起）

`/api/sandboxes` 全空、维护页一片 `—` 的时候，先分清是「没沙箱」还是「连不上引擎」：

```bash
python3 scripts/sandboxctl.py docker
# docker ok via /var/run/docker.sock
#   engine 27.3.1  api 1.47
#   3 containers · 9 images · 14 volumes
curl -s "$API/api/maintenance/docker" -H "Authorization: Bearer $KEY" | jq '{ok, reason, version}'
```

这条路径**不经 docker SDK**（`app/dockerapi.py`，标准库 `http.client` + `AF_UNIX`），所以它给出的
`reason` 比 SDK 的报错更直白：`does not exist`（没挂 socket）／`cannot connect … PermissionError`
（socket 挂了但当前用户不在 `docker` 组）／`timed out`（引擎卡住）。连不上时 CLI 退出码 3，可以直接塞进定时任务。

`sandboxctl.py docker` 与 manager 现在走的是**同一套**客户端。

**1.8.6 起只有一种实现**：`app/dockerapi.py`（标准库 `http.client` + `AF_UNIX`），覆盖建/启/停/删、exec、
文件归档、卷/网络/镜像、快照编排、更新检查、浏览器终端（升级劫持）。`docker` 包已从
`requirements.txt` / `requirements.lock` 删除，镜像里根本没装。

`SANDBOX_DOCKER_CLIENT` 这个环境变量**还在，但没有分支了**：填 `sdk` 或 `api` 行为完全一样，只在
`/api/info` 里原样回显。留着它只为两件事——老的 `docker-compose.yml` / `.env` 不因为多一个键报错，
以及升级后能一眼看出对面跑的是哪一版配置。真正的判据仍是 `/api/info` 的 `version`。

排错时的三个信号：

- 日志里出现 `ModuleNotFoundError: No module named 'docker'` → 有调用点漏改了，不是配置问题，回滚镜像；
- 报 `… is not migrated to the api client yet`（501）→ 某条 docker-py 参数没有对应翻译，属于**该补的洞**，
  用例在 `tests/test_dockerapi.py`；
- `docker_client` 回显值与预期不符 → 说明 `.env` 还是老配置，无害，但别拿它当版本依据。

1.8.2 起 `api` 档已经覆盖**命令执行与文件读写**：`exec_create` / `exec_start`（含 `demux` 帧解复用）/
`exec_inspect` 与 `put_archive` / `get_archive` 都由 `app/dockerapi.py` 直接说 docker 协议，归档是流式读写的，
不会把整包 tar 读进内存。

1.8.3 起再加上**容器生命周期与镜像**：`containers.create/run`（docker-py 那套 `volumes={名: {bind, mode}}`、
`ports={port: (ip, host_port)}`、`mem_limit`、`nano_cpus`、`tmpfs`、`log_config`、`init` 等参数，
在 `app/dockercompat.py` 里显式翻译成 docker 的 `HostConfig`），`start/stop/kill/remove/wait/reload`，
`volumes.create/get/remove`，`networks.create/get/remove`，`images.pull/remove`。

两个必须知道的坑（都写在代码注释里）：
- `images.pull` 的失败**不在 HTTP 状态码里**——dockerd 先回 200，然后把 `{"error": …}` 塞进进度流。
  所以「拉取成功没有」只能靠读完这条流来判断，自研客户端会把这条流消费掉并在遇到 `error` 时抛异常。
- `wait` 的 HTTP 请求会被 dockerd 一直挂着，这里的超时是**唯一**需要放宽的地方（其余调用 30s）。

1.8.4 起连**快照编排与更新检查**也走门面，`snapshots.py` / `update.py` 里已经没有任何 `import docker`：

- 快照助手容器要挂着被快照容器的卷跑，所以 `volumes_from=[…]` 被翻译成 `HostConfig.VolumesFrom`；
  `containers.run(remove=True)` 翻译成 `HostConfig.AutoRemove`，由 dockerd 在助手退出后自己清理。
- 「有没有新版本」不再靠 `docker-py` 的 `images.get_registry_data()`，而是直接
  `GET /distribution/<镜像>/json` 读 `Descriptor.digest`：**一次约 1 KB 的请求**，不下载任何 layer。
  自研侧的 `images.get_registry_data(ref).id` 就是那个摘要，`.attrs["RepoDigests"]`
  也一并给出来，所以两种客户端下 `local_digest` / `remote_digest` 读到的东西形状一致。
- 两族异常别名（`ENGINE_ERRORS` / `NOT_FOUND_ERRORS`）只在 `app/dockercompat.py` 定义一次，
  `sandbox.py` / `snapshots.py` / `update.py` 都从那里取。1.8.6 删掉 `docker` 包时这两个元组如期收缩成
  `(DockerAPIError,)` / `(NotFound,)`，**调用点一行都没改**——当初留这层别名就是为了这一刻。
- `container.logs()` 的默认 `tail` 改回「全部」（`tail=all`），与 `docker-py` 的默认一致——
  快照失败时要把助手容器的完整日志取回来看，截断会漏掉出错原因。

1.8.5 起**浏览器终端**也不再需要 SDK。`docker exec -it` 的本质是一次 HTTP 升级：

```
POST /exec/<id>/start HTTP/1.1
Host: docker
Connection: Upgrade
Upgrade: tcp
Content-Length: <n>

{"Detach": false, "Tty": true}
```

引擎回 `101 UPGRADED` 之后，这条连接**就不再是 HTTP**，而是一根双向字节管道。`http.client`
把升级后的 socket 藏在响应对象内部、没有受支持的取回方式，所以 `app/dockerapi.py` 里这一段是手写的：
自己建 AF_UNIX socket、自己拼请求头、自己读到 `\r\n\r\n` 为止、自己解析状态行。

三个容易踩的点，注释里都写了：

- **升级头后面可能已经跟着数据。** dockerd 有时把终端第一帧和 101 头塞进同一个包，一次 `recv(4096)`
  就会连头带数据一起读进来。`HijackedSocket` 把多出来的字节存成待吐缓冲，`recv()` 先还这个缓冲；
  丢了它，终端开头几个字符会凭空消失。
- **底层句柄叫 `_raw`，不叫 `_sock`。** `terminal.py` 里那句 `getattr(sock, "_sock", sock)` 是给 SDK 的
  `socket.SocketIO` 准备的解包。我们的对象**故意不提供** `_sock`，解包结果还是它自己，缓冲层不会被绕过。
- **读超时改成 1 秒。** 终端靠 `recv` 超时判断"没新输出但会话还在"，默认 30 秒会让光标卡半分钟。

另外 `exec_create` 必须带 `AttachStdin`（1.8.5 补上）：不带它往 stdin 写字节，引擎会拒绝。

1.8.6 把默认值翻成 `api`、删掉依赖，并且是**在没有 `docker` 包的 venv 里**把全部用例跑绿的
（e2e 459、契约 125、CLI 42、job_resume 16、path_guard 20）——这一条很重要，它证明「跑绿」不是因为
SDK 还躺在那儿兜底。

翻默认值当轮还抓到四个只有在 `api` 档才会撞上的洞（SDK 一直在替我们兜着，所以八版都没暴露）：

| 症状 | 触发路径 | 处理 |
| --- | --- | --- |
| `AttributeError: '_Network' object has no attribute 'connect'` | 打开 `/p/{id}/{port}/` 端口反代，manager 要把自己接进 `sandbox-net` | 门面补 `_Network.connect()`，底层 `POST /networks/<n>/connect` |
| `501 volumes.list(names=…)` 之外的 `networks.list(names=[…])` 直接 501 | 建每个沙箱都会先 `_ensure_shared_network()` | `names=` 按 docker-py 语义在客户端过滤 |
| 建沙箱/做快照时报 `501` 或 `AttributeError: 'dict' has no attribute 'attrs'` | `volumes.list()` / `images.list()` / `networks.list()` 返回了裸 dict | 三个 `list()` 统一包成对象（`.attrs`/`.name`/`.remove()` 可用） |
| 清理悬空镜像直接 501 | `prune()` 走 `images.prune(filters={"dangling": True})` | 补 `image_prune`，并把 `filters` 统一编码成 `{"key": ["value"]}` |

最后一条是**语义级**差异而不是缺方法：docker 的 `filters` 查询参数要求每个值是**字符串数组**，
docker-py 会替你 `str()` 一遍并包成列表；我们直接 `json.dumps` 就会把 `true` 发成布尔、把 `"a=b"`
发成字符串，daemon 的回答是 500。现在 `DockerAPI._filter_query()` 统一做这层归一化，
`{"dangling": True}` 与 `{"label": "app.sandbox.managed=true"}` 都与 SDK 同义。

如果升级后想专门验证 exec 这条路：控制台里跑一次 `uname -a`，再传/下一个文件，
不报 501 就是走通了自研客户端（已经没有 `sdk` 档可退回，出问题时回滚镜像版本）。

控制台「维护」面板里有同样的两个按钮：「自检漂移（只看）」「修复漂移」。

想让它自己发现：`SANDBOX_DRIFT_CHECK=300`（默认，秒）会在 GC 循环里每 5 分钟对账一次，发现漂移就往告警 webhook 发一条。`SANDBOX_DRIFT_AUTOREPAIR=true` 才会自动修——默认关，因为修 = 删数据。

这条告警（1.7.0 起）不只报数，还报**是谁**：

```json
{
  "ts": 1798072785, "iso": "2026-12-24T00:39:45Z", "node": "local",
  "event": "drift",
  "sandboxes": 7,
  "missing": 1,
  "orphan_containers": 0,
  "orphan_volumes": 1,
  "missing_ids": ["0060d47719c2"],
  "missing_names": ["sbx-0060d477-0060"],
  "orphan_container_names": [],
  "orphan_volume_names": ["sbx-aaaa1111-vol"],
  "repaired": false
}
```

字段含义：`missing` / `orphan_*` 是**总数**（给 Grafana 画图、给抑制规则用），带 `_ids` / `_names` 的数组是**样本，最多 5 条**（给手机上看告警的人直接认出是哪台）。样本截断不会影响总数。

去重不再按「事件名 30 分钟一次」，而是按**这一批受害者**：同一个沙箱缺容器只通知一次；30 分钟窗口里又少了第二个沙箱，那是新事故，立刻再发一条。这样既不会被同一台机器刷屏，也不会把新故障压掉。

`/metrics` 里的 `sandbox_manager_drift_*` 读的是上次巡检结果（含 `missing_ids` 样本，只用于控制台展示，不进 Prometheus 标签——标签会炸基数），不会拖慢 scrape。

抓 traceback 的神器：

```bash
curl -s "$API/api/logs?tail=120" -H "Authorization: Bearer $KEY" | jq -r .text | tail -40
```

### 7.1b 分享链接泄漏了怎么办（1.7.0 起）

**先撤，再查，最后决定要不要重建沙箱。** 三条命令按顺序：

```bash
API=http://127.0.0.1:55221; SID=sbx_xxx

# 1) 看现在有哪几条、谁撤的、什么时候发的
curl -s "$API/api/sandboxes/$SID/shares" -H "Authorization: Bearer $KEY" | jq .

# 2) 只废漏出去的那条（id 从上面拿），别人手上的照常能用
curl -s -X DELETE "$API/api/sandboxes/$SID/shares/1a2b3c4d" -H "Authorization: Bearer $KEY"

# 3) 拿不准是哪条、或者已经乱了：全撤
curl -s -X DELETE "$API/api/sandboxes/$SID/share" -H "Authorization: Bearer $KEY"
```

撤完立刻做三件事：

1. `GET /api/sandboxes/$SID` 看 `last_activity`——如果在泄漏窗口里有人用过，把它当成「别人进过这台机器」处理：`sbx snap $SID --label before-incident` 留证，再决定重建。
2. `GET /api/audit?actor=&status=4xx` 看不出分享调用（审计只记 `/api/*`，`/api/share/*` 也在里面，但 actor 是 `share`），按时间段扫一遍异常。
3. 沙箱里可能有落地的凭据（git token、云 key）：**换掉，而不是删掉**。撤链接只是关门，不清理屋子。

注意：库里只有哈希，所以**撤销之后无法再展示这条链接**——不需要它，也别想 `jq` 出来。要重新给同一个人，就 `POST .../share?...&label=for-alice` 发一条新的。

### 7.1c 快照「没了」，但我没删（1.7.2 起；1.7.4 起可拉回）

不求人也行，命令行一条：

```bash
python3 scripts/sandboxctl.py snapshot list --due      # 哪些要被删
python3 scripts/sandboxctl.py snapshot repair --dry-run # 哪些本地文件丢了但能救
python3 scripts/sandboxctl.py snapshot repair           # 真去拉
```

快照不是永久物，`SANDBOX_SNAPSHOT_TTL`（默认 30 天）到期后由 GC 线程删掉，
`SANDBOX_SNAPSHOT_TTL=0` 才是永久。别猜——直接问系统的保留计划：

```bash
curl -s "$API/api/maintenance/snapshots" -H "Authorization: Bearer $KEY" \
  | jq '{policy, due_count, rows: [.items[] | {id, sandbox_name, expires_in, due, local_present}]}'
```

- `expires_in` 是**带符号的秒数**：正数是还剩多久，负数是已经过期待清（下一次 GC 就删）。
- `local_present: false` 且 `remote: null` 的那一行才是真的没了；有 `remote` 的还能从 S3 回滚。
- 控制台「维护」弹窗同一份数据，表格里到期时间是红色就是明天就没有了。急着腾空间就点「只清到期快照」，
  不用等 GC 周期。

**本地文件丢了但有远端（1.7.4 起）**：表格里标「（仅远端）」的行，以前只有「把它 restore 一次」这一个
土办法——那会把线上工作区一起回滚，代价远大于「补个文件」。现在有对症的动作：

```bash
# 只报数不下载
curl -s -X POST "$API/api/maintenance/snapshots/repair?dry_run=true" -H "Authorization: Bearer $KEY" \
  | jq '{checked, would_pull, unrecoverable}'

# 真去拉（可加 &id=<snap_id> 只处理一份），拉回来会比对库里的 sha256
curl -s -X POST "$API/api/maintenance/snapshots/repair" -H "Authorization: Bearer $KEY" \
  | jq '{repaired_count, bytes_recovered, unrecoverable}'
```

它**不重启容器、不改数据库**（行里本来就有 `path`/`sha256`/`remote`，缺的只是文件），所以可以重复执行：
健康行一律跳过，第二次调用是空转。校验不过的副本会被立刻删掉并以 `unrecoverable` 返回原因——一份验不了的
tar 比没有更危险。控制台「维护 → 快照保留」里的「拉回丢失副本」按钮是同一个调用（没有丢文件时是灰的）。

**老快照没有校验和（1.7.5 起）**：1.7.0 之前的行 `sha256` 是空的，这类行既不显示「已签名」，`repair` 拉回来
也没法比对。补算是纯本地读一遍归档、只写摘要列，不动文件也不碰容器：

```bash
python3 scripts/sandboxctl.py snapshot digest --dry-run  # 只算不写，看要补几份
python3 scripts/sandboxctl.py snapshot digest            # 真写回
curl -s -X POST "$API/api/maintenance/snapshots/digest?dry_run=true" -H "Authorization: Bearer $KEY" \
  | jq '{checked, already_sealed, sealed_count, missing}'
```

- 已经有摘要的行一律跳过（**绝不覆盖**），所以重复执行安全，也不会把后来被篡改的文件盖成"合法"。
- 本地文件不在了的未签名行会进 `missing`，理由里会让你先 `repair`——补算救不了没有的文件，此时 CLI 退出码 3。
- 控制台「维护 → 快照保留」里出现「N 份无校验和（可补算）」时，「补算摘要」按钮才亮。

想彻底避免这件事：要留证的快照先在 `PATCH /api/sandboxes/{id}` 备注里写清楚，或者把
`SANDBOX_SNAPSHOT_TTL` 调大；`SANDBOX_SNAPSHOT_ON_DELETE=true` 只是「删沙箱时自动打一份」，
**不**豁免保留期。

### 7.2 下载文件报 400「resolves to …, outside /workspace and /home/sandbox」

这是路径守卫在干活，不是 bug。它说明你请求的那个路径在容器里最终指向了根外——通常是沙箱里有人建了链接：

```bash
# 看看到底指到哪
docker exec -u sandbox <容器名> realpath /workspace/out
```

真要用链接，就把它指回根内：

```bash
docker exec -u sandbox <容器名> ln -sfn /workspace/real-dir /workspace/out
```

不想让它跟着链接走，直接删掉链接再按真实路径访问：

```bash
docker exec -u sandbox <容器名> rm /workspace/out
```

守卫用的是容器自己的 `realpath`；镜像里没有这个命令时会退化成字面路径（等于不拦），
所以看到这条 400 反而说明拦截生效了。

---

## 8. 安全维护清单（每月）

- [ ] `SANDBOX_API_KEY` 不是默认/示例值（`.env.example` 里是占位符，必须换）
- [ ] 公网 55221 前面有 TLS（`SANDBOX_TLS=true` 或 Nginx/Caddy）
- [ ] 按需限制来源 IP，或只在内网/VPN 暴露
- [ ] `SANDBOX_HARDEN_EGRESS=true`（默认），确认沙箱访问不到宿主和内网
- [ ] 跑一次 `GET /api/audit/verify`，`ok=true`
- [ ] 过一遍所有沙箱的分享链接：`GET /api/sandboxes/{id}/shares`，`active` 但不该存在的全撤掉
- [ ] `docker images` 没有堆几十个旧 tag
- [ ] 备份能下载、能过 `verify`
- [ ] `pip-audit` / Trivy 的 CI 结果是绿的（仓库 Actions 里看）
