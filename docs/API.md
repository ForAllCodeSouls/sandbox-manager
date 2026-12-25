# API 参考

所有 `/api/*` 请求都要带 API key，两种等价写法：

```bash
curl -H "Authorization: Bearer $KEY" ...
curl -H "X-API-Key: $KEY" ...
```

key 分三个 scope，从低到高：**read**（看）→ **write**（改/跑命令/传文件）→ **admin**（建沙箱、删沙箱、密钥、维护、审计）。
下表“scope”列写的就是最低要求；分享链接用的是独立的 `share` 凭证，见“分享”一节。

响应格式：成功直接返回 JSON 对象；失败统一 `{"detail": "...", "request_id": "..."}`，并把 HTTP 状态码设对（400 参数、401 未认证、403 scope 不够、404 不存在、409 冲突、413 太大、429 限流）。

`GET /api/audit` 是分页的：`limit`（每页条数，1–500，默认 100）、`offset`（跳过多少条，≥0，默认 0，走的是同一套筛选条件），返回 `items` / `count`（这一页几条）/ `total`（筛选条件命中多少条）/ `offset` / `limit`。行永远是最新在前，所以 `offset` 越大越早：

```bash
curl -s "$API/api/audit?limit=100&offset=200&status=4xx" -H "Authorization: Bearer $KEY" | jq '.total, (.items|length)'
```

`GET /api/audit/export` 用的是同一套筛选条件（`actor` / `req` / `since` / `until` / `status`），但**不吃** `limit`/`offset` 这两页参数：导出的是整个筛选结果（上限 `limit` 默认 50000、最大 100000），不是屏幕上那一页。

`request_id` 就是响应头 `X-Request-Id` 的值：客户端自己带 `X-Request-Id: <8～64 位字母数字>` 就沿用它，否则服务端生成一个。同一个 id 同时写进审计行的 `req` 列和访问日志，报障时把它贴出来，`GET /api/logs` 和 `GET /api/audit?actor=` 里都能直接对上；控制台在 5xx 时会把「追踪号」追加进错误提示。

---

## 1. 系统与自检

| 方法 | 路径 | scope | 说明 |
|---|---|---|---|
| GET | `/healthz` | 无 | 进程活着就算 ok，给 docker healthcheck 用 |
| GET | `/readyz` | 无 | 依赖就绪（DB、docker socket），未就绪返回 503 |
| GET | `/metrics` | 无 | Prometheus 文本格式指标 |
| GET | `/api/info` | read | 版本、节点名、调用者 scope、端点表、TLS 状态、docker 客户端（`docker_client`: 1.8.6 起恒为 `api`，只是把启动时的 `SANDBOX_DOCKER_CLIENT` 回显出来，不表示有分支） |
| GET | `/api/openapi.json` | admin | OpenAPI schema（`/docs` 故意关闭） |
| GET | `/api/compose` | admin | 当前配置渲染出的 compose（排障用） |

```bash
curl -s $API/api/info -H "Authorization: Bearer $KEY" | jq '{version, node, caller}'
```

`/metrics` 的序列是固定的，可以放心接 Prometheus：

| 指标 | 类型 | 说明 |
|---|---|---|
| `sandbox_manager_requests_total` | counter | 按 `method` / `status`（`2xx`…）计数 |
| `sandbox_manager_request_seconds_bucket{path,method}` | histogram | 12 个桶（`0.005`…`30`）+ `_sum` / `_count`；`path` 是掩码后的路径形状，`/api/sandboxes/<id>/files` 变成 `/api/sandboxes/:id/files` |
| `sandbox_manager_auth_failures_total` | counter | 401 / 403 / 429 |
| `sandbox_manager_sandboxes{,_running,_paused}` / `_jobs_*` | gauge | 当前沙箱数（按 docker 状态拆 running / paused）、任务队列水位 |
| `sandbox_manager_snapshots_stored` / `_bytes` / `_without_digest` | gauge | 快照档案数量、总字节、以及 1.6.6 之前没记摘要的老档数量 |

```promql
histogram_quantile(0.95, sum by (le) (rate(sandbox_manager_request_seconds_bucket[5m])))
```

---

## 2. 沙箱生命周期

| 方法 | 路径 | scope | 说明 |
|---|---|---|---|
| POST | `/api/sandboxes` | write | 创建。返回 `id`、`ssh` 命令，**私钥只返回这一次** |
| GET | `/api/sandboxes` | read | 列出存活沙箱（含剩余 TTL、状态、`health` 健康结论）；响应带 `ETag`，`If-None-Match` 命中回 `304` 空体；`?label=owner=客户A` 按标签过滤，`?q=调试` 搜名字/备注 |
| GET | `/api/sandboxes/{id}` | read | 单个沙箱详情（顺带刷新健康缓存，见 2.x「健康结论」） |
| PATCH | `/api/sandboxes/{id}` | write | 改名 / 备注 / 标签，见 2.1 |
| GET | `/api/sandboxes/{id}/stats` | read | 实时 CPU / 内存 / pids / 磁盘 |
| GET | `/api/sandboxes/{id}/profile` | read | 这个沙箱的**实测峰值**和「重建时该要多少」的建议（1.8.9） |
| POST | `/api/sandboxes/{id}/renew` | write | 续期，`{"ttl_seconds": 3600}` |
| POST | `/api/sandboxes/{id}/freeze` | write | `docker pause`：CPU 停、内存保留、TTL 冻结 |
| POST | `/api/sandboxes/{id}/thaw` | write | 解冻，并把冻结期间的时间还回去 |
| GET | `/api/sandboxes/{id}/logs` | read | 容器 stdout/stderr，`?tail=200` 或 `?since=` |
| DELETE | `/api/sandboxes/{id}` | admin | 销毁：容器 + 两个卷 + 网络一起删 |

### 2.0 资源画像与建议配额（1.8.9）

```bash
curl -s -H "X-API-Key: $KEY" http://127.0.0.1:55221/api/sandboxes/$SID/profile | python3 -m json.tool
```

```json
{
  "sandbox": "sbx-1a2b3c",
  "name": "demo",
  "source": "measured",
  "confidence": "high",
  "sample_count": 30,
  "min_samples": 3,
  "span_seconds": 1200,
  "recommended": {"cpus": 3.0, "memory": "1536m", "ttl": 1800},
  "peaks": {"cpu_percent": 210.0, "cpus": 2.1, "memory_bytes": 734003200,
            "memory_mib": 700.0, "pids": 30},
  "notes": ["比现在开的 4 核松，可以缩；要不要缩自己定"]
}
```

