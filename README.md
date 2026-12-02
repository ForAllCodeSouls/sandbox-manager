# Sandbox Manager

按需发放**一次性、隔离、可自毁的 Linux 开发容器**，自带 Web 控制台和分享链接。

任何一个调用方——AI Agent、CI 机器人、你同事、你自己——都能领到一个沙箱：独立的文件系统卷、独立的 SSH 入口、硬性的 CPU/内存/进程配额。用完 `DELETE`，容器、两个卷、网络一起消失，SSH 立刻连不上；所有写入只落在沙箱自己的卷里，宿主机的文件一个字节都不会被动。

- 镜像由 GitHub Actions 构建并推到 GHCR，服务器上 `docker compose pull` 就能装；也可以用 **Dockge** 在网页里粘贴 compose 部署（见 2. 方式 D）
- 控制台默认在 **55221** 端口：新建 / 终端 / 传文件 / 分享 / 查看日志（带一键复制）
- 分享链接只给「执行命令 + 读写文件」权限，删不掉也续不了期，随时可撤销
- 不绑定任何特定模型厂商，HTTP / CLI / SSH 三种接入方式都能用

---

## 1. 架构

```
        ┌──────────────────────────────────────────────────────────┐
        │ 宿主机 (Docker Engine)                                    │
        │                                                           │
 55221  │   ┌────────────────────────┐   docker.sock（唯一持有者） │
 ──────►│   │ manager 容器           │───────────────┐            │
 浏览器 │   │ FastAPI + SQLite + UI  │               │            │
        │   └────────────────────────┘               ▼            │
        │                                 ┌────────────────────┐  │
        │                                 │ sandbox 容器 × N    │  │
        │                                 │  非特权 / 只读 rootfs│  │
        │                                 │  workspace + home 卷│  │
        │                                 │  sshd :2222 → 随机端口│ │
        │                                 └────────────────────┘  │
        └──────────────────────────────────────────────────────────┘
```

- **manager**：唯一挂 `docker.sock` 的组件，负责创建 / 执行 / 销毁，同时托管控制台页面。
- **sandbox**：真正干活的容器，镜像自带 git / python3 / pip / node / npm / gcc / vim / jq / ripgrep / sqlite3。
- **元数据**：SQLite（`manager-data` 卷）。重启后能接上原来的沙箱，并自动清理残留容器和卷。

一个沙箱的生命周期：

```
POST /api/sandboxes  →  建两个卷 → 建容器 → 启动 → 记库 → 返回 id + SSH 私钥（只返回一次）
                         ↓
             exec / 文件读写 / SSH（可以并行的很多个）
                         ↓
   TTL 到点后台 GC 自动销毁    或    DELETE 立即销毁（容器 + 两个卷 + 网络）
```

---

## 2. 快速开始（docker compose 安装）

### 方式 A：直接拉 GHCR 镜像（推荐）

```bash
git clone https://github.com/ForAllCodeSouls/sandbox-manager.git
cd sandbox-manager

cp .env.example .env
# 必改：SANDBOX_API_KEY（openssl rand -hex 32）
vim .env

docker compose pull
docker compose up -d
docker compose logs -f manager
```

浏览器打开 `http://<服务器IP>:55221`，首次进去会弹 API Key 输入框，粘贴 `.env` 里的那个值。

`.env` 只需要动这一行：

```ini
SANDBOX_API_KEY=<openssl rand -hex 32>
```

镜像地址直接写在 `docker-compose.yml` 里（`ghcr.io/forallcodesouls/sandbox-manager:latest`、`ghcr.io/forallcodesouls/sandbox-runtime:latest`），`.env` 里**不用**填 owner 或 tag。fork 到别的账号就直接改 compose 里那两行。

如果 GHCR 的包还是 private，服务器 `pull` 会 401，两种解法：把仓库 **Packages → Package settings → Change visibility → Public**，或者在服务器上 `docker login ghcr.io` 用带 `read:packages` 的 token 登录。

### 方式 B：本地构建（改代码时用）

```bash
echo 'SANDBOX_IMAGE=sandbox-runtime:latest' >> .env   # 让 manager 用本地镜像
make sandbox-image          # 构建沙箱镜像 sandbox-runtime:latest
docker compose up -d --build
```

### 方式 C：没有 compose

```bash
docker network create sandbox-net
docker build -t sandbox-runtime:latest ./sandbox
docker build -t sandbox-manager:latest -f Dockerfile.manager .

docker run -d --name sandbox-manager --restart unless-stopped \
  -p 55221:8000 \
  -e SANDBOX_API_KEY=$(openssl rand -hex 32) \
  -e SANDBOX_IMAGE=sandbox-runtime:latest \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v manager-data:/data \
  sandbox-manager:latest
```

### 方式 D：Dockge（网页里管这个 stack）

Dockge 本身就是「网页版 compose 管理器」，所以这里**不要**让它去 build 源码，直接贴 compose、拉 GHCR 镜像即可。

1. Dockge 右上角 **Compose** → 新建 stack，名字填 `sandbox-manager`（目录默认 `/opt/stacks/sandbox-manager`）。
2. 把下面这段整个复制进编辑器的 `compose.yaml`（内容与仓库里的 `compose.dockge.yaml` 一致，直接在这页复制即可，不用再点进去）：

