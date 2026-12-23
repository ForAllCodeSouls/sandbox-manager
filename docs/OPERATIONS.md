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

### 4.3 演练建议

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
| 单沙箱资源 | `SANDBOX_DEFAULT_CPUS` / `MEMORY` / `PIDS` | 默认 1 核 1g 256 pids，跑编译可提到 2g |
| 镜像层占用 | `SANDBOX_KEEP_IMAGES`（默认 2） | 每次 CI 出新镜像都会堆一层，2 周跑一次 `prune` |
| 快照 | `SANDBOX_SNAPSHOT_MAX_BYTES` / `TTL` | 单档 2 GB 上限，30 天过期 |
| 备份 | `BACKUP_KEEP` / `BACKUP_MAX_BYTES` | 7 份 / 10 GiB，按库大小调整 |
| 录制 | `RECORD_TTL` / `RECORD_KEEP` | 7 天 / 200 个 |
| 指标历史 | `SANDBOX_HISTORY_INTERVAL` / `POINTS` | 只在内存里，720 × 20 秒 ≈ 4 小时，几十 KB；嫌吵设 0 |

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

### 7.1 exec 一直 404，但沙箱明明在列表里

这是**漂移**：数据库里还有那行记录，docker 里那个容器已经不在了。常见于有人手动 `docker rm -f`、`docker system prune`、或宿主重启后容器没起来。

先看，不动：

```bash
curl -s -X POST "$API/api/maintenance/reconcile" -H "Authorization: Bearer $KEY" | jq .
```

`missing` 里列出「有记录、没容器」的沙箱；`orphan_containers` / `orphan_volumes` 是反过来「有容器/卷、没记录」。

确认要清掉再修（**会删卷，卷里的数据回不来**）：

```bash
curl -s -X POST "$API/api/maintenance/reconcile?repair=true" -H "Authorization: Bearer $KEY" | jq .repaired
```

控制台「维护」面板里有同样的两个按钮：「自检漂移（只看）」「修复漂移」。

想让它自己发现：`SANDBOX_DRIFT_CHECK=300`（默认，秒）会在 GC 循环里每 5 分钟对账一次，发现漂移就往告警 webhook 发一条。`SANDBOX_DRIFT_AUTOREPAIR=true` 才会自动修——默认关，因为修 = 删数据。

`/metrics` 里的 `sandbox_manager_drift_*` 读的是上次巡检结果，不会拖慢 scrape。

抓 traceback 的神器：

```bash
curl -s "$API/api/logs?tail=120" -H "Authorization: Bearer $KEY" | jq -r .text | tail -40
```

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
- [ ] `docker images` 没有堆几十个旧 tag
- [ ] 备份能下载、能过 `verify`
- [ ] `pip-audit` / Trivy 的 CI 结果是绿的（仓库 Actions 里看）