规则（都在 `app/profile.py`，纯函数 `recommend()` 可单测）：

- **峰值只升不降**：`cpu_percent` / `memory_bytes` / `pids` 记的是最大值，安静的一分钟不会抹掉造成 OOM 的那次尖峰；
  `cpus_requested` / `memory_requested` 跟最新一次观测，因为它们描述"现在"。
- **内存**：峰值 × 1.5，向上取到 docker 友好档（256/384/512/768/1024/1536/2048/3072/4096/6144/8192 MiB），
  输出 `512m` / `1g` 这种 docker 拼写，能原样喂回 `POST /api/sandboxes`。
- **CPU**：峰值（100% = 1 核）× 1.25，向上取到 0.5/1/2/3/4 核 —— 与创建对话框的档位一致，建议值一定能填回去。
- **TTL**：观测窗口 × 1.5，按 15 分钟取整、夹在 `[900, SANDBOX_MAX_TTL]`；窗口不足 5 分钟就退回默认 TTL 并在 `notes` 里说明。
- **置信度**：`high` = ≥20 个样本且窗口 ≥10 分钟；`medium` = ≥8 个样本；不足 3 个样本直接 `source: "default"`。
- **`min_samples`**（1.9.2 起）：按实测给数所需的样本门槛（当前 3，常量在 `app/profile.py`）。控制台用它算「还差几次采样」，所以这个数改了以后网页会自动跟上，不会永远说「再采 1 次」。
- **`busy`**（1.9.17 起）：`GET /api/sandboxes` 与 `GET /api/sandboxes/{id}` 的每一行都带一个布尔值，表示**本进程正在这台沙箱上跑长任务**（一次 `exec`，或一次快照/还原拷贝）。`status: running` 说的是容器起来没起来，`busy` 说的是有没有人在用它。它只有一次带锁的 dict 查询，不 inspect 任何容器，所以列表 15 秒一轮也不会变贵；`exec` 进来时盖上 `timeout + 15` 秒的到期时间，跑完立刻放行，快照/还原在 `finally` 里放行。控制台据此在卡片头部挂一枚灰色「执行中」芯片——没有它，用户能看到的唯一证据是「这台死活不被空闲回收」，看起来像 bug。该字段**不持久化**：管理器重启后一律为 `false`，重启本来就断了这些长任务的连接，没有保活的必要；CLI 的 `list` 也不打印它。

  **1.9.19 补两枚只给界面看的字段**，同一个对象上：

  | 字段 | 类型 | 含义 |
  | --- | --- | --- |
  | `busy_kind` | `"exec"` / `"snapshot"` / `"restore"` / `null` | 正在跑的是命令、快照拷贝，还是还原 |
  | `busy_since` | 浮点秒（Unix 时间）/ `null` | 这次「忙」是从哪一刻开始的 |

  两个字段**只在 `busy: true` 时有值**，闲置一律 `null`（不是 `0`、不是缺键：控制台拿 `busy_since` 直接算差值，`undefined` 会打印出「执行中 NaN」）。它们只影响提示文案——卡片挂「执行中」，超过 30 秒后再补上时长（`执行中 5 分钟`），鼠标停上去说清是哪一类任务；`busy` 本身仍是唯一的判断依据，`_idle_sweep` 和 `collect_garbage` 都不看这两个字段。同样**不持久化**，也不进 CLI。
- **`status` / `health` / `ttl_remaining` / `permanent`**（1.9.5 起）：这台沙箱**现在**的状态。`health` 是镜像 HEALTHCHECK 的结论（`healthy` / `unhealthy` / `starting` / `unknown`，没跑起来时为 `null`）——`status` 只说容器在跑，说不了里面的 sshd 还答不答应。取这几个字段要一次 `inspect`，所以只在这个「要不要重建」的接口上做，不进任何轮询。
- **控制台怎么比**（1.9.3 起）：弹窗把建议和**当前沙箱**对齐成三行差值——CPU 和内存比的是创建时的配额，存活比的是 `ttl_remaining`（记录里只有「还剩多久」，没有原始 TTL；`permanent` 的沙箱不显示这一行）。任一字段缺失或不可解析时该行直接不出现，`fmtDelta` 不会把 NaN 说成「持平」。
- **CLI 怎么看**：`sandboxctl.py profile <id>` 会先读 `GET /api/sandboxes/{id}` 拿当前配额，再读 `/profile`，然后打印 `now` / `suggested` / `delta` 三行（`delta` 形如 `cpu +2  memory -256MiB  ttl 0`，永久沙箱是 `ttl n/a`）；`--json` 只输出 `/profile` 的原始 JSON，不多打一行人读的字。
- **`source`**：`measured` 表示按实测给；`default` 表示没有足够样本（沙箱刚建、或从没被采样过），此时
  `recommended` 等于你建它时用的配额，`notes` 说明原因。服务重启后表是空的，回答 `default` 是正常的。

数据从哪来：每次 `GET /api/sandboxes/{id}/stats`（控制台轮询）记一次；后台采样线程每个
`SANDBOX_HISTORY_INTERVAL`（默认 20 秒）挑**一个**最久没观测的运行中沙箱记一次（轮询；10 个沙箱每个约 200 秒轮到一次）。
代价是每次一条 `docker stats`，与沙箱数量无关。表在内存里、上限 256 条（约 50 KB），沙箱删除或不再存在时条目被丢弃。

### 健康结论（`health`）怎么来、代价多少

`status: running` 只说明容器在跑，不说明里面还活着：运行镜像的 `HEALTHCHECK` 探的是容器内
`127.0.0.1:2222`（sshd），sshd 死了容器仍是 `running`。所以列表里的 `health` 是**记忆**，不是当场探测：

- `GET /api/sandboxes` **从不** inspect（这个接口每 15 秒被轮询一次），它只是把后台已经付过钱的结论附上；
- 后台巡检（`app/health.py`）每个 `SANDBOX_HEALTH_INTERVAL`（默认 60 秒）只 inspect **一台**——永远是
  最久没检查的那台运行中沙箱，与沙箱数量无关；
- 结论在内存里，每台约 100 字节，上限 512 条，删沙箱即丢；重启后第一次轮询前是 `null`；
- `GET /api/sandboxes/{id}` 本来就要 inspect，顺手把结论写回缓存，所以刚看过的沙箱不会立刻变回陈旧值；
- `null` = 还没人看过；`unknown` = 镜像没配健康检查；`starting` = HEALTHCHECK 还没出第一次结果。
  控制台只对 `unhealthy` 出 chip，其余一律不出声。