```yaml
name: sandbox-manager

services:
  manager:
    image: "ghcr.io/forallcodesouls/sandbox-manager:latest"
    container_name: sandbox-manager
    restart: unless-stopped
    environment:
      SANDBOX_API_KEY: "${SANDBOX_API_KEY:?please set SANDBOX_API_KEY in .env}"
      SANDBOX_IMAGE: "${SANDBOX_IMAGE:-ghcr.io/forallcodesouls/sandbox-runtime:latest}"
      SANDBOX_DB_PATH: "/data/sandbox.db"
      SANDBOX_LOG_LEVEL: "${SANDBOX_LOG_LEVEL:-INFO}"
      SANDBOX_DEFAULT_TTL: "${SANDBOX_DEFAULT_TTL:-3600}"
      SANDBOX_MAX_TTL: "${SANDBOX_MAX_TTL:-86400}"
      SANDBOX_MAX_TOTAL: "${SANDBOX_MAX_TOTAL:-20}"
      SANDBOX_GC_INTERVAL: "${SANDBOX_GC_INTERVAL:-30}"
      SANDBOX_DEFAULT_CPUS: "${SANDBOX_DEFAULT_CPUS:-1.0}"
      SANDBOX_DEFAULT_MEMORY: "${SANDBOX_DEFAULT_MEMORY:-1g}"
      SANDBOX_DEFAULT_PIDS: "${SANDBOX_DEFAULT_PIDS:-256}"
      SANDBOX_READ_ONLY: "${SANDBOX_READ_ONLY:-true}"
      SANDBOX_HARDEN_EGRESS: "${SANDBOX_HARDEN_EGRESS:-true}"
      SANDBOX_AUTO_UPDATE: "${SANDBOX_AUTO_UPDATE:-false}"
      SANDBOX_AUTO_UPDATE_RESTART: "${SANDBOX_AUTO_UPDATE_RESTART:-true}"
      SANDBOX_UPDATE_INTERVAL: "${SANDBOX_UPDATE_INTERVAL:-900}"
      SANDBOX_MANAGER_IMAGE: "${SANDBOX_MANAGER_IMAGE:-ghcr.io/forallcodesouls/sandbox-manager:latest}"
      SANDBOX_NETWORK: "${SANDBOX_NETWORK:-sandbox-net}"
      SANDBOX_NETWORK_EXTERNAL: "${SANDBOX_NETWORK_EXTERNAL:-true}"
      SANDBOX_ISOLATED_NETWORK: "${SANDBOX_ISOLATED_NETWORK:-false}"
      SANDBOX_SSH_ENABLED: "${SANDBOX_SSH_ENABLED:-true}"
      SANDBOX_SSH_BIND: "${SANDBOX_SSH_BIND:-0.0.0.0}"
      SANDBOX_SSH_HOST: "${SANDBOX_SSH_HOST:-}"
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock:rw
      - manager-data:/data
    ports:
      - "${SANDBOX_MANAGER_BIND:-0.0.0.0}:55221:8000"
    read_only: true
    tmpfs:
      - /tmp:size=64m
    security_opt:
      - no-new-privileges:true
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/healthz')"]
      interval: 30s
      timeout: 5s
      retries: 3

volumes:
  manager-data:
```

   三处关键行别改：`image:` 已写死镜像地址（不用填 owner/tag）；`SANDBOX_SSH_BIND` 默认 `0.0.0.0`（改成 `127.0.0.1` 沙箱 SSH 就只绑回环）；`SANDBOX_SSH_HOST` 默认留空（留空才会按你访问控制台的地址推导，网页上给的 SSH 命令才是能用的公网地址）。

3. 切到同一个 stack 的 **.env** 标签页，只需要写一行（`openssl rand -hex 32` 生成 key）：

```ini
SANDBOX_API_KEY=<openssl rand -hex 32>
```

镜像地址写死在 compose 里，不用填 owner 或 tag。

4. 点 **Deploy**。Dockge 会先 pull 两个镜像再起容器，日志里能看到 `Uvicorn running on http://0.0.0.0:8000`。
5. 浏览器打开 `http://<服务器IP>:55221`，粘贴上一步的 key。

Dockge 里几点要留意的：

- `.env` 必须写在 Dockge 的 env 区（或 stack 目录下的 `.env` 文件），否则 `${SANDBOX_API_KEY:?}` 会直接让部署失败，这是故意的——没 key 不能跑。
- 不要在 Dockge 里选「Clone git repo / Dockerfile」之类的入口，那会走本地构建；本项目只发布 GHCR 镜像。
- Dockge 的 **Update** 按钮会重新 pull 并重建 manager；沙箱容器不受影响（它们由 manager 自己创建，不归这个 compose 管），重建后在控制台里照旧管理。
- 沙箱镜像用的是 `:latest`，manager 每次建沙箱前都会再 pull 一次，所以不会一直用宿主机上那份旧缓存；pull 失败（比如限流）就退回本地已有镜像，不影响创建。改了镜像记得把旧沙箱销毁重建，容器不会自己换镜像。
- `down` 同样只停 manager，沙箱要用控制台逐个销毁（或等 TTL 到点自动回收）。

### 验证安装

```bash
curl -s http://127.0.0.1:55221/healthz          # {"status":"ok"}
make smoke                                     # 建沙箱 → 跑命令 → 销毁
```

`make smoke` 会真实走一遍 `id`、`ls -al /workspace`、`python3 -V`，最后把沙箱删掉。第一次跑会顺带验证 sshd、卷属主、只读 rootfs 这些只在真机才暴露的问题。

---

## 3. 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `SANDBOX_API_KEY` | 空（必填） | 管理接口的 Bearer token，空值拒绝启动 |