- 结论**只描述运行中的容器**：冻结 / 暂停 / 停机的沙箱一律回 `null`（缓存里的旧结论不丢，但不会冒充
  现在的状态），冻结的沙箱也不进巡检队列。

```bash
curl -s -H "X-API-Key: $KEY" http://127.0.0.1:55221/api/sandboxes \
  | python3 -c 'import json,sys;[print(s["id"],s["status"],s["health"]) for s in json.load(sys.stdin)]'
```

创建参数（都可省略）：

```json
{
  "name": "demo",
  "image": "ghcr.io/forallcodesouls/sandbox-runtime:latest",
  "ttl_seconds": 3600,
  "cpus": 1.0,
  "memory": "1g",
  "pids_limit": 256,
  "env": {"FOO": "bar"}
}
```

```bash
curl -s -X POST $API/api/sandboxes -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' -d '{"name":"demo","ttl_seconds":1800}' | jq .
```

### 2.1 标签与备注（PATCH）

一台宿主机上同时开着七八个沙箱时，「sbx-crawl-9f3c」和「sbx-api-7a1b」很快就会分不清谁是谁。`PATCH /api/sandboxes/{id}` 给每个沙箱挂上人能看懂的说明：

```bash
curl -s -X PATCH $API/api/sandboxes/9f3c1a2b4d5e \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"note":"客户 A 的调试环境","labels":{"owner":"客户A","env":"debug"}}' | jq '{name,note,labels}'
```

```json
{"name": "sbx-crawl-9f3c", "note": "客户 A 的调试环境", "labels": {"env": "debug", "owner": "客户A"}}
```

| 字段 | 规则 |
|---|---|
| `name` | 1–64 字，不能与其他沙箱重名（重名 409）。**只改控制台显示**，docker 容器名保持创建时的样子——GC 认的是容器 label，不是名字 |
| `note` | 最多 200 字，`""` 表示清除 |
| `labels` | 最多 20 对，键限 `[A-Za-z0-9_.-]` 1–32 字，值最多 64 字；`{}` 表示清空 |

三个字段都是「传了才改」：不传就是保持原样，所以 `{"note": "x"}` 不会顺手把标签抹掉。

几个刻意的取舍：

- **标签只写数据库**。创建时带的 `labels` 会同时写进容器和卷的 docker label（`sandbox.meta.*`），但 docker 不允许改已有容器的 label，所以 PATCH 只改库里的那份。GC、漂移检测都不依赖这些标签，改了也不会让清理逻辑错乱。
- **键名非法是 400，不做静默清洗**。把 `gpu` 悄悄改写成 `gpu-2` 比报错更坏：写的人下次按 `gpu` 筛就什么都筛不到。
- **过滤在服务端**：`GET /api/sandboxes?label=owner=客户A`（只给键不给值，表示「有这条标签就算」）、`?q=调试`（名字或备注的子串）。控制台里点一下标签就是把这个查询塞进筛选框。

---

## 3. 执行命令

| 方法 | 路径 | scope | 说明 |
|---|---|---|---|
| POST | `/api/sandboxes/{id}/exec` | write | 在沙箱里跑一条命令，等它结束再返回 |
| POST | `/api/sandboxes/{id}/terminal` | write | 换一个 60 秒、单次有效的 websocket 票据 |
| WS | `/ws/term/{sid}?ticket=` | 票据 | 浏览器终端（xterm.js 用这个；ticket 由 `POST .../terminal` 换） |
| POST | `/api/sandboxes/{id}/ssh` | admin | 重新签发 SSH 口令/密钥（老的立刻失效） |
| GET | `/api/sandboxes/{id}/ssh-key` | admin | 取当前公钥 |

```json
{"command": "python3 -V && ls -la /workspace", "timeout": 60, "workdir": "/workspace"}
```

返回：

```json
{"exit_code": 0, "stdout": "...", "stderr": "", "duration_ms": 120, "truncated": false}
```

- 默认超时 120 秒，上限由 `SANDBOX_EXEC_MAX_TIMEOUT` 控制（默认 1800）。
- 输出超过 `SANDBOX_MAX_OUTPUT_BYTES`（默认 400 KB）会截断并把 `truncated` 置 `true`。
- 命令走 `/bin/sh -c` 加 `exec` 语义，退出码原样返回；非 0 退出**不会**被当成 HTTP 错误。

---

## 4. 文件读写

| 方法 | 路径 | scope | 说明 |
|---|---|---|---|
| GET | `/api/sandboxes/{id}/files?path=` | read | 下文件；`path` 是目录时返回目录列表 |
| PUT | `/api/sandboxes/{id}/files?path=` | write | 上传，raw body（不是 multipart） |
| DELETE | `/api/sandboxes/{id}/files?path=` | write | 删文件或空目录，拒绝删挂载根 |
| POST | `/api/sandboxes/{id}/files/mkdir` | write | `{"path": "/workspace/new"}` |
| POST | `/api/sandboxes/{id}/files/rename` | write | `{"path": "/workspace/a", "to": "/workspace/b"}` |

```bash
# 上传
curl -X PUT "$API/api/sandboxes/$SID/files?path=/workspace/main.py" \
  -H "Authorization: Bearer $KEY" --data-binary @main.py
# 下载（支持 Range，大文件可断点续传）
curl -OJ "$API/api/sandboxes/$SID/files?path=/workspace/main.py" -H "Authorization: Bearer $KEY"
# 列目录（显式带 list=true；控制台的目录浏览器就吃这一份返回）
curl -s "$API/api/sandboxes/$SID/files?path=/workspace&list=true" -H "Authorization: Bearer $KEY" | jq .
# 新建目录 / 改名 / 删除
curl -s -X POST "$API/api/sandboxes/$SID/files/mkdir" -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' -d '{"path":"/workspace/ui-dir"}'
curl -s -X POST "$API/api/sandboxes/$SID/files/rename" -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' -d '{"path":"/workspace/ui-dir","to":"/workspace/ui-renamed"}'
curl -s -X DELETE "$API/api/sandboxes/$SID/files?path=/workspace/ui-renamed" \
  -H "Authorization: Bearer $KEY"
```

目录列举的返回长这样，`items` 里每一项的字段是**契约**（1.7.1 起控制台直接拿它渲染表格）：

```json
{"path": "/workspace",
 "items": [{"name": "data", "type": "dir", "bytes": 0, "mtime": 1798065400},
           {"name": "app.py", "type": "file", "bytes": 12682, "mtime": 1798065300},
           {"name": "current", "type": "link", "bytes": 8, "mtime": 1798065200}]}
```

`type` 只有 `dir` / `file` / `link` 三种，`bytes` 与 `mtime` 都是整数（秒），目录排在文件前面。
不存在的目录是 404，拿文件当目录列是 400；列一个目录只读这一层，不分页。

边界：`..` 越界一律 400；`/`、`/workspace`、`/home/sandbox` 这类挂载根拒绝删除；单请求上传上限 `SANDBOX_MAX_TRANSFER_BYTES`（默认 32 MB）。

路径检查是两层的：字符串归一化之后，管理器还会让容器跑一次 `realpath` 再比一遍根。所以
`ln -s /etc /workspace/out` 这种链接拿到的答案是

```json
{"detail": "/workspace/out/shadow resolves to /etc/shadow, outside /workspace and /home/sandbox", "request_id": "…"}
```

状态码 400。镜像里既没有 `realpath` 也没有 `readlink` 时，这一层退化成字面路径（等于只保留字符串检查）。

---

## 5. 快照与回滚

| 方法 | 路径 | scope | 说明 |
|---|---|---|---|
| GET | `/api/sandboxes/{id}/snapshots` | read | 列出该沙箱的存档 |
| POST | `/api/sandboxes/{id}/snapshots` | write | 立刻打一份；`?async=true` 走后台任务（202 + `job_id`） |
| POST | `/api/sandboxes/{id}/restore` | write | `{"snapshot_id": "..."}`，覆盖两个卷并重启容器；本地档丢失时自动从 S3 回拉 |
| POST | `/api/sandboxes/{id}/clone` | write | `{"snapshot_id", "name"?, "ttl_seconds"?}` → 201，新沙箱 + 新私钥；源沙箱不动 |
| GET | `/api/snapshots/{id}/download` | admin | 下载 tar.gz |
| GET | `/api/snapshots/{id}/diff` | read | 与当前线上或另一份快照对比（`?other=`） |
| DELETE | `/api/snapshots/{id}` | admin | 删档 |
| PATCH | `/api/snapshots/{id}` | write | 只改 `label` / `note` 两列；字段缺省=不动，空串=清空 |

配了 `SANDBOX_S3_BUCKET` 时，快照除了落在 `/data/snapshots`，还会上传到 `s3://bucket/prefix/<沙箱>/<文件>`；`DELETE` 会连远端对象一起删。

`diff` 返回 `added` / `removed`（前 500 条）、`added_total` / `removed_total`，以及 `truncated`——当沙箱文件超过 2 万个时它为 `true`，说明总数只是下限。

每份快照的 `sha256` 是打档时算的摘要，恢复 / 克隆前会重算一遍比对：

```bash
curl -s $API/api/sandboxes/$SID/snapshots -H "Authorization: Bearer $KEY" | jq '.items[] | {id, size_bytes, sha256}'
# 摘要对不上 → 409，且 detail 里带 expected / got 前 12 位
# 本地坏档会被删掉；有 remote 的话下一次恢复会重新从 S3 拉一份干净的
```

```bash
# 打点 → 改坏 → 回滚
curl -s -X POST $API/api/sandboxes/$SID/snapshots -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' -d '{"label":"before-refactor"}' | jq '{id,label}'
curl -s -X POST $API/api/sandboxes/$SID/restore -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' -d '{"snapshot_id":"<id>"}'
```

**克隆**（`clone`）与回滚的区别：回滚是原地覆盖，克隆是拿同一份档再开一间。返回体与 `POST /api/sandboxes` 相同（含 `ssh.private_key`，只出现这一次）。模板沿用源沙箱，CPU / 内存 / 进程数也沿用；快照属于别的沙箱 → 400，快照或沙箱不存在 → 404，沙箱自带私有网络（`SANDBOX_ISOLATED_NETWORK=true`）→ 400。解包失败会自动删掉刚建的新沙箱再报错。

```bash
curl -s -X POST $API/api/sandboxes/$SID/clone -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' -d '{"snapshot_id":"<id>","name":"second-env"}' | jq '{id,name,ssh:{port:.ssh.port}}'
```

---

## 6. 后台任务（jobs）

| 方法 | 路径 | scope | 说明 |
|---|---|---|---|
| GET | `/api/jobs` | read | 任务列表（排队 / 运行 / 完成 / 失败 / 已撤回）+ `summary` 汇总；同样带 `ETag` / `304` |
| GET | `/api/jobs?state=queued,running` | read | 按状态过滤（逗号分隔，服务端筛，`kind=` 同理） |
| GET | `/api/jobs/{id}` | read | 单任务详情和结果 |
| POST | `/api/jobs/{id}/cancel` | write | 撤回一个 `queued` 任务；非 queued → 409，不存在 → 404 |
| POST | `/api/jobs/{id}/retry` | write | 按存档参数重跑一个已结束（done / failed / cancelled）的任务，返回 202 + 新 `job_id`；没跑完 → 409，没存参数 → 409 |

两个列表端点都按内容算 `ETag`（对 JSON 值做 sort_keys 后 sha256，取前 32 位），`Cache-Control: private, no-cache`：

```bash
tag=$(curl -sI $API/api/sandboxes -H "Authorization: Bearer $KEY" | tr -d '\r' | awk -F': ' 'tolower($1)=="etag"{print $2}')
curl -s -o /dev/null -w '%{http_code}\n' $API/api/sandboxes \
  -H "Authorization: Bearer $KEY" -H "If-None-Match: $tag"   # 304，没有变化
```

内容一变（建了 / 删了 / TTL 续了）哈希就变，客户端自然拿到 200 和新列表；控制台就是靠它把「没变化的轮询」压成一次空响应。

`GET /api/jobs` 的响应除了 `{items, count}` 还带一个 `summary`：

```json
{"total": 12, "inflight": 1,
 "counts": {"queued": 1, "running": 0, "done": 9, "failed": 2, "cancelled": 0},
 "finished_avg_seconds": 4.8, "finished_median_seconds": 3.1, "resumed": 0}
```

`count` 依旧表示「这次返回了几行」；`summary.total` 是内存里保留的全部任务数（最多 `MAX_JOBS=200` 条已结束记录）。耗时只统计 `done` / `failed`，撤回的任务不计入——它们没干活。`?kind=snapshot` 只筛 `items`，`summary` 始终是全局的。`resumed` 是「管理器重启时被自动接回来的那条」的条数。

每个任务对象除了 `id / kind / state / created_at / started_at / finished_at / result / error`，还有三个跟崩溃恢复有关的字段：

| 字段 | 含义 |
|---|---|
| `payload` | 重建这个任务的参数（如 `{"sid":"sbx-1a2b","label":"before-upgrade"}`）；老任务没有就是 `null`，这种任务不能重试 |
| `attempts` | 被重启接回过几次；达到 `MAX_RESUME=1` 就判定为毒任务，不再自动重跑 |
| `resumed` | 本次是不是重启后接回来的 |