| `SANDBOX_MANAGER_BIND` | `0.0.0.0` | 控制台监听地址；只想本机用改 `127.0.0.1` |
| `SANDBOX_IMAGE` | `ghcr.io/forallcodesouls/sandbox-runtime:latest` | 可选，覆盖沙箱镜像（本地构建写 `sandbox-runtime:latest`） |
| `SANDBOX_DEFAULT_TTL` | `3600` | 默认存活秒数 |
| `SANDBOX_MAX_TTL` | `86400` | 单次上限 |
| `SANDBOX_MAX_TOTAL` | `20` | 同时存在的沙箱数 |
| `SANDBOX_GC_INTERVAL` | `30` | 过期扫描间隔 |
| `SANDBOX_DEFAULT_CPUS` | `1.0` | 默认 CPU 配额 |
| `SANDBOX_DEFAULT_MEMORY` | `1g` | 默认内存上限（含 swap 上限） |
| `SANDBOX_DEFAULT_PIDS` | `256` | 默认进程数上限 |
| `SANDBOX_READ_ONLY` | `true` | 只读 rootfs（`/tmp` `/run` `/var/log` 用 tmpfs） |
| `SANDBOX_HARDEN_EGRESS` | `false`（compose 里给的是 `true`） | 建沙箱前用一次性特权 helper 往宿主的 `INPUT` / `DOCKER-USER` / `raw.`+`mangle.PREROUTING` 插 DROP 规则，挡住「沙箱 → 宿主 / 内网 / 云元数据」 |
| `SANDBOX_NETWORK_EXTERNAL` | `true` | `false` = 断外网（装不了包） |
| `SANDBOX_ISOLATED_NETWORK` | `false` | `true` = 每个沙箱独立 network |
| `SANDBOX_SSH_ENABLED` | `true` | 是否给 SSH 入口 |
| `SANDBOX_SSH_BIND` | `0.0.0.0` | SSH 端口绑在哪；只让本机用可改 `127.0.0.1`（远程就连不上） |
| `SANDBOX_SSH_HOST` | 空 | 返回给调用方的 host；留空自动用请求的 Host 头推导 |
| `SANDBOX_LOG_LEVEL` | `INFO` | 日志级别 |
| `SANDBOX_AUTO_UPDATE` | `false`（compose 里也是 `false`） | 后台按间隔比对 `:latest` 的远端 digest，有新版就自己 pull；开了才生效 |
| `SANDBOX_AUTO_UPDATE_RESTART` | `true` | 自动/手动拉到新镜像后是否重启自身容器（重启约 3–5 秒，Web 会短暂失连） |
| `SANDBOX_UPDATE_INTERVAL` | `900` | 自动检查间隔（秒），最短 60 |
| `SANDBOX_MANAGER_IMAGE` | `ghcr.io/forallcodesouls/sandbox-manager:latest` | 拿来做比对的自身镜像引用；留空则从容器 `Config.Image` 读 |
| `SANDBOX_SELF_CONTAINER` | 空 | 自身容器名/ID；留空用 hostname（compose 下默认就对） |
| `SANDBOX_TERMINAL_ENABLED` | `true` | 浏览器内 Web 终端（`/ws/term/{id}`，websocket PTY，不用本地 SSH 密钥） |
| `SANDBOX_SNAPSHOT_DIR` | `/data/snapshots` | 快照归档目录（manager 自己的 `/data` 卷） |
| `SANDBOX_SNAPSHOT_TTL` | `2592000`（30 天） | 快照保留期，0 = 永久（GC 与 prune 按它清理） |
| `SANDBOX_RECORD_TTL` / `SANDBOX_RECORD_KEEP` | `604800` / `200` | 终端录制保留期与份数上限，0 = 不限 |
| `SANDBOX_BOOTSTRAP_RPM` / `SANDBOX_IP_RPM` | `600` / `1200` | 每个 key / 每个来源地址每分钟的请求上限（429 + Retry-After） |
| `SANDBOX_SECRET_KEY` | 空 | 设置后 ssh 私钥在库里以 `enc:v1:` AES-GCM 密文存放；空 = 明文（兼容旧库） |
| `SANDBOX_BACKUP_SHA256` | `true` | 备份旁生成 `.sha256` 并在 `POST /api/maintenance/backups/{name}/verify` 校验 |
| `SANDBOX_SNAPSHOT_VOLUME` | `sandbox-manager-snapshots` | 挂在上面那个路径的命名卷；tar helper 必须挂同一个卷，否则归档会写到宿主的一个空目录里 |
| `SANDBOX_SNAPSHOT_MAX_BYTES` | `2147483648` | 单个快照上限，超了删档并报错 |
| `SANDBOX_S3_BUCKET` | 空 | 填了就额外把快照传到 S3；失败只告警，本地副本保留 |
| `SANDBOX_S3_PREFIX` | `snapshots` | S3 object key 前缀（`<prefix>/<sid>/<file>`） |
| `SANDBOX_S3_REGION` / `SANDBOX_S3_ENDPOINT` / `SANDBOX_S3_ACCESS_KEY` / `SANDBOX_S3_SECRET_KEY` | 空 | 常规 S3 参数；endpoint 用于 MinIO/R2 这类兼容服务 |
| `SANDBOX_TLS` | `false` | `true` = uvicorn 自己终结 TLS，`https://<host>:55221`；`:8001` 只做 301 跳转 |
| `SANDBOX_TLS_CERT` / `SANDBOX_TLS_KEY` | `/data/tls/{fullchain,privkey}.pem` | 证书路径；文件不存在时首启自动生成自签（RSA-2048，10 年） |
| `SANDBOX_TLS_HOSTS` | 空 | 额外 SAN（逗号分隔）；hostname 与 `127.0.0.1` 自动带上 |
| `SANDBOX_PLAIN_PORT` | `8001` | HTTP→HTTPS 跳转监听端口 |
| `SANDBOX_METRICS_ENABLED` | `true` | `GET /metrics`（Prometheus 文本格式，免鉴权，建议防火墙收紧） |
| `SANDBOX_AUDIT_ENABLED` | `true` | 每个 `/api/*` 调用都落 sqlite 审计（actor / path / status / 耗时，自动裁到 2 万行） |
| `SANDBOX_KEY_MAX_SANDBOXES` / `SANDBOX_KEY_MAX_TTL` / `SANDBOX_KEY_RPM` | `0` | 新签 key 的默认配额：沙箱个数、TTL 上限、每分钟请求数；0 = 不限，签发时可用同名 JSON 字段覆盖 |
| `SANDBOX_IDLE_STOP` | `true` | 长时间无 exec/文件/终端操作的沙箱原地 `stop`（卷保留），下次操作自动 `start` 并把这期间的时间补回 TTL |
| `SANDBOX_IDLE_SECONDS` / `SANDBOX_IDLE_CHECK` | `1800` / `60` | 空闲判定阈值与扫描间隔（秒） |
| `SANDBOX_KEEP_IMAGES` | `2` | 维护接口保留的运行时镜像 tag 数量提示 |
| `SANDBOX_DISK_WARN_PERCENT` | `80` | `/data` 或 `/var/lib/docker` 超过该比例时 `GET /api/maintenance` 报 `disk_pressure` |
| `SANDBOX_SNAPSHOT_TTL` | `0` | 快照保留秒数，0 = 永久；GC 每轮顺手清理过期归档 |
| `SANDBOX_SNAPSHOT_ON_DELETE` | `false` | `true` = 销毁沙箱前自动打一个 `pre-delete-*` 快照 |
| `SANDBOX_PORT_PROXY` | `true` | 开 `/p/{sandbox}/{port}/...` 反向代理，把沙箱内 Web 服务暴露到控制台同端口 |
| `SANDBOX_NODE` | `local` | 节点名，出现在 `/api/info` 与维护报表里 |
| `SANDBOX_COMPOSE_PATH` | `/data/compose.rendered.yaml` | `GET /api/compose` 生成的 compose 落盘位置，用于修漂移 |
| `SANDBOX_AUDIT_JSONL` | `/data/audit.jsonl` | 审计 JSONL 落盘位置，32 MiB 滚动 |
| `SANDBOX_AUDIT_SINK` | 空 | 审计批量外发地址（POST `{"items":[...]}`） |
| `SANDBOX_ALERT_WEBHOOK` | 空 | 告警推送地址（磁盘/停机/过期/冻结） |
| `SANDBOX_RECORD_TERMINAL` | `true` | 每个浏览器终端落一个 asciinema `.cast` |
| `SANDBOX_RECORD_DIR` | `/data/recordings` | 录制目录 |
| `SANDBOX_BACKUP_DIR` | `/data/backups` | sqlite `VACUUM INTO` 备份目录 |
| `SANDBOX_BACKUP_KEEP` | `7` | 保留的备份份数 |
| `SANDBOX_BACKUP_INTERVAL` | `86400` | 自动备份间隔秒，0 关闭 |
| `SANDBOX_PORT_PROXY_WS` | `true` | 反代是否透传 websocket |
| `SANDBOX_PORT_PROXY_RPM` | `0` | 每 沙箱+端口 每分钟请求预算 |
| `SANDBOX_OIDC_ENABLED` | `false` | 是否启用 OIDC 登录 |
| `SANDBOX_OIDC_ISSUER` | 空 | provider issuer（`https://...`） |
| `SANDBOX_OIDC_CLIENT_ID` | 空 | OIDC client id |
| `SANDBOX_OIDC_CLIENT_SECRET` | 空 | OIDC client secret |
| `SANDBOX_OIDC_REDIRECT_URI` | `/api/oidc/callback` | 回调地址（必须与 provider 一致） |
| `SANDBOX_OIDC_GRANT_SCOPE` | `write` | 登录用户拿到的 scope |
| `SANDBOX_OIDC_ALLOWED_DOMAINS` | 空 | 允许的邮箱域，逗号分隔 |
| `SANDBOX_SESSION_SECRET_PATH` | `/data/session.secret` | 控制台会话 cookie 的签名密钥，缺失时自动生成（0600） |
| `SANDBOX_TEMPLATES` | 空 | JSON 覆盖模板表，默认 `base` / `python` / `node` |