`snapshots`、`restore` 支持 `?async=true`，返回 202 + `job_id`。任务队列有背压：排队超过 `SANDBOX_JOB_MAX_PENDING`（默认 32）直接 429，并带 `Retry-After: 60`。

**重启会接回来。** 任务提交时把参数按 JSON 存进 sqlite；管理器重启时（升级、`POST /api/update`、容器被重建），凡是还停在 `queued` / `running` 且有参数、`kind` 也有注册处理函数的任务，会用同一个 `id` 重新排队一次，`attempts` +1。同一条任务连续撞两次重启就停在 `failed`（`interrupted by manager restart`），不再重跑——否则一个必然崩的参数会变成无限重启循环。没有参数的老任务、以及没有注册处理函数的 `kind`，同样直接标 `failed`，不会假装还在跑。

```bash
# 失败的重跑一次（参数是存档里的，不用再记沙箱和标签）
curl -s -X POST $API/api/jobs/<job_id>/retry -H "Authorization: Bearer $KEY" | jq .
# {"job_id": "9f3c1d2a8b04", "state": "queued", "kind": "snapshot"}
```

撤回只对排队中的任务有效：`state` 变 `cancelled`，`error` 写 `cancelled by caller before it started`，worker 取到它时会直接跳过，不会碰卷。已经在跑的不给撤——写了一半的 tar 比多等几秒更糟。

---

## 6.1 指标历史

| 方法 | 路径 | scope | 说明 |
|---|---|---|---|
| GET | `/api/metrics/history` | read | `?points=1..720`（默认 120），返回环形缓冲里的采样点 |

```json
{"interval": 20, "capacity": 720, "count": 90, "enabled": true, "running": true,
 "items": [{"t": 1798055067, "sandboxes": 3, "running": 2, "jobs_queued": 0,
            "jobs_running": 1, "rss_bytes": 41234432, "cpu_percent": 1.8,
            "data_used_percent": 41.2}]}
```

采样间隔与容量由 `SANDBOX_HISTORY_INTERVAL` / `SANDBOX_HISTORY_POINTS` 控制。只有便宜指标：不调 `docker stats`，逐容器数字请按需走 `/api/sandboxes/{id}/stats`。`rss_bytes` / `cpu_percent` 在非 Linux 上为 `null`。

`enabled` 是配置项（`SANDBOX_HISTORY_INTERVAL > 0`），`running` 是采样线程是否活着；两者不一致说明线程没起来，看 `GET /api/maintenance` 的 `metric_history.last_sample_at` 就能判断最后一次采样时间。

---

## 7. 分享链接

| 方法 | 路径 | scope | 说明 |
|---|---|---|---|
| POST | `/api/sandboxes/{id}/share?scope=read\|exec&ttl_seconds=&label=` | write | **再加**一条链接（query 参数，不是 JSON body）。1.7.0 起不吊销已有的 |
| GET | `/api/sandboxes/{id}/shares` | read | 已发出的链接列表（不含 token），带 `state` 与 `active` 计数 |
| DELETE | `/api/sandboxes/{id}/shares/{share_id}` | write | 只吊销这一条（已撤销 / 不存在都是 404） |
| DELETE | `/api/sandboxes/{id}/share` | write | 全部吊销（含 1.7.0 之前的旧链接） |
| GET | `/s/{token}` | 无 | 公开的分享页（浏览器打开） |
| GET | `/api/share/{token}/files?path=` | token | 读文件（两种分享都可） |
| PUT | `/api/share/{token}/files?path=` | token | 写文件（仅 exec 分享） |
| POST | `/api/share/{token}/exec` | token | 跑命令（仅 exec 分享） |
| GET | `/api/share/{token}` | 无 | 取分享沙箱的公开信息（JSON，页面同源） |

```bash
curl -s -X POST "$API/api/sandboxes/$SID/share?scope=read&ttl_seconds=7200&label=for-alice" \
  -H "Authorization: Bearer $KEY" | jq '{id, url, scope, expires_at, label}'
# 只吊销这一条
curl -s -X DELETE $API/api/sandboxes/$SID/shares/1a2b3c4d -H "Authorization: Bearer $KEY"
# 全吊销
curl -s -X DELETE $API/api/sandboxes/$SID/share -H "Authorization: Bearer $KEY"
```
分享 token 等价于这个沙箱的访问权，**发出去就等于把 shell 给出去了**（read 只能读文件，exec 能跑命令），用完就撤。

### 7.1 列表与状态（1.7.0）

```json
{
  "items": [
    {
      "id": "1a2b3c4d",
      "hint": "Xy7pQ2mN",
      "scope": "read",
      "label": "for-alice",
      "created_at": 1798062055,
      "expires_at": 1798065655,
      "revoked_at": null,
      "created_by": "bootstrap",
      "state": "active"
    }
  ],
  "active": 1,
  "note": "tokens are stored hashed: a link can be revoked but not re-printed"
}
```

- `hint` 是 token 的前 8 位，**只用于人眼区分两条链接**，拿它拼不出可用的 URL。
- `state`：`active` / `expired`（过了 `expires_at`）/ `revoked`（被人撤了）。撤销的行保留 30 天作为历史，之后由 GC 清理。
- `expires_at: null` 表示这条链接不过期——发出去之前想清楚。
- 1.7.0 之前存在 `sandboxes.share_token` 上的那条老链接会以 `id: "legacy"` 出现在同一张表里，`DELETE /api/sandboxes/{id}/shares/legacy` 可以先撤它。
- **token 只在 `POST` 的响应里出现一次**，库里只有 `sha256:` 哈希与前 8 位提示。

---

## 8. 密钥、会话与登录

| 方法 | 路径 | scope | 说明 |
|---|---|---|---|
| GET | `/api/keys` | admin | 已签发的 key（只显示前缀和哈希，明文不落库） |
| POST | `/api/keys` | admin | 新建 key，`{"scope":"write","label":"ci","max_sandboxes":3}` |
| DELETE | `/api/keys/{id}` | admin | 立刻吊销 |
| POST | `/api/session` | 无 | 用 key 换 HttpOnly 会话 Cookie（控制台登录） |
| DELETE | `/api/session` | 无 | 退出登录 |
| GET | `/api/oidc/status` | 无 | OIDC 是否启用、issuer、允许域 |
| GET | `/api/oidc/login` | 无 | 配了 OIDC 时的 SSO 入口 |
| GET | `/api/oidc/callback` | 无 | 回调，签发会话 Cookie |