### 3.1 多 key 与 scope

`SANDBOX_API_KEY` 视作 **bootstrap admin**。其余 key 从控制台「密钥」按钮或 API 签发，库里只存 `sha256` 哈希和展示前缀，明文只在签发那一刻出现一次：

```bash
curl -s -X POST $API/api/keys -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' -d '{"label":"ci","scope":"read"}'
# {"id":"...","key":"sbx_xxxxx","scope":"read",...}
```

| scope | 能做什么 |
|---|---|
| `read` | 列表、看单个、下载文件、看统计/快照/日志 |
| `write` | 以上 + 建/删沙箱、exec、上传、续期、快照、Web 终端、分享 |
| `admin` | 以上 + 签发/吊销 key、SSH 私钥、审计、更新、TLS |

`DELETE /api/keys/{id}` 吊销（`env` 这个 id 拒绝吊销，防止把自己锁死）。连续 10 次认证失败来源会被限流 60 秒。

### 3.2 模板镜像

`python` / `node` 模板由 CI 从同一个 `sandbox/Dockerfile` 用 build-arg 构建（`EXTRA_PIP` / `EXTRA_NPM`），预装 numpy/pandas/jupyterlab 或 typescript/pnpm/yarn，建沙箱时 `{"template":"python"}` 即免去每次 `pip install`。想让自建镜像进模板表，用 `SANDBOX_TEMPLATES` 覆盖：

```json
{"base":"ghcr.io/···/sandbox-runtime:latest","data":"ghcr.io/···/my-data-image:1.0"}
```

---

### 3.3 配额、空闲停机、反代与维护

**按 key 配额**：`POST /api/keys` 可带 `max_sandboxes`、`max_ttl`、`rpm`（0 = 不限）。沙箱按创建者的 key label 记账，超配额返回 `429`；`max_ttl` 会把请求里的 TTL 压到上限；`rpm` 是每 key 每分钟滑动窗口计数。

**空闲停机**：`SANDBOX_IDLE_STOP=true` 时，GC 每 `SANDBOX_IDLE_CHECK` 秒扫一遍，把超过 `SANDBOX_IDLE_SECONDS` 没有 exec / 文件 / 终端活动的沙箱 `stop` 掉（卷和记录都留着，状态显示 `exited`）。下次 exec、读写文件或开终端时自动 `start`，并把睡过去的时间补回 `expires_at`，所以暂停不吃 TTL。开着终端不会被动停。

**端口反代**：沙箱里跑 `python -m http.server 8080` 之后，直接访问 `/p/{id}/8080/`，不必在宿主上发布端口。反代只走 docker 网络内的容器 IP，鉴权照旧（Bearer 或会话 cookie）。

**维护**：`GET /api/maintenance` 给出 `/data` 和 `/var/lib/docker` 的占用、镜像/卷体积和 `disk_pressure`；`POST /api/maintenance/prune` 删除 dangling 镜像与超过 `SANDBOX_SNAPSHOT_TTL` 的快照（支持 `dry_run`）。控制台右上角「维护」按钮就是这两个接口，顺带把渲染好的 compose 展示出来。

**会话 cookie**：控制台保存 key 时会顺手 `POST /api/session` 换一枚 HttpOnly + SameSite=Lax 的 cookie（`SANDBOX_TLS=true` 时自动加 `Secure`），之后刷新页面即使 localStorage 被清也能用；key 被吊销时 cookie 一并失效。

### 3.4 审计外发、告警、录制与备份（1.4.0 新增）

**审计三路**：除了 sqlite（`/api/audit`）之外，每次 API 调用还会追加到 `SANDBOX_AUDIT_JSONL`（默认 `/data/audit.jsonl`，32 MiB 滚动 `.1`–`.4`），并可选批量 `POST {"items":[...]}` 到 `SANDBOX_AUDIT_SINK`（Splunk/Loki/自建 collector 都吃这个格式）。队列满或对端挂掉只会丢日志，不会拖慢请求。