---

## 9. 维护、备份与审计

| 方法 | 路径 | scope | 说明 |
|---|---|---|---|
| GET | `/api/maintenance` | admin | 磁盘水位、空闲策略、备份列表、`snapshot_remote`（S3 是否启用/bucket/prefix）、侧通道状态 |
| POST | `/api/maintenance/prune` | admin | 清悬空镜像 + 过期快照，`dry_run` 可先看 |
| GET | `/api/maintenance/snapshots` | read | 快照保留计划：`policy`（ttl/keep_forever/sweep_seconds）、`items[*]` 带 `expires_at` / `expires_in`（负数=已到期）/ `due` / `local_present` / `remote` |
| POST | `/api/maintenance/snapshots/repair` | admin | 把本地缺失、远端还在的归档拉回来并校验 sha256（不重启容器、不改库）；`?dry_run=true` 只报数，`?id=` 只处理一份。返回 `repaired[*]` / `unrecoverable[*]`（带原因） |
| POST | `/api/maintenance/snapshots/digest` | admin | 给没有 sha256 的老快照补算摘要并写回；`?dry_run=true` 只算不写，`?id=` 只处理一份。返回 `checked` / `already_sealed` / `sealed[*]`（`digest`、`stored`）/ `missing[*]`（带原因） |
| GET | `/api/maintenance/docker` | read | 自研 unix-socket 客户端的一次自检（1.8.6 起也是唯一实现，镜像里没有 docker 包）：`client`、`socket`、`ok`、`ping`、`version` / `api_version`，以及 `containers` / `images` / `volumes` 计数；连不上时 `ok:false` + `reason`，仍然是 200 |
| POST | `/api/maintenance/backup` | admin | `VACUUM INTO` 一份库；`?full=true` 打完整包（库+录制+快照+审计+TLS） |
| GET | `/api/maintenance/backups` | admin | 备份列表 |
| POST | `/api/maintenance/backup/daily` | admin | 一天一份库拷贝：当天已有就回 `skipped: true` 指向那份，不再多写文件 |
| GET | `/api/maintenance/backups/latest` | admin | 下载最近一份归档，省得先翻列表（声明在 `{name}` 之前） |
| GET | `/api/maintenance/backups/{name}` | admin | 下载备份，响应头带 `X-SHA256` |
| GET | `/api/maintenance/export/{table}` | admin | 单表 CSV 旁路导出；表名走白名单，含 `hash`/`secret`/`token` 的列一律不出去，`?limit=` 1–200000 默认 20000，响应头带 `X-Rows` |
| POST | `/api/maintenance/backups/{name}/verify` | admin | 重新算哈希和 `.sha256` 比对 |
| POST | `/api/maintenance/reconcile` | admin | 数据库和 docker 对账（只读）；`?repair=true` 才真的删 |
| GET | `/api/maintenance/drift` | read | 上次巡检的读数；`?fresh=true` 立刻扫一遍 |
| GET | `/api/audit` | admin | 最近调用（actor / 路径 / 状态 / 耗时 / request id）；`?limit=` `?actor=` `?req=<request_id>` `?since=&until=`（unix 秒）`?status=404` 或 `?status=4xx` 过滤 |
| GET | `/api/audit/verify` | admin | 重算审计哈希链，再和本机锚点对一次；`?limit=N` 只校验最近 N 行，返回 `ok` / `checked` / `legacy` / `legacy_hash_rows` / `window` / `head` / `broken_id`，外加 `anchor`：`{state: match\|mismatch\|behind\|trimmed\|missing\|disabled, id, ts, path, newest?, error?}`。`mismatch` = 表里的头被重算过、`behind` = 数据库比锚点旧（恢复过旧备份） |
| GET | `/api/audit/anchor` | admin | **只读锚点，不重算链**（一次小文件读 + 两次索引查询）：`{enabled, path, interval, errors, present, ts, id, hash, state, newest?, age?, stale?}`（`stale` = 锚点超过 2×写入间隔且至少 60 秒没被重写，此时 `state` 仍是 `match`——「头还在」与「还在写」是两件事）；`state` 与上面 `anchor` 的六种取值同一套。控制台审计面板一打开就拉这个 |
| GET | `/api/audit/export` | admin | 导出 `csv` 或 `json`，支持 `since` / `until` / `actor` / `req` / `status` |
| GET | `/api/usage` | admin | 按 key 汇总：调用数、失败数（`status>=400`）、平均/最慢耗时、最近一次时间，外加按天的调用曲线；`?since=&until=`（unix 秒，可只给一头）；`since > until` 是 400 |
| GET | `/api/logs` | read | manager 自身日志（抓 traceback 用） |
| GET | `/api/recordings` | admin | 会话录制列表 |
| GET | `/api/recordings/{name}` | admin | 下载一个录制 |
| GET | `/api/templates` | read | 可用沙箱模板 |
| GET | `/api/host` | read | 宿主磁盘/内存/负载快照 |

```bash
curl -s $API/api/audit/verify -H "Authorization: Bearer $KEY" | jq .
curl -s "$API/api/audit/verify?limit=200" -H "Authorization: Bearer $KEY" | jq .
curl -s $API/api/audit/verify -H "Authorization: Bearer $KEY" | jq .anchor
curl -s $API/api/audit/anchor -H "Authorization: Bearer $KEY" | jq '{state, id, age: (now - .ts)}'
curl -sJO $API/api/maintenance/backups/sandbox-20261203T053340Z.db -H "Authorization: Bearer $KEY"
curl -s "$API/api/usage?since=$(( $(date +%s) - 86400 ))" -H "Authorization: Bearer $KEY" | jq '.items[] | {label, calls, errors, avg_ms}'
```

`/api/usage` 的形状：

```json
{
  "items": [
    {"key_id": "…", "label": "ci-read", "prefix": "sbx_3f…", "scope": "read", "revoked": false,
     "source": "key", "calls": 128, "errors": 3, "avg_ms": 12.4, "max_ms": 903, "last_ts": 1798071185},
    {"key_id": null, "label": "bootstrap", "prefix": "", "scope": "", "revoked": false,
     "source": "actor", "calls": 59, "errors": 12, "avg_ms": 36.2, "max_ms": 2005, "last_ts": 1798071185}
  ],
  "days": [{"ts": 1798070400, "calls": 94, "errors": 38}],
  "totals": {"calls": 94, "errors": 38, "keys": 2, "actors": 2},
  "since": null,
  "until": null
}
```

三个细节：