**告警 webhook**：`SANDBOX_ALERT_WEBHOOK` 配了就推单个 JSON 对象，事件有 `disk_pressure`、`sandbox_idle_stopped`、`sandbox_expired`、`sandbox_frozen`；同名事件 30 分钟内只发一次，避免刷屏。

**终端录制**：每次浏览器 PTY 落一个 asciinema v2 的 `.cast` 到 `SANDBOX_RECORD_DIR`，`GET /api/recordings` 列表、`GET /api/recordings/{name}` 下载，`asciinema play xxx.cast` 就能回放。单个文件超过 `SANDBOX_RECORD_MAX_BYTES` 后停止写入。

**冻结 / 解冻**：`POST /api/sandboxes/{id}/freeze` 走 `docker pause`（CPU 停、内存留），比停机更省恢复时间；冻结时间同样计入 TTL 补偿，`/thaw` 或任意 exec 会自动解冻。

**文件断点续传**：`GET .../files?path=` 支持 `Range: bytes=a-b`（返回 206 + `Content-Range`），`?list=true` 返回 JSON 目录列表（名称/类型/大小/mtime），控制台可以直接做文件浏览器。

**数据库备份**：GC 每 `SANDBOX_BACKUP_INTERVAL` 秒做一次 `VACUUM INTO`，落 `SANDBOX_BACKUP_DIR`，只留最新 `SANDBOX_BACKUP_KEEP` 份；也可以 `POST /api/maintenance/backup` 手动触发，`GET /api/maintenance/backups` 看列表。`POST /api/maintenance/backup?full=true` 额外把录制、快照、审计 JSONL 与 TLS 打进 `bundle-*.tar.gz`（数据库与整包各自独立轮转，刚写的那个不会被自己删掉）。两份都带 `.sha256` 旁文件，`POST /api/maintenance/backups/{name}/verify` 重新哈希核对。

**镜像 GC 真的会删**：`SANDBOX_KEEP_IMAGES` 以前只是文档，现在 `prune` 会按 `created` 排序，保留每个 runtime 仓库最新的 N 个 tag，剩下的 `images.remove` 掉（`dry_run` 会先列出 `stale_image_tags`）。

**Websocket 反代**：`/p/{id}/{port}/...` 同时支持 `ws://`——沙箱里跑 Jupyter / code-server 这类页面能直接用，帧双向透传，子协议沿用上游。`SANDBOX_PORT_PROXY_RPM` 可给每个 沙箱+端口 加每分钟预算。

**OIDC 单点登录（可选）**：配 `SANDBOX_OIDC_ENABLED/ISSUER/CLIENT_ID/CLIENT_SECRET` 之后访问 `/api/oidc/login` 走标准 code + PKCE，ID token 在这里用 JWKS 验 RS256 签名、iss/aud/exp/nonce，签发和 API key 同一枚会话 cookie（`SANDBOX_OIDC_GRANT_SCOPE` 默认 `write`，`SANDBOX_OIDC_ALLOWED_DOMAINS` 可限定邮箱域）。key 登录仍然保留，bootstrap key 仍是 admin。

---

## 4. Web 控制台

地址 `http://<host>:55221`。

- **首次**：输入 API Key（存 localStorage，只在这台浏览器里）
- **卡片**：状态点、CPU/内存、SSH 端口、剩余时间倒计时（<10 分钟变黄、<2 分钟变红）
- **新建**：名称 / 存活时间 / 内存 / CPU / 进程数 / SSH 开关 / 外网开关；建完自动下载 `<id>.key` 并打开终端
- **终端**：Enter 执行、↑↓ 翻历史，stdout/stderr 分色，尾部显示 `exit code · 耗时`
- **文件**：拖拽多文件上传、按路径下载、一键 `ls -la /workspace`
- **分享 / 续 1h / 销毁**
- **Web 终端**：卡片点「Web 终端」直接在浏览器里开 PTY（xterm.js over `/ws/term`），自动适应窗口大小，不用导出 SSH 私钥。xterm / FitAddon 已随镜像内置在 `/static/vendor/xterm/`，不依赖境外 CDN；连终端前先用 API key 换一张 60 秒一次性票据，key 不再出现在 URL、访问日志和浏览器历史里
- **监控**：顶栏「监控」每 2 秒刷 `/api/host` + 每个沙箱的 `/api/sandboxes/{id}/stats`，CPU/内存进度条
- **密钥**：顶栏「密钥」签发/吊销，选 `read` / `write` / `admin`
- **快照**：卡片「快照」打点、列表、回滚（`confirm` 二次确认）、删除
- **日志**：卡片「日志」看该容器最近 200 行 stdout/stderr（带 docker 时间戳）
- **维护**：顶栏「维护」显示磁盘水位、悬空镜像/过期快照清理（支持试清理）和渲染好的 compose
- **模板**：新建弹窗里选 `base` / `python` / `node`，直接拿到预装栈的镜像

分享链路：卡片上点「分享」→ 生成 `http://<host>:55221/s/<token>` → 对方打开是同一套界面的**分享模式**，只能执行命令和读写文件，没有新建、没有删除、没有续期、看不到 SSH 私钥。重新生成会让旧链接立即失效，也可以单独撤销。

---

## 5. API