- **`key_id` 是分组依据**，不是 `label`。改标签、吊销之后再重建同名 key，历史不会被拆成两行，也不会张冠李戴。
- **`source` 是 `"actor"` 的行**表示这次调用没有 key：bootstrap、OIDC 登录、60 秒终端票据。它们**不会被过滤掉**——「没有密钥却一直在调」正是运维要看见的东西。1.6.8 之前的历史行也没有 `key_id`，同样落在 `actor` 上。
- **没有 ETag**：取这个接口本身也会写一行审计，所以两次结果不可能相同，`Cache-Control: no-store`。

`verify` 的两个哈希细节值得知道：

- **`window`** 是这次实际检查的首尾行 id（`[first, last]`），`?limit=N` 时它收敛成同一行——报告里能看出「我查的是哪一段」，而不是只给一个 `ok`。
- **`legacy_hash_rows`** 统计仍用旧串接方式（字段用 `|` 拼）计算的陈旧行。1.6.6 起新行改成「每字段先写长度再写内容」，所以 `actor="a|B"` 与 `actor="a", path="B|C"` 不再撞哈希；旧行继续按旧算法通过，不需要重写历史。

导出 CSV 走单独一条只读 sqlite 连接，流式吐出；一次导 10 万行也不会让写审计的那条连接卡在 `database is locked` 上。

### 9.1 漂移对账（数据库说在，docker 说不在）

数据库里的 `sandboxes` 行和 docker 里真实存在的容器是两份状态，它们会不同步：有人 `docker rm -f` 了一个沙箱、`docker volume prune` 扫掉了一个卷、或者宿主重启后部分容器没起来。这时代码不会崩，但**每次 exec 都 404**，看起来像是管理器的 bug。

`POST /api/maintenance/reconcile` 把两份状态摆在一起：

```bash
# 只看，不动任何东西（默认）
curl -s -X POST "$API/api/maintenance/reconcile" -H "Authorization: Bearer $KEY" | jq .
{
  "checked_at": 1798065355.66,
  "sandboxes": 7,
  "missing": [
    {"id": "df215ca139a9", "name": "sbx-df215ca1-df21",
     "container_id": "c31f23e6…", "expires_at": 1798065655}
  ],
  "orphan_containers": ["sbx-orphan-test"],
  "orphan_volumes": ["sbx-gone-workspace"],
  "drifted": true,
  "repaired": false
}
```

| 字段 | 意思 |
|---|---|
| `missing` | 有记录、没容器。这个沙箱已经不可用了，`exec`/`files` 全是 404 |
| `orphan_containers` | 带 `sandbox.managed=true` 标签、但没有任何记录指向它的容器 |
| `orphan_volumes` | 同上，卷的版本。**里面可能还有用户数据** |
| `drifted` | 上面三类任意一个非空 |
| `repaired` | 这次调用是否真的做了删除 |
| `repair_detail` | 1.9.22 起：只有真修了才出现，`{"rows": [...], "containers": [...], "volumes": [...], "skipped": [...]}`，逐个列出**这一轮真正删掉的** id / 容器名 / 卷名 |
| `repair_detail.skipped` | 1.9.24 起：这一轮**没能做的活**的句子列表（dockerd 没响应读不到容器/卷列表、某条记录查不成、某个东西删不掉）。空表 = 三遍都跑完了 |
| `repair_incomplete` | 1.9.24 起：`repaired` 只说「跑过」，这个才说「跑完了」。`true` 时说明还有活没干，下一轮巡检会再试 |

`?repair=true` 会依次跑「删缺容器的行 + 删无主容器 + 删无主卷」，然后重新扫一遍返回结果。
1.9.22 起这三步共用**同一份**「谁还活着」的快照（行 ∪ 正在创建），并且各自把删掉的东西回上来：

```json
{
  "checked_at": 1798065355.66,
  "sandboxes": 7,
  "missing": [{"id": "df215ca139a9", "name": "sbx-df215ca1-df21", "container_id": "c31f23e6…", "expires_at": 1798065655}],
  "orphan_containers": ["sbx-orphan-test"],
  "orphan_volumes": ["sbx-gone-workspace"],
  "drifted": true,
  "repaired": true,
  "repair_detail": {
    "rows": ["df215ca139a9"],
    "containers": ["sbx-orphan-test"],
    "volumes": ["sbx-gone-workspace"]
  }
}
```

`repaired` 仍是布尔（脚本按它判断），`repair_detail` 是给人看的那一半：03:00 想知道「刚才到底删了什么」，看这里，不用翻日志。

1.9.24：`repaired: true` 只表示**修复这轮跑过**，不表示宿主干净了。dockerd 在读完快照之后掉线时，
两个清扫各自 `return removed`（空表），`_reconcile` 里查不成的记录也原地保留 —— 三处都是「没做」，
但报告看起来和「做完且没东西删」完全一样。现在没做成的活都进 `skipped`，并带上 `repair_incomplete`：

```json
{
  "drifted": true,
  "repaired": true,
  "repair_incomplete": true,
  "repair_detail": {
    "rows": [],
    "containers": [],
    "volumes": [],
    "skipped": ["容器列表读不到（docker 没响应），这轮没删无主容器"]
  }
}
```

判定口径：`repaired && !repair_incomplete` 才是「修完了」；`repair_incomplete` 为真时别报成功，
周期巡检下一轮会重试同一批活（无主容器/卷还在原地，不会丢）。
没漂移时 `?repair=true` 什么都不做，`repair_detail` 不会凭空出现。修复是**破坏性**的：删掉的卷回不来，所以默认关掉，只能手动点。

自动巡检由 `SANDBOX_DRIFT_CHECK`（秒，默认 300，0 关闭）驱动，挂在 GC 循环里；需要自动修就开 `SANDBOX_DRIFT_AUTOREPAIR=true`。`/metrics` 里读的是**上次巡检的结果**（`sandbox_manager_drift_missing` / `_orphan_containers` / `_orphan_volumes`），不会在 scrape 时去扫全宿主。

### 9.1 上次巡检的摘要（1.7.0）

`GET /api/maintenance` 的 `drift.summary` 和 `GET /api/maintenance/drift` 的 `summary` 是**计数 + 样本**，不是上面那份完整报告：

```json
{
  "checked_at": 1798072785.7,
  "sandboxes": 7,
  "missing": 1,
  "orphan_containers": 0,
  "orphan_volumes": 1,
  "missing_ids": ["0060d47719c2"],
  "missing_names": ["sbx-0060d477-0060"],
  "orphan_container_names": [],
  "orphan_volume_names": ["sbx-aaaa1111-vol"],
  "drifted": true,
  "repaired": false
}
```