所有 `/api/*`（除 `/api/share/*`）需要 `Authorization: Bearer $SANDBOX_API_KEY`，也接受 `X-API-Key` 头。

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/sandboxes` | 建沙箱，返回 id + SSH 私钥（`ttl_seconds: 0` 表示永久，不自动回收） |
| GET | `/api/sandboxes` | 列表（含剩余 TTL、SSH 端口、share_token） |
| GET | `/api/sandboxes/{id}` | 单个 |
| POST | `/api/sandboxes/{id}/exec` | 执行命令 |
| GET/PUT | `/api/sandboxes/{id}/files?path=` | 下载 / 上传（PUT 的 raw body 即文件内容） |
| POST | `/api/sandboxes/{id}/renew` | `{"ttl_seconds":3600}` |
| POST | `/api/sandboxes/{id}/ssh` | 轮换 SSH 密钥（旧密钥立即失效） |
| GET | `/api/sandboxes/{id}/ssh-key` | 再取一次已保存的 SSH 私钥（仅管理端 key） |
| POST | `/api/sandboxes/{id}/share` | 生成分享链接（重新生成顶掉旧的） |
| DELETE | `/api/sandboxes/{id}/share` | 撤销分享 |
| DELETE | `/api/sandboxes/{id}` | 销毁：容器 + 两个卷 + 网络 |
| GET | `/api/logs?lines=300` | 管理端最近日志（内存环形缓冲，最多 2000 行；Web 上「日志」按钮用的就是它） |
| GET | `/api/share/{token}` | 公开：沙箱概览（不含 SSH 信息） |
| POST | `/api/share/{token}/exec` | 公开：执行命令 |
| GET/PUT | `/api/share/{token}/files?path=` | 公开：读写文件 |
| GET | `/healthz` | 免鉴权健康检查 |
| GET | `/api/templates` | 可用模板 → 镜像 ref |
| GET | `/api/sandboxes/{id}/stats` | 实时 CPU / 内存（已扣 cache）/ 进程数 / 网络 / 工作区与家目录占用 |
| GET | `/api/host` | 宿主机总览（核数、内存、`/data` 剩余、各沙箱聚合） |
| GET/POST | `/api/keys` | 列出 / 签发 key（POST 的明文只返回一次） |
| DELETE | `/api/keys/{id}` | 吊销 |
| GET | `/api/audit?limit=100` | 审计尾部（admin） |
| GET/POST | `/api/sandboxes/{id}/snapshots` | 列快照 / `{"label":"..."}` 打快照（tar.gz 卷归档，可选传 S3）；加 `?async=true` 返回 202 + job id |
| POST | `/api/sandboxes/{id}/restore` | `{"snapshot_id":...}` 回滚（先停容器、清卷、解包、恢复原运行状态）；同一沙箱同时只允许一个快照/恢复（否则 409） |
| GET | `/api/jobs`、`/api/jobs/{id}` | 后台任务列表与状态（落 sqlite，重启后把中断的任务标记为 interrupted） |
| GET | `/api/snapshots/{id}/download` | 下载归档 |
| DELETE | `/api/snapshots/{id}` | 删快照（只删记录与本地文件） |
| GET/POST | `/api/tls` | 看 TLS 状态 / `{"regenerate":true,"hosts":[...]}` 重签（重启生效） |
| POST | `/api/sandboxes/{id}/terminal` | 领一张 60 秒一次性终端票据（`{"ticket","ws_path"}`，write scope） |
| WS | `/ws/term/{id}?ticket=...` | 浏览器终端：二进制帧是按键，文本帧 `{"type":"resize","cols":..,"rows":..}` 改窗口；`?key=` 仍兼容脚本 |
| GET | `/metrics` | Prometheus 指标（`sandbox_manager_requests_total` 等） |
| GET | `/api/sandboxes/{id}/logs?tail=200` | 容器 stdout/stderr（带 docker 时间戳，`?since=` 可替代 tail） |
| GET | `/api/maintenance` | 磁盘水位、镜像/卷占用、空闲停机与快照/录制保留策略 |
| POST | `/api/maintenance/prune` | `{"images":true,"snapshots":true,"dry_run":false}` 清悬空镜像 + 过期快照，返回释放字节 |
| GET | `/api/audit/export?format=csv` | 审计导出（`since` / `until` / `actor` / `limit`，支持 `format=json`） |
| POST/DELETE | `/api/session` | `{"key":"..."}` 换一枚 HttpOnly 会话 cookie / 退出登录（控制台不再把 key 留在 localStorage） |
| GET | `/api/compose` | 按当前运行配置渲染 compose（落盘 `SANDBOX_COMPOSE_PATH`），用来修自更新后的漂移 |
| GET | `/api/snapshots/{id}/diff?other=` | 快照与当前沙箱（或另一快照）相比的新增/删除文件 |
| ANY | `/p/{id}/{port}/{path}` | 反代到沙箱内的 HTTP 服务，鉴权规则同 `/api/*`（cookie 也可） |
| WS | `/p/{id}/{port}/{path}` | 同一路径的 websocket 透传（Jupyter / code-server 用） |
| POST | `/api/sandboxes/{id}/freeze` | `docker pause`：CPU 停、内存留、TTL 冻结 |
| POST | `/api/sandboxes/{id}/thaw` | 解冻并把冻结的时间补回 TTL |
| GET | `/api/sandboxes/{id}/files?list=true` | 目录列表（名称/类型/字节/mtime） |
| GET | `/api/recordings` | 终端录制列表；`GET /api/recordings/{name}` 下载 `.cast` |
| POST | `/api/maintenance/backup` | 立刻 `VACUUM INTO` 一份 sqlite；`GET /api/maintenance/backups` 列表 |
| GET | `/api/oidc/login` · `/api/oidc/callback` · `/api/oidc/status` | OIDC 登录（配了才可用，签发同一枚会话 cookie） |

```bash
export API=http://127.0.0.1:55221 KEY=<你的 key>

# 建一个 30 分钟、2 核 2G 的沙箱
curl -s -X POST $API/api/sandboxes \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"name":"demo","ttl_seconds":1800,"cpus":2,"memory":"2g"}' | jq .

# 在里面跑命令
curl -s -X POST $API/api/sandboxes/<id>/exec \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"command":"cd /workspace && git clone https://github.com/x/y && ls","timeout":300}' | jq .

# 上传 / 下载
curl -s -X PUT "$API/api/sandboxes/<id>/files?path=src/main.py" \
  -H "Authorization: Bearer $KEY" --data-binary @./main.py
curl -s "$API/api/sandboxes/<id>/files?path=src/main.py" \
  -H "Authorization: Bearer $KEY" -o ./out.py

# 销毁
curl -s -X DELETE $API/api/sandboxes/<id> -H "Authorization: Bearer $KEY"
```

`exec` 的实现细节：`bash -lc` 执行、工作目录默认 `/workspace`、外层 `timeout -k 5 N` 兜底（超时返回 `exit_code=124`）；stdout/stderr 各截断到 400KB 并标记 `truncated`；路径只能落在 `/workspace` 或 `/home/sandbox` 内，`..` 穿越会被 400 拒绝。

常驻服务请自己后台化，否则 exec 会等到超时：

```bash
nohup ./server > /tmp/server.log 2>&1 &
```

---

## 6. 接入方

### 6.1 HTTP + function schema

`examples/tools.json` 是一份可以直接塞进 function calling 的 schema（`sandbox_create` / `sandbox_exec` / `sandbox_write_file` / `sandbox_read_file` / `sandbox_destroy`）。任何能发 HTTP 的 Agent 都能用。

### 6.2 命令行客户端（纯标准库，无依赖）

```bash
export SANDBOX_MANAGER_URL=http://<host>:55221
export SANDBOX_API_KEY=<你的 key>

python3 scripts/sandboxctl.py create --name demo --ttl 3600
python3 scripts/sandboxctl.py list
python3 scripts/sandboxctl.py exec <id> -- bash -lc "python3 -m venv .venv && .venv/bin/pip install requests"
python3 scripts/sandboxctl.py put <id> ./app.py app.py
python3 scripts/sandboxctl.py get <id> app.py ./back.py
python3 scripts/sandboxctl.py ssh <id>
python3 scripts/sandboxctl.py rm <id>
```

`cli/sbx` 是另一个更短的命令行（只需要 `requests`），覆盖新接口：

```bash
export SANDBOX_URL=http://<host>:55221 SANDBOX_API_KEY=<你的 key>
./cli/sbx ls
./cli/sbx new --name demo --ttl 2h
./cli/sbx sh <id> 'uname -a'
./cli/sbx logs <id> --tail 50
./cli/sbx snap <id> --label before-refactor
./cli/sbx prune --dry-run
./cli/sbx compose > compose.yaml
```

### 6.3 SSH / scp / sftp

创建时返回的私钥被 `sandboxctl` 存到 `~/.ssh/sandbox-<id>`（权限 600）：

```bash
ssh -i ~/.ssh/sandbox-<id> -p <port> sandbox@<host>
scp -i ~/.ssh/sandbox-<id> -P <port> ./app.py sandbox@<host>:/workspace/
```

密钥丢了就 `POST /api/sandboxes/{id}/ssh` 换一把新的，或者干脆重建沙箱。

---

## 7. 安全模型

### 已内置

| 项目 | 做法 |
|---|---|
| 文件不落主机 | 主机目录**不做任何 bind mount**，只挂两个命名卷（`workspace` + `home`），删沙箱时 `volume rm` |
| 权限 | `cap_drop=ALL`，只回补 sshd 必需的 8 个（CHOWN/SETUID/SETGID/DAC_OVERRIDE/FOWNER/KILL/SYS_CHROOT/AUDIT_WRITE） |
| 提权 | `no-new-privileges`，无 sudo，容器内普通用户 `sandbox`(uid 1000) |
| 文件系统 | 只读 rootfs；`/tmp` `/run` `/var/log` 是 tmpfs；`/workspace` `/home/sandbox` 是卷 |
| 资源 | `--memory` + swap 上限、`--cpus`、`--pids_limit` |
| 逃逸 | 沙箱**碰不到 docker.sock**，无法建特权容器、无法挂载主机路径 |
| 销毁 | 容器 force remove + 两个卷删除 + 隔离网络删除，SSH 端口同时失效 |

### 需要你决定

1. **控制台暴露面**：默认 `0.0.0.0:55221`，方便局域网访问；只想本机用改 `SANDBOX_MANAGER_BIND=127.0.0.1` 走 SSH 隧道。**不要直接裸奔公网**——拿到 API Key 等于拿到宿主 root，因为 manager 握着 docker.sock。要公网用就套一层 TLS 反代（Nginx / Caddy）并加 IP 白名单。
2. **禁止沙箱摸宿主内网 / 云元数据**：默认已自动做掉。`SANDBOX_HARDEN_EGRESS=true`（compose 里就是这个值）时，manager 会在建沙箱前起一个几秒钟的特权 helper 容器（`--network host --privileged`），往宿主的 netfilter 表插带 `sandbox-egress` 注释的 DROP 规则，插完即删。三处落点，缺一不可：

   - `filter INPUT`：沙箱发往**宿主自己地址**的流量（公网 IP、docker 网关 IP 上的 `55221` 控制台、宿主 sshd、docker-proxy 端口）是本机投递，只经过 `INPUT`，所以按源网段整体 DROP 一条就够。
   - `filter DOCKER-USER`：**转发**流量（容器互访、内网、局域网、VPN）。按目的地址 DROP `10/8`、`172.16/12`、`192.168/16`、`169.254/16`、`100.100.100.200`，以及宿主公网 IP。
   - `raw PREROUTING` + `mangle PREROUTING`：同一批目的地址再写一份。发布端口的包会先被 Docker 的 `nat` 规则 DNAT 到容器，回环场景还会被 SNAT 成宿主桥网关地址 —— 等它走到 `filter` 时源地址已经不是沙箱网段了，`INPUT` / `DOCKER-USER` 都匹配不上。`raw`（conntrack 之前）和 `mangle`（DNAT 之前）看到的还是原始地址，所以这一层才是堵发布端口的关键。

   合起来：沙箱碰不到宿主、碰不到任何容器和局域网、碰不到云元数据（那里能直接掏出实例凭据），但公共互联网照旧可达，装包不受影响。helper 会同时往 nft 和 legacy 两套规则集写入，并在日志里打 `input= docker-user= raw= mangle= nat-docker=` 的计数 —— `nat-docker` 非零的那个二进制才是 Docker 真正在用的规则集。

   不想让 manager 自己动手时，把 `SANDBOX_HARDEN_EGRESS` 设为 `false`，改在宿主机手动执行同一套规则：

   ```bash
   sudo ./scripts/harden-egress.sh apply    # 自动查网段，按上面三处落点写 DROP
   sudo ./scripts/harden-egress.sh show
   sudo ./scripts/harden-egress.sh remove
   ```

   规则不持久，重启后要重跑（自动模式在建沙箱时会自动补，手动模式需要自己补或 `netfilter-persistent save`）。

   实测提醒：不加这条规则时，沙箱内 `curl http://<宿主网关>:55221/healthz` 是通的（实测 200），`<网关>:2222` 还能摸到宿主 sshd 的 banner。

3. **完全断网**：`SANDBOX_NETWORK_EXTERNAL=false`。
4. **沙箱之间隔离**：`SANDBOX_ISOLATED_NETWORK=true`，每个沙箱一个 network，销毁时一起删。
5. **分享链接**：token 等价于这个沙箱的 shell 权限，别往公开群发；用完就撤销。

---

## 8. CI：Actions 构建镜像

`.github/workflows/build.yml`：push 到 `main` 时先跑 `tests/test_e2e.py`，再 buildx 出两个镜像（`linux/amd64` + `linux/arm64`），推到

- `ghcr.io/<owner>/sandbox-manager:latest`
- `ghcr.io/<owner>/sandbox-runtime:latest`

同时打 `:<短 sha>`、`:<分支名>` 两个 tag。也可以在 Actions 页面手动 `workflow_dispatch`。

首次要注意：**GHCR 包默认 private**，要么改成 Public，要么服务器 `docker login ghcr.io`。

---

## 9. 运维

```bash
docker compose logs -f manager    # 日志
docker compose down               # 停 manager（沙箱还在，记录还在）
make clean                        # manager + 所有沙箱容器/卷/网络
make test                         # 不需要 docker 的端到端测试

docker ps --filter "label=sandbox.managed=true"
docker volume ls --filter "label=sandbox.managed=true"
```

- TTL：`SANDBOX_DEFAULT_TTL` 默认 3600s、上限 `SANDBOX_MAX_TTL`，GC 每 `SANDBOX_GC_INTERVAL` 秒扫一次
- 并发上限 `SANDBOX_MAX_TOTAL`（默认 20），超了返回 409
- 重启对账：容器没了的记录自动删除并清卷；无主容器/卷也会被回收
- 用 Dockge 的话，等价操作是 stack 页面上的 **Restart** / **Update**（Update 只重拉 manager 镜像，沙箱照旧），日志直接看 Dockge 的日志面板；上面的 `docker` 命令在服务器终端里跑结果一样

### 9.1 自更新（不用去 Dockge 点 Update）

manager 自己就能拉新版：它只用 `docker.sock`，不需要特权，也不碰宿主机文件。

- 手动：控制台顶栏 **更新** 按钮 → 先比对远端 digest，有新版本才提示，确认后 `POST /api/update {"restart": true}` 拉镜像并重启自身（约 3–5 秒，页面会短暂失连后自动恢复）
- 命令行：`curl -s -X POST -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' -d '{"restart":true}' http://host:55221/api/update`
- 只看不拉：`GET /api/update`，返回 `image` / `local_digest` / `remote_digest` / `update_available` / `checked_at`
- 全自动：`.env` 里设 `SANDBOX_AUTO_UPDATE=true`，每 `SANDBOX_UPDATE_INTERVAL` 秒比对一次，有新 digest 就 pull，`SANDBOX_AUTO_UPDATE_RESTART=true`（默认）时顺带重启自己。拉成功后还会顺手刷新 sandbox-runtime 镜像，新沙箱直接拿到同批构建

判定依据是镜像 digest 而不是 tag：CI 每次 push 都会给 `:latest` 换一个新 digest，所以「代码合了就自动生效」是成立的；但**回滚**不会被识别（远端 digest 只会前进），要回滚就把 tag 改成固定 revision 再手动重建。

---

## 10. 目录结构

```
sandbox-manager/
├── .github/workflows/build.yml  # CI：测试 + 双架构镜像推 GHCR
├── docker-compose.yml           # 拉 GHCR 镜像，控制台 55221
├── Dockerfile.manager
├── requirements.txt / requirements-dev.txt
├── .env.example
├── app/
│   ├── config.py                # 全部开关走环境变量
│   ├── models.py                # 请求/响应 schema
│   ├── store.py                 # SQLite（含 share_token 迁移）
│   ├── sandbox.py               # 创建 / exec / 文件 / 分享 / 销毁 / GC
│   ├── main.py                  # HTTP + 分享接口 + 页面托管
│   └── static/index.html        # Web 控制台（单文件，零依赖）
├── sandbox/
│   ├── Dockerfile               # 沙箱镜像（debian 12 + 工具链）
│   ├── sshd_config              # 仅公钥、禁 root、禁转发
│   └── entrypoint.sh            # 注入公钥、修卷属主、起 sshd
├── scripts/
│   ├── sandboxctl.py            # CLI 客户端
│   └── harden-egress.sh         # 宿主机 DOCKER-USER 加固
├── tests/
│   ├── fake_docker.py           # 进程内假 Docker 引擎
│   └── test_e2e.py              # 130+ 项端到端断言
├── docker/
│   └── entrypoint-manager.sh    # manager 启动：可选 TLS 证书自检后起 uvicorn
└── examples/tools.json          # function calling schema
```

---

## 11. 自测（不需要 Docker）

```bash
pip install -r requirements.txt -r requirements-dev.txt
make test
```

覆盖 130+ 项断言：鉴权、scope（read 能读不能删、admin 才能看审计/签 key）、吊销即失效、创建时的加固参数（cap_drop / no-new-privileges / read_only / 限额 / 只挂两个卷）、exec 的 stdout/stderr/退出码/超时、文件上传下载、路径穿越拦截、分享链接的发放/执行/读写/撤销、分享不能删沙箱、续期、列表、删除后容器与两个卷同时消失、TTL 回收、模板白名单、`/metrics`、`/api/host` 与实时 stats、快照打点→改动→回滚后文件复原、快照下载/删除、自签证书生成并带 SAN、控制台页面可访问。

覆盖不到的：真实隔离强度、`sshd` 在只读 rootfs + 降权 cap 下能否起来、tmpfs 参数内核是否接受、xterm 终端在真实浏览器里的手感——这些必须真机跑 `make smoke` 或直接开控制台点。

---

## 12. 已知限制

- exec 输出超过 `SANDBOX_MAX_OUTPUT_BYTES`（默认 400KB）会截断并标记 `truncated`，要全量走文件接口
- exec 靠容器内 `timeout` 兜底；命令 fork 的后台进程一直占着 stdout 时会挂到进程退出，常驻服务务必 `nohup ... >/dev/null 2>&1 &`
- 单机部署，不做多节点调度；多机就每台一套，上层按沙箱 id 路由
- 卷不跨主机，删了就是真没了；要留产物先用 `/files` 或 `sandboxctl get` 拿回来
- 分享链接和主控制台共用一个端口，跨公网务必套 TLS

---

## 13. License

MIT