1.9.23 起摘要还带 `"repaired": true|false` 和 `"repair_detail": {...}|null`（结构同上，只有真修过才有内容），所以控制台主表那行在自动修复之后能直接说「刚修复：删掉 1 个无主卷（sbx-aaaa1111-vol）」，不必再发一次 `?fresh=true`。
1.9.24 起摘要再带 `"repair_incomplete": true|false`。1.9.25 起摘要还带 `"origin"`：

| `origin` | 这份摘要谁写的 |
|---|---|
| `"startup"` | 进程启动时那趟 reconcile + 两次清扫。启动总会修，所以 `drifted`/`repaired` 同为真；`missing_names` 是 reconcile 之前拍的照（记录删了才没有名字） |
| `"gc"` | 周期巡检（`SANDBOX_DRIFT_CHECK`）或手动点按钮写的最新一份 |

启动那份摘要是**首份**摘要：重启后维护面板立刻有内容，不用等一个巡检周期。想强制重测仍旧用 `GET /api/maintenance/drift?fresh=true`。

1.9.26 起 `drift` 块多一个 `age_seconds`（整数秒，没有读数时是 `null`）：

```json
{
  "drift": {
    "summary": {"checked_at": 1798134170.42, "...": "..."},
    "check_seconds": 300,
    "autorepair": false,
    "age_seconds": 42
  }
}
```

`age_seconds` 由同一个函数算出，`/metrics` 的 `sandbox_manager_drift_age_seconds` 与 `GET /api/maintenance/drift` 用的是同一份，
不会各算一遍再对不上。口径：

- 没有摘要、或摘要里没有 `checked_at`（旧版 manager）→ `null`，`/metrics` 也**不输出**这条指标。0 会被误读成「刚扫过」，所以不写 0。
- `checked_at` 超前于本机时间（时钟回拨/NTP 校正）→ 取下界 `0`，不出现负数。
- `?fresh=true` 的读也认「正在创建」：容器/卷的归属按**库里的行 ∪ `_creating` 认领集**判断（1.9.29 起）。刚 `POST /api/sandboxes` 还没写行的那一两秒，不会出现在 `orphan_containers` / `orphan_volumes` 里；认领释放后如果还没行，才会照常报出来。`sandboxes` 仍只数库里的行。
- `unread`（1.9.28 起）：这一趟里 docker 答不出来的记录条数。它们**保留不删**，也不进 `missing`；`drifted` 会因它变真，`/metrics` 出 `sandbox_manager_drift_unread`，控制台据此把「一致」改成「N 条记录没查成（docker 报错），按现状算」并染琥珀。旧版 manager 没有这个字段，读的时候按 0 处理。
- `check_seconds` 是**当前巡检间隔**；`SANDBOX_DRIFT_CHECK=0`（关掉自动巡检）时是 `null` 而不是 `0`——`0` 会让界面算出「每 0 分钟自动扫一次」，也会让陈旧判定退化成 5 分钟尺子去骂一份没人刷新的读数（1.9.27）。`age_seconds` 在关闭时照常给，因为「最后一次是谁手动扫的、多久之前」仍然有意义。
- 控制台把超过 `2 × check_seconds`（且至少 120 秒）的读数当「陈旧」，改写措辞并染成琥珀色；这只改界面措辞，不改 API 数值。注意摘要里的 `drifted` 是**修复前**那一趟的结论，所以渲染顺序必须是先 `repaired` 再 `drifted`：先判 `drifted` 会让一次成功的修复之后仍显示「漂移：…」。

前五个字段是**总数**，`_ids` / `_names` 是**最多 10 条的样本**，只为了让控制台那一行说出「哪台不见了」。要完整明细（含 `container_id`、`expires_at`）就用上面这份 `?fresh=true` 的实时报告。控制台的三按钮面板读实时报告，主界面的「漂移」行读摘要。

---

## 10. 端口反代（把沙箱里的服务暴露出来）

| 方法 | 路径 | scope | 说明 |
|---|---|---|---|
| GET/POST/PUT/PATCH/DELETE | `/p/{sid}/{port}/{path}` | read | 转发到沙箱内的 `http://<容器 IP>:<port>/<path>` |
| WS | `/p/{sid}/{port}/{path}` | read | websocket 透传（Jupyter、ttyd 等） |

```bash
# 沙箱里起个服务
curl -s -X POST $API/api/sandboxes/$SID/exec -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' -d '{"command":"cd /workspace && nohup python3 -m http.server 8099 &"}'
# 外面访问
curl -s "$API/p/$SID/8099/" -H "Authorization: Bearer $KEY"
```

行为保证：

- 转发前会剥掉 `Authorization`、`X-API-Key`，并从 `Cookie` 里剔除 manager 自己的 `sbx_session`，沙箱里的代码**拿不到宿主的 key**。
- 请求体上限 `SANDBOX_PORT_PROXY_MAX_BODY`（默认 16 MB），超了 413。
- 每 沙箱+端口 可限速（`SANDBOX_PORT_PROXY_RPM`），默认关。
- 需要 manager 能路由到沙箱网络（启动时会自动 join），`network=none` 的沙箱不能反代。

---

## 11. 更新与 TLS

| 方法 | 路径 | scope | 说明 |
|---|---|---|---|
| GET | `/api/update` | admin | 远端 `:latest` digest vs 本地（不拉取，可轮询） |
| POST | `/api/update` | admin | 拉新镜像；`{"restart": true}` 顺手重建自身 |
| GET | `/api/tls` | admin | 证书状态 |
| POST | `/api/tls` | admin | 生成自签证书对 |

```bash
curl -s $API/api/update -H "Authorization: Bearer $KEY" | jq '{update_available, local_digest, remote_digest}'
curl -s -X POST $API/api/update -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' -d '{"restart":true}' | jq .
```

---

## 12. 错误码速查

| 码 | 含义 | 处理 |
|---|---|---|
| 400 | 参数不对 / 路径越界 / 备份名非法 | 看 `detail` |
| 401 | 没带 key 或 key 错 | 检查 `Authorization` / `X-API-Key` |
| 403 | scope 不够；分享链接越权 | 换 write/admin key |
| 404 | 沙箱、快照、备份不存在 | 先列一遍 |
| 409 | 并发上限、快照撞车、快照摘要对不上 | 删旧沙箱或稍后重试；摘要不对就重新打一份 |
| 413 | 上传/反代请求体超限 | 拆包或调大上限 |
| 429 | jobs 排队满 / 触发限流 | 等 `Retry-After` |
| 500 | 服务端异常 | `GET /api/logs?lines=300&grep=<请求号>` 抓那一行 traceback |
