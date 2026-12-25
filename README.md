# Sandbox Manager 使用手册（新手版）

按需发放**一次性、隔离、可自毁的 Linux 开发容器**，自带 Web 控制台、浏览器终端、文件浏览、快照与备份。

一句话理解：**你在网页上点一下，服务器上就多出一台干净的 Linux 小机器；你在里面随便折腾（装包、删文件、跑死循环），点“销毁”之后它连同磁盘一起消失，服务器上不会留下任何东西。**

适合用它的人：

- 让 AI Agent / CI 有个"可以随便跑命令"的地方，跑完即焚
- 给别人演示代码，不想在自己机器上装一堆依赖
- 临时需要一个干净环境复现 bug、验证脚本
- 教学 / 面试 / 试运行不可信脚本

不适合：跑生产服务、需要 GPU、需要持久化数据（除非你自己做快照/备份）。

### 文档地图

这份 README 是**主线**：装起来、用起来、遇坑怎么办。深入的东西拆成了两份，别在 README 里翻半天：

| 文档 | 什么时候看 | 内容 |
|---|---|---|
| 本页 README | 第一次装、日常点鼠标 | 原理、部署（4 种方式）、控制台按钮、环境变量、安全、FAQ |
| [docs/API.md](docs/API.md) | 要接 API / 写脚本 / 接 CI | 70 个端点逐个列：方法、路径、scope、参数、curl 示例、错误码 |
| [docs/OPERATIONS.md](docs/OPERATIONS.md) | 已经上线，要长期维护 | 巡检、升级、**回滚**、备份/恢复演练、迁移、容量、月检清单 |
| [docs/AUDIT.md](docs/AUDIT.md) | 想确认「这套东西到底安不安全」 | 风险账本：路径 / 鉴权 / 注入 / 并发 / 误操作逐条，标注已修、已确认安全、接受，附复核命令 |
| [docs/ROADMAP.md](docs/ROADMAP.md) | 想知道下一步做什么 | P0/P1/P2 三档，每项写清用途、收益、成本、风险 |
| [docs/FOOTPRINT.md](docs/FOOTPRINT.md) | 在意镜像多大、内存占多少 | 体积/内存实测：改了什么、省了多少 MB、为什么不再往下砍 |

只想先跑起来：跳到 [方式 A](#方式-adocker-compose推荐90-的人用这个)，复制那 6 行命令就够了。

---

## 目录

1. [30 秒了解它是怎么工作的](#1-30-秒了解它是怎么工作的)
2. [准备工作](#2-准备工作)
3. [部署（选一种方式）](#3-部署选一种方式)
4. [第一次使用：建一个沙箱](#4-第一次使用建一个沙箱)
5. [控制台每个按钮是干什么的](#5-控制台每个按钮是干什么的)
6. [概念速查表](#6-概念速查表)
7. [环境变量完整说明](#7-环境变量完整说明)
8. [API 快速上手](#8-api-快速上手)
9. [命令行工具](#9-命令行工具)
10. [安全须知（必读）](#10-安全须知必读)
11. [日常运维](#11-日常运维)
12. [故障排查](#12-故障排查)
13. [常见问题 FAQ](#13-常见问题-faq)
14. [开发与测试](#14-开发与测试)
15. [目录结构与已知限制](#15-目录结构与已知限制)
16. [附录 A：场景配方（可直接抄）](#附录-a场景配方可直接抄)

---

## 1. 30 秒了解它是怎么工作的

```text
        你的浏览器
            │  http://服务器:55221
            ▼
   ┌──────────────────────┐        ┌──────────────────────────┐
   │ manager 容器          │  控制  │ sandbox 容器 × N           │
   │ FastAPI + SQLite + UI │───────►│ 普通用户 / 只读根文件系统   │
   │ 唯一持有 docker.sock  │        │ workspace 卷 + home 卷     │
   └──────────────────────┘        │ sshd（随机宿主端口）       │
                                   └──────────────────────────┘
```

- **manager**：一个容器，跑网页和接口，负责"建 / 跑命令 / 传文件 / 删"。它是唯一能碰 Docker 的组件。
- **sandbox**：真正干活的容器。镜像里自带 git、python3、pip、node、npm、gcc、vim、jq、ripgrep、sqlite3。
- **数据**：所有元数据在 SQLite（`manager-data` 卷）。重启 manager 后，原来的沙箱还在，能接着用。

一个沙箱的一生：

```text
创建 → 建两个卷 → 建容器 → 启动 → 记库 → 返回 id + SSH 私钥（只给一次）
     → 跑命令 / 传文件 / 开终端 / SSH（可以很多个一起）
     → TTL 到点自动销毁   或   点“销毁”立刻删（容器 + 卷 + 网络）
```

**关键点：环境里没有 bind mount。** 你写的东西只在沙箱自己的卷里，宿主机上的文件一个字节都不会被动。

---

## 2. 准备工作

| 项目 | 要求 |
|---|---|
| 服务器 | Linux（Debian/Ubuntu/CentOS 都行），1 核 2G 起，20 GB 磁盘 |
| Docker | 20.10+，`docker compose` 插件可用（`docker compose version` 有输出） |
| 端口 | 默认 **55221**（控制台）；沙箱 SSH 用随机高位端口 |
| 权限 | 能用 `docker` 的普通用户即可；加固网络那一步需要容器内特权（自动完成） |
| 网络 | 服务器能访问 `ghcr.io`（拉镜像）；能访问公网（沙箱装包） |

检查一下：

```bash
docker version
docker compose version
ss -lntp | grep 55221      # 端口别被别的服务占了
df -h /var/lib/docker      # 至少留 20 GB
```

> 如果你只是本地玩玩，`127.0.0.1` 也够用，不需要开防火墙。

---

## 3. 部署（选一种方式）

### 方式 A：docker compose（推荐，90% 的人用这个）

```bash
git clone https://github.com/ForAllCodeSouls/sandbox-manager.git
cd sandbox-manager

cp .env.example .env
# 生成一个随机 key，复制到 .env 的 SANDBOX_API_KEY
openssl rand -hex 32
vim .env

docker compose pull
docker compose up -d
docker compose ps
docker compose logs -f manager     # 看到 Uvicorn running on http://0.0.0.0:8000 就好了
```

`.env` 最少只需要改一行：

```ini
SANDBOX_API_KEY=你刚生成的那串 64 位十六进制
```

镜像地址已写死在 `docker-compose.yml` 里，不用填 owner 或 tag。fork 到自己的账号，就改 compose 里那两行 `image:`。

**如果 `pull` 报 401 / denied**：GHCR 的包默认是 private。两种解法：

1. GitHub 仓库 → **Packages** → 找到 `sandbox-manager` → **Package settings** → **Change visibility** → **Public**（两个包都要改，`sandbox-runtime` 同理）
2. 或者在服务器上登录：`echo <你的token> | docker login ghcr.io -u <你的用户名> --password-stdin`（token 需要 `read:packages`）

### 方式 B：Dockge（网页里管这个 stack）

Dockge 是"网页版 compose 管理器"。**不要**让它 clone 源码或走 Dockerfile 构建，直接粘贴下面的 compose 拉 GHCR 镜像。

**第 1 步：Dockge 右上角 `Compose` → 新建 stack**，名字填 `sandbox-manager`。

**第 2 步：把下面整段原样粘贴进 compose 编辑器**（这就是仓库里 `compose.dockge.yaml` 的全部内容）：

```yaml
name: sandbox-manager

services:
  manager:
    # image published by the repo CI; this file is for Dockge (no build section)
    image: "ghcr.io/forallcodesouls/sandbox-manager:latest"
    # Opt-in non-root: needs the host docker gid, so it stays 0:0 by default.
    user: "${SANDBOX_MANAGER_UID:-0}:${SANDBOX_MANAGER_GID:-0}"
    container_name: sandbox-manager
    restart: unless-stopped
    environment:
      SANDBOX_API_KEY: "${SANDBOX_API_KEY:?please set SANDBOX_API_KEY in .env}"
      # GHCR image by default; set SANDBOX_IMAGE=sandbox-runtime:latest for a local build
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
      # self update: poll the registry for a newer build of this image and pull
      # (optionally restarting itself) without touching the host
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
      SANDBOX_TERMINAL_ENABLED: "${SANDBOX_TERMINAL_ENABLED:-true}"
      SANDBOX_SNAPSHOT_DIR: "${SANDBOX_SNAPSHOT_DIR:-/data/snapshots}"
      SANDBOX_SNAPSHOT_VOLUME: "${SANDBOX_SNAPSHOT_VOLUME:-sandbox-manager-snapshots}"
      SANDBOX_SNAPSHOT_MAX_BYTES: "${SANDBOX_SNAPSHOT_MAX_BYTES:-2147483648}"
      SANDBOX_S3_BUCKET: "${SANDBOX_S3_BUCKET:-}"
      SANDBOX_S3_PREFIX: "${SANDBOX_S3_PREFIX:-snapshots}"
      SANDBOX_S3_REGION: "${SANDBOX_S3_REGION:-us-east-1}"
      SANDBOX_S3_ENDPOINT: "${SANDBOX_S3_ENDPOINT:-}"
      SANDBOX_S3_ACCESS_KEY: "${SANDBOX_S3_ACCESS_KEY:-}"
      SANDBOX_S3_SECRET_KEY: "${SANDBOX_S3_SECRET_KEY:-}"
      SANDBOX_TLS: "${SANDBOX_TLS:-false}"
      SANDBOX_TLS_CERT: "${SANDBOX_TLS_CERT:-/data/tls/fullchain.pem}"
      SANDBOX_TLS_KEY: "${SANDBOX_TLS_KEY:-/data/tls/privkey.pem}"
      SANDBOX_TLS_HOSTS: "${SANDBOX_TLS_HOSTS:-}"
      SANDBOX_PLAIN_PORT: "${SANDBOX_PLAIN_PORT:-8001}"
      SANDBOX_METRICS_ENABLED: "${SANDBOX_METRICS_ENABLED:-true}"
      SANDBOX_AUDIT_ENABLED: "${SANDBOX_AUDIT_ENABLED:-true}"
      # per-key quotas and request rate limit (0 = no cap)
      SANDBOX_KEY_MAX_SANDBOXES: "${SANDBOX_KEY_MAX_SANDBOXES:-0}"
      SANDBOX_KEY_MAX_TTL: "${SANDBOX_KEY_MAX_TTL:-0}"
      SANDBOX_KEY_RPM: "${SANDBOX_KEY_RPM:-0}"
      # idle sandboxes are stopped in place and resumed on the next command
      SANDBOX_IDLE_STOP: "${SANDBOX_IDLE_STOP:-true}"
      SANDBOX_IDLE_SECONDS: "${SANDBOX_IDLE_SECONDS:-1800}"
      SANDBOX_IDLE_CHECK: "${SANDBOX_IDLE_CHECK:-60}"
      # maintenance / port proxy / snapshot policy
      SANDBOX_KEEP_IMAGES: "${SANDBOX_KEEP_IMAGES:-2}"
      SANDBOX_DISK_WARN_PERCENT: "${SANDBOX_DISK_WARN_PERCENT:-80}"
      SANDBOX_SNAPSHOT_TTL: "${SANDBOX_SNAPSHOT_TTL:-2592000}"
      SANDBOX_RECORD_TTL: "${SANDBOX_RECORD_TTL:-604800}"
      SANDBOX_RECORD_KEEP: "${SANDBOX_RECORD_KEEP:-200}"
      SANDBOX_BOOTSTRAP_RPM: "${SANDBOX_BOOTSTRAP_RPM:-600}"
      SANDBOX_IP_RPM: "${SANDBOX_IP_RPM:-1200}"
      SANDBOX_JOB_WORKERS: "${SANDBOX_JOB_WORKERS:-2}"
      SANDBOX_JOB_MAX_PENDING: "${SANDBOX_JOB_MAX_PENDING:-32}"
      SANDBOX_HISTORY_INTERVAL: "${SANDBOX_HISTORY_INTERVAL:-20}"
      SANDBOX_HISTORY_POINTS: "${SANDBOX_HISTORY_POINTS:-720}"
      SANDBOX_HEALTH_INTERVAL: "${SANDBOX_HEALTH_INTERVAL:-60}"
      SANDBOX_IMAGE_PULL_TTL: "${SANDBOX_IMAGE_PULL_TTL:-60}"
      SANDBOX_BACKUP_SHA256: "${SANDBOX_BACKUP_SHA256:-true}"
      SANDBOX_SECRET_KEY: "${SANDBOX_SECRET_KEY:-}"
      SANDBOX_SNAPSHOT_ON_DELETE: "${SANDBOX_SNAPSHOT_ON_DELETE:-false}"
      SANDBOX_PORT_PROXY: "${SANDBOX_PORT_PROXY:-true}"
      SANDBOX_NODE: "${SANDBOX_NODE:-local}"
      SANDBOX_COMPOSE_PATH: "${SANDBOX_COMPOSE_PATH:-/data/compose.rendered.yaml}"
      SANDBOX_SESSION_SECRET_PATH: "${SANDBOX_SESSION_SECRET_PATH:-/data/session.secret}"
      # side channels: audit jsonl/sink, alert webhook, terminal casts, backups
      SANDBOX_AUDIT_SINK: "${SANDBOX_AUDIT_SINK:-}"
      SANDBOX_ALERT_WEBHOOK: "${SANDBOX_ALERT_WEBHOOK:-}"
      SANDBOX_RECORD_TERMINAL: "${SANDBOX_RECORD_TERMINAL:-true}"
      SANDBOX_BACKUP_KEEP: "${SANDBOX_BACKUP_KEEP:-7}"
      SANDBOX_BACKUP_MAX_BYTES: "${SANDBOX_BACKUP_MAX_BYTES:-10737418240}"
      SANDBOX_BACKUP_INTERVAL: "${SANDBOX_BACKUP_INTERVAL:-86400}"
      SANDBOX_PORT_PROXY_WS: "${SANDBOX_PORT_PROXY_WS:-true}"
      SANDBOX_PORT_PROXY_RPM: "${SANDBOX_PORT_PROXY_RPM:-0}"
      SANDBOX_PORT_PROXY_MAX_BODY: "${SANDBOX_PORT_PROXY_MAX_BODY:-16777216}"
      # optional OIDC single sign-on; API keys keep working
      SANDBOX_OIDC_ENABLED: "${SANDBOX_OIDC_ENABLED:-false}"
      SANDBOX_OIDC_ISSUER: "${SANDBOX_OIDC_ISSUER:-}"
      SANDBOX_OIDC_CLIENT_ID: "${SANDBOX_OIDC_CLIENT_ID:-}"
      SANDBOX_OIDC_CLIENT_SECRET: "${SANDBOX_OIDC_CLIENT_SECRET:-}"
      SANDBOX_OIDC_REDIRECT_URI: "${SANDBOX_OIDC_REDIRECT_URI:-}"
      SANDBOX_OIDC_SCOPE: "${SANDBOX_OIDC_SCOPE:-openid email profile}"
      SANDBOX_OIDC_GRANT_SCOPE: "${SANDBOX_OIDC_GRANT_SCOPE:-write}"
      SANDBOX_OIDC_ALLOWED_DOMAINS: "${SANDBOX_OIDC_ALLOWED_DOMAINS:-}"
      # exec / transfer limits and timeouts
      SANDBOX_MAX_OUTPUT_BYTES: "${SANDBOX_MAX_OUTPUT_BYTES:-400000}"
      SANDBOX_MAX_TRANSFER_BYTES: "${SANDBOX_MAX_TRANSFER_BYTES:-33554432}"
      SANDBOX_EXEC_DEFAULT_TIMEOUT: "${SANDBOX_EXEC_DEFAULT_TIMEOUT:-120}"
      SANDBOX_EXEC_MAX_TIMEOUT: "${SANDBOX_EXEC_MAX_TIMEOUT:-1800}"
      SANDBOX_PORT_PROXY_TIMEOUT: "${SANDBOX_PORT_PROXY_TIMEOUT:-30}"
      SANDBOX_WEBHOOK_TIMEOUT: "${SANDBOX_WEBHOOK_TIMEOUT:-8}"
      # side channels: everything lives under the /data volume
      SANDBOX_AUDIT_JSONL: "${SANDBOX_AUDIT_JSONL:-/data/audit.jsonl}"
      SANDBOX_AUDIT_JSONL_MAX_BYTES: "${SANDBOX_AUDIT_JSONL_MAX_BYTES:-33554432}"
      SANDBOX_AUDIT_LIMIT: "${SANDBOX_AUDIT_LIMIT:-20000}"
      SANDBOX_AUDIT_ANCHOR: "${SANDBOX_AUDIT_ANCHOR:-}"
      SANDBOX_AUDIT_ANCHOR_SECONDS: "${SANDBOX_AUDIT_ANCHOR_SECONDS:-30}"
      SANDBOX_RECORD_DIR: "${SANDBOX_RECORD_DIR:-/data/recordings}"
      SANDBOX_RECORD_MAX_BYTES: "${SANDBOX_RECORD_MAX_BYTES:-16777216}"
      SANDBOX_BACKUP_DIR: "${SANDBOX_BACKUP_DIR:-/data/backups}"
      # naming and plumbing
      SANDBOX_NAME_PREFIX: "${SANDBOX_NAME_PREFIX:-sbx}"
      SANDBOX_TERMINAL_SHELL: "${SANDBOX_TERMINAL_SHELL:-/bin/bash}"
      SANDBOX_SSH_PORT: "${SANDBOX_SSH_PORT:-2222}"
      SANDBOX_TLS_SELF_SIGNED: "${SANDBOX_TLS_SELF_SIGNED:-true}"
      SANDBOX_SELF_CONTAINER: "${SANDBOX_SELF_CONTAINER:-}"
      # extra templates as JSON, e.g. {"go":{"image":"golang:1.23","description":"Go toolchain"}}
      SANDBOX_TEMPLATES: "${SANDBOX_TEMPLATES:-}"
    volumes:
      # the manager is the only component allowed to touch the docker engine
      - /var/run/docker.sock:/var/run/docker.sock:rw
      - manager-data:/data
      - sandbox-manager-snapshots:/data/snapshots
    ports:
      - "${SANDBOX_MANAGER_BIND:-0.0.0.0}:55221:8000"
      - "${SANDBOX_PLAIN_BIND:-0.0.0.0}:8001:8001"
    read_only: true
    # The docker socket is the only privileged interface this container needs.
    cap_drop:
      - ALL
    security_opt:
      - no-new-privileges:true
    # A runaway import or leak should kill this container, not the host.
    mem_limit: "${SANDBOX_MANAGER_MEMORY:-1g}"
    pids_limit: "${SANDBOX_MANAGER_PIDS:-512}"
    logging:
      driver: json-file
      options:
        max-size: "10m"
        max-file: "3"
    tmpfs:
      - /tmp:size=64m
    healthcheck:
      test: ["CMD-SHELL", "python -c \"import os,ssl,urllib.request as u;t=os.getenv('SANDBOX_TLS','').lower() in ('1','true','on','yes');p='https' if t else 'http';u.urlopen(p+'://127.0.0.1:8000/readyz',context=ssl._create_unverified_context() if t else None,timeout=5)\""]
      interval: 30s
      timeout: 5s
      retries: 3

volumes:
  manager-data:
  sandbox-manager-snapshots:
```

**第 3 步：切到同一个 stack 的 `.env` 标签**，只写这一行（key 换成你自己生成的 64 位十六进制，可用 `openssl rand -hex 32`）：

```ini
SANDBOX_API_KEY=<你生成的 64 位十六进制>
```

**第 4 步：点 `Deploy`**，它会先 pull `ghcr.io/forallcodesouls/sandbox-manager:latest` 再起容器。

**第 5 步：浏览器打开 `http://<服务器IP>:55221`**，把刚才的 key 粘进登录框。

注意事项：

- `.env` 必须写在 Dockge 的 env 区（或 `/opt/stacks/sandbox-manager/.env`），否则 `${SANDBOX_API_KEY:?...}` 会让部署直接报错——这是故意的，防止裸跑。
- 不要选 "Clone git repo" 或 "Dockerfile" 入口，本项目只发布 GHCR 镜像，本地构建见"方式 C"。
- Dockge 的 **Update** 只重建 manager 容器，沙箱不受影响（沙箱由 manager 通过 docker.sock 自己管理）。
- `down` 只停 manager；已有沙箱要在控制台里逐个销毁，或等 TTL 回收。
- 端口冲突就改端口映射那两行：`55221:8000`（控制台）、`8001:8001`（HTTP 明文备用端口）。

### 方式 C：本地构建（改代码时用）

```bash
echo 'SANDBOX_IMAGE=sandbox-runtime:latest' >> .env
make sandbox-image                 # 构建沙箱镜像
docker compose up -d --build       # 构建并启动 manager
```

### 方式 D：不用 compose（纯 docker 命令）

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

### 装完先验证

```bash
curl -s http://127.0.0.1:55221/healthz          # {"status":"ok"}
curl -s http://127.0.0.1:55221/readyz           # {"status":"ready",...}，依赖没就绪会 503
```

再跑一次真实冒烟（会建沙箱、跑命令、删掉）：

```bash
make smoke
```

看到 `id`、`/workspace` 列表、`python3 -V` 的输出，并且最后沙箱被删掉，就说明装好了。

---

## 4. 第一次使用：建一个沙箱

浏览器打开 `http://<服务器IP>:55221`。

1. **首次进来会问 API Key**：粘贴 `.env` 里的 `SANDBOX_API_KEY`。它存在浏览器 localStorage，并换成一枚 HttpOnly cookie，之后刷新不用再输。
2. 点右上角 **新建**：
   - 名称：随便写，比如 `demo`
   - 存活时间：默认 3600 秒（1 小时），0 = 永久
   - CPU / 内存 / 进程数：默认 1 核 / 1g / 256
   - 模板：`base` / `python` / `node`
   - SSH 开关、外网开关：默认都开
3. 点确定，几秒后卡片出现。**建完会自动下载 `<id>.key`（SSH 私钥），并打开浏览器终端。**
4. 在终端里敲：

```bash
uname -a
cd /workspace && pwd && ls -al
python3 -V
```

5. 想传文件？点卡片上的 **文件**，拖进去即可。弹窗下半是目录浏览器：面包屑点着跳、路径框回车直达、按名字过滤、按名称/大小/修改时间排序，行尾按钮直接下载 / 改名 / 删除；`↑` `↓` 选行，`Enter` 进目录或按路径下载，`Backspace` 回上一级。
6. 用完点 **销毁**，容器、两个卷、网络一起消失，SSH 立刻连不上。

**从命令行建同一个东西：**

```bash
export API=http://<服务器IP>:55221
export KEY=<你的 key>

curl -s -X POST $API/api/sandboxes \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"name":"demo","ttl_seconds":1800,"cpus":2,"memory":"2g"}' | jq .
```

返回里有 `id`、`ssh.port`、`ssh.private_key`（私钥只返回这一次，丢了就要轮换）。

---

## 5. 控制台每个按钮是干什么的

| 位置 | 按钮 | 作用 |
|---|---|---|
| 顶栏 | 新建 | 建沙箱（名称 / TTL / CPU / 内存 / 进程数 / 模板 / SSH / 外网） |
| 顶栏 | 监控 | 每 2 秒刷一次宿主机和每个沙箱的 CPU / 内存 |
| 顶栏 | 任务 | 后台任务队列：谁在排队、谁在跑、跑了多久；排队的可以撤回 |
| 顶栏 | 密钥 | 签发 / 吊销子 key，可选 `read` / `write` / `admin` |
| 顶栏 | 维护 | 磁盘水位、清理悬空镜像与过期快照、**快照保留计划**（每份的到期时间、已到期标红、只清到期、本地文件丢失时「拉回丢失副本」）、当前渲染出的 compose |
| 顶栏 | 更新 | 比对远端镜像 digest，有新版本才允许拉取并重启自身 |
| 顶栏 | 日志 | manager 自己的日志（排障用） |
| 顶栏 | 审计 | 每一次调用：actor / 路径 / 状态 / 耗时 / 请求号，可按状态和时间窗筛，可校验哈希链、导出 CSV |
| 顶栏 | ◐ | 主题：暗 / 亮 / 跟随系统，点一下转一档，选择记在浏览器里 |
| 卡片 | Web 终端 | 浏览器里直接开 PTY，不用本地私钥 |
| 卡片 | 文件 | 拖拽上传、按路径下载；目录浏览器带面包屑、过滤、排序、键盘导航、行内下载 / 改名 / 删除、新建文件夹（删根会被拒） |
| 卡片 | 快照 | 打快照、列快照、回滚（二次确认）、**克隆成新沙箱**、删除 |
| 卡片 | 分享 | 生成只读/可执行的分享链接 |
| 卡片 | 冻结 / 解冻 | `docker pause` / `unpause`，比停机恢复快 |
| 卡片 | 日志 | 这个沙箱容器最近 200 行 stdout/stderr |
| 卡片 | 续 1h | 延长存活时间 |
| 卡片 | 销毁 | 立刻删除容器 + 卷 + 网络 |

顶栏下面的三块「运行中 / 任务队列 / 数据盘」是最近 30 分钟左右的手绘曲线：manager 每 20 秒采一个便宜的点（沙箱数、任务数、自己进程的 RSS/CPU、数据盘占用），只存在内存里，重启就从空白重新画。它不叫 docker 逐容器取 stats，所以看曲线本身不会把机器压更忙。采样线程关掉（`SANDBOX_HISTORY_INTERVAL=0`）时这三块会整体消失，而不是画三条假的水平线。

沙箱多了以后，曲线下面有一条筛选框：输名称、id、备注或标签（`owner=客户A`）就只留匹配的卡片，右边显示「命中 / 总数」。按 `f` 直接跳进去，`Esc` 清空。筛选只影响显示，统计数字仍然是全部沙箱。

**给沙箱写点人话**：卡片的标题点一下就是改名（只改控制台显示，docker 容器名不动），资源条后面那串青色 `owner=客户A` 是你打的标签，点它就按这条标签筛选；`＋ 标签` 里按 `k=v, k2=v2` 写，留空即清空。标题下面那行是备注，点一下就能改。这些只存在 sqlite 里，不影响任何容器，所以随时改都安全——同一台机器开七八个沙箱时分不清谁是谁，就是靠它。

「任务」面板里：顶部一行是状态筛选（全部 / 排队 / 运行中 / 完成 / 失败 / 已撤回）和平均耗时，打开时每 5 秒自动刷新，关掉就停——不会在后台偷偷请求。只有「排队」的行有取消按钮，点一下就是从队列里撤回；失败或已撤回、且存过参数的行有一个「重试」，点一下用同样的参数重新排队。被重启接回来的行状态后面会多一个紫色「续跑」标。

「命令」小窗保留最近 100 条命令（存在浏览器里），`↑` `↓` 翻历史，`Ctrl`+`L` 只清屏、不动沙箱里的任何东西。不想按键也可以点输入框右边的「历史」：弹层按新旧列出最近 12 条，点一条只填进输入框不执行，底部还有「清空历史」。

页面切到后台（另一个标签、最小化）时，所有轮询都会停下来：列表、曲线、任务面板一个请求都不发。切回来立刻补一次刷新，倒计时也当场重算，所以不会有「回来看到的是几分钟前的数字」这种错觉。提示条（toast）把鼠标放上去就暂停消失，移开再重新计时，最长同屏 4 条。

列表刷新是**增量**的：服务端给 `/api/sandboxes` 和 `/api/jobs` 都带 `ETag`，内容没变就回 `304`（空响应体）；变了也只重建那一张卡片的 DOM，没变过的卡片连节点都不换。所以轮询不会再把你正在点的按钮、滚动位置和键盘焦点弄丢，也不会把整页闪一下。

分享链接长这样：`http://<host>:55221/s/<token>`。对方打开是**分享模式**：只能执行命令和读写文件，看不到私钥、不能删、不能续期、不能新建。「分享」弹窗里是一张表：已发出的每条链接的备注、范围、创建/到期时间、状态，可以在选范围（read/exec）、有效期（1 小时 / 1 天 / 7 天 / 不过期）和备注之后「生成链接」，也可以对某一行点「撤销」——只废那一条，别人的不受影响。链接只存哈希，所以完整地址只在你点「生成链接」的那一刻出现在输入框里。

### 5.1 键盘与命令面板

不想摸鼠标时：

| 键 | 作用 |
|---|---|
| `n` | 新建沙箱 |
| `r` | 刷新列表 |
| `/` 或 `Ctrl`+`K`（mac 上 `⌘`+`K`） | 命令面板 |
| `j` | 后台任务面板 |
| `u` | 审计面板 |
| `y` | 用量：直接跳到「按 key 汇总」 |
| `f` | 聚焦筛选框（`Esc` 清空并退出） |
| `t` | 切换主题 |
| `?` | 快捷键帮助 |
| `Esc` | 关掉当前弹窗 |

命令面板里 `↑` `↓` 选、`Enter` 执行；输入会按子序列匹配，`sbxsnap` 也能找到「快照 · sbx-…」。在输入框里打字时这些单键快捷键不生效，不会干扰你写命令。

---

## 6. 概念速查表

| 概念 | 一句话解释 |
|---|---|
| **沙箱** | 一台一次性 Linux 容器，有独立卷和独立 SSH 端口 |
| **TTL** | 存活秒数。到点 GC 自动删；暂停/冻结的时间不算，会补回来 |
| **模板** | 预装栈的镜像名：`base` / `python`（numpy/pandas/jupyterlab）/ `node`（ts/pnpm/yarn） |
| **scope** | 权限等级：`read` 只看、`write` 能建能跑、`admin` 还能签 key 看审计 |
| **share token** | 分享链接凭证，等价于这个沙箱的 shell 权限，用完就撤 |
| **快照** | 把 `/workspace` + `/home/sandbox` 打成 tar.gz，可回滚 |
| **克隆** | 拿一个快照派生**新**沙箱：新 id、新卷、新私钥，源沙箱不动 |
| **任务** | 快照 / 恢复这类慢活儿在线程池里跑，有 queued / running / done / failed / cancelled 五个状态 |
| **冻结** | `docker pause`：CPU 停、内存留着、TTL 冻结；解冻后接着用 |
| **空闲停机** | 30 分钟没动作就 `stop`，下次操作自动 `start`，不吃 TTL |
| **配额** | 按 key 限沙箱个数 / TTL 上限 / 每分钟请求 |
| **审计** | 每次 `/api/*` 调用都记 actor、路径、状态、耗时、request id；行与行之间是哈希链 |
| **备份** | SQLite 的 `VACUUM INTO` 副本；`?full=true` 还会打整包 tar |

---

## 7. 环境变量完整说明

> 绝大多数人只改 `SANDBOX_API_KEY`。其余按需。

### 7.1 必填与基础

| 变量 | 默认 | 说明 |
|---|---|---|
| `SANDBOX_API_KEY` | 空（必填） | 管理接口的密钥，空值拒绝启动 |
| `SANDBOX_MANAGER_BIND` | `0.0.0.0` | 控制台监听地址，只想本机访问改 `127.0.0.1` |
| `SANDBOX_IMAGE` | `ghcr.io/forallcodesouls/sandbox-runtime:latest` | 沙箱镜像，本地构建时写 `sandbox-runtime:latest` |
| `SANDBOX_DB_PATH` | `/data/sandbox.db` | SQLite 位置 |
| `SANDBOX_LOG_LEVEL` | `INFO` | 日志级别 |
| `SANDBOX_NODE` | `local` | 节点名，出现在 `/api/info` 和报表里 |

### 7.2 沙箱默认值与上限

| 变量 | 默认 | 说明 |
|---|---|---|
| `SANDBOX_DEFAULT_TTL` | `3600` | 默认存活秒数 |
| `SANDBOX_MAX_TTL` | `86400` | 单次上限 |
| `SANDBOX_MAX_TOTAL` | `20` | 同时存在沙箱数，超了 409 |
| `SANDBOX_GC_INTERVAL` | `30` | 过期扫描间隔（秒） |
| `SANDBOX_DEFAULT_CPUS` | `1.0` | 默认 CPU 配额 |
| `SANDBOX_DEFAULT_MEMORY` | `1g` | 默认内存上限（含 swap） |
| `SANDBOX_DEFAULT_PIDS` | `256` | 默认进程数上限 |
| `SANDBOX_MAX_OUTPUT_BYTES` | `400000` | exec 输出截断阈值 |
| `SANDBOX_EXEC_DEFAULT_TIMEOUT` / `SANDBOX_EXEC_MAX_TIMEOUT` | `120` / `1800` | exec 默认与最长超时 |
| `SANDBOX_MAX_TRANSFER_BYTES` | `33554432`（32 MB） | 单次上传上限，超了 413 |
| `SANDBOX_NAME_PREFIX` | `sbx` | 容器/卷名前缀 |

### 7.3 隔离与网络

| 变量 | 默认 | 说明 |
|---|---|---|
| `SANDBOX_READ_ONLY` | `true` | 只读根文件系统（`/tmp` `/run` `/var/log` 用 tmpfs） |
| `SANDBOX_HARDEN_EGRESS` | compose 里 `true` | 建沙箱前插 DROP 规则，挡住"沙箱 → 宿主 / 内网 / 云元数据" |
| `SANDBOX_NETWORK` | `sandbox-net` | 沙箱所在 docker 网络 |
| `SANDBOX_NETWORK_EXTERNAL` | `true` | `false` = 断外网（装不了包） |
| `SANDBOX_ISOLATED_NETWORK` | `false` | `true` = 每个沙箱独立 network |
| `SANDBOX_SSH_ENABLED` | `true` | 是否给 SSH 入口 |
| `SANDBOX_SSH_BIND` | `0.0.0.0` | SSH 端口绑在哪，只想本机用改 `127.0.0.1` |
| `SANDBOX_SSH_HOST` | 空 | 返回给调用方的 host，留空按请求 Host 推导 |

### 7.4 安全与密钥

| 变量 | 默认 | 说明 |
|---|---|---|
| `SANDBOX_SECRET_KEY` | 空 | 设置后 SSH 私钥在库里以 `enc:v1:`（AES-GCM）存放；空 = 明文（兼容旧库） |
| `SANDBOX_BOOTSTRAP_RPM` / `SANDBOX_IP_RPM` | `600` / `1200` | 每 key / 每来源 IP 每分钟请求上限（429 + `Retry-After`） |
| `SANDBOX_JOB_WORKERS` | `2` | 后台任务（快照 / 回滚）的线程数；单机 2 足够，调大只会抢 CPU |
| `SANDBOX_JOB_MAX_PENDING` | `32` | 排队上限，超过后 `?async=true` 直接 429 + `Retry-After: 60`，避免队列无限涨 |
| `SANDBOX_IMAGE_PULL_TTL` | `60` | 同一个可变 tag 在这段时间内不重复 pull（digest 固定的镜像从不 pull），`0` 关闭缓存 |
| `SANDBOX_KEY_MAX_SANDBOXES` / `SANDBOX_KEY_MAX_TTL` / `SANDBOX_KEY_RPM` | `0` | 新签 key 的默认配额，0 = 不限 |
| `SANDBOX_SESSION_SECRET_PATH` | `/data/session.secret` | 会话 cookie 签名密钥，缺失自动生成（0600） |
| `SANDBOX_TRUSTED_PROXIES` | 空 | 只有这些代理可以设置 `X-Forwarded-For` |
| `SANDBOX_TLS` | `false` | `true` = 自带 HTTPS（自签或挂载证书） |
| `SANDBOX_TLS_CERT` / `SANDBOX_TLS_KEY` | `/data/tls/...` | 证书路径，缺失时首启自动生成自签（RSA-2048，10 年） |
| `SANDBOX_TLS_HOSTS` | 空 | 额外 SAN（逗号分隔） |

### 7.5 可观测与审计

顶栏「审计」按钮（快捷键 `u`）就是这张表的窗口：按 actor、状态（`2xx` / `4xx` / `5xx` 或不填）、时间窗（15 分钟 / 1 小时 / 24 小时）、请求号筛，全部在服务端筛完再返回，页面上永远不会下载 500 行只为丢掉 480 行。面板里还能一键「校验哈希链」（断了会红着告诉你是第几行）和「导出 CSV」——导出走 `fetch` + blob，密钥不会被拼进 URL 留在历史记录里。点任意一行的时间就是复制它的 request_id，贴进日志弹窗的 grep 框里就能捞出那次调用的 traceback。 面板顶上的「按 key 汇总」页签（快捷键 `y`）换一个问法：同一段时间里每把 key 调了多少次、失败几次、平均与最慢多久、最后一次是什么时候，上面还有一条按天的调用柱状图（失败叠加成红顶）。没有密钥的调用（bootstrap、OIDC 登录、60 秒终端票据）单独按 actor 列出来——「没带 key 却一直在调」本身就是要看见的异常。

**哈希链的盲点与本机锚点（1.9.11）**：`prev` / `hash` 只是表里的两列，能改库的人也能把整条链重算一遍，这时「校验哈希链」照样说 ok。所以管理器把最新的 `(id, hash)` 每 30 秒写进 `audit.anchor`（数据库旁边，一行 JSON，tmp+rename 原子替换，权限 0600）：`GET /api/audit/verify` 多返回一个 `anchor`（`match` / `mismatch` / `behind` / `trimmed` / `missing` / `disabled`），`sandboxctl.py audit` 把两个结论并排打出来，链断了或头被重算过就退出码 1，可以直接进 cron 或告警脚本。说清它管什么：锚点只证明「这个头当时真的存在过」，字段级改动仍然是链的活；反过来链被整体重算、而锚点没被一起改（它不在库里），锚点就会指着一个已经不存在的哈希。

| 变量 | 默认 | 说明 |
|---|---|---|
| `SANDBOX_METRICS_ENABLED` | `true` | `GET /metrics`（Prometheus 文本，需要 key 或会话 cookie） |
| `SANDBOX_AUDIT_ENABLED` | `true` | 每个 `/api/*` 调用的审计行 |
| `SANDBOX_AUDIT_JSONL` | `/data/audit.jsonl` | 审计 JSONL 落盘，32 MiB 滚动 |
| `SANDBOX_AUDIT_SINK` | 空 | 审计批量外发（POST `{"items":[...]}`） |
| `SANDBOX_AUDIT_ANCHOR` | 空（= 数据库旁的 `audit.anchor`） | 审计链的**本机锚点**：把最新 `(id, hash)` 写成一行 JSON，`off` 关闭、也可给绝对路径。文件必须和数据库分开备份才有意义 |
| `SANDBOX_AUDIT_ANCHOR_SECONDS` | `30` | 锚点最短重写间隔（秒），下限 5 |
| `SANDBOX_ALERT_WEBHOOK` | 空 | 告警推送（磁盘、停机、过期、冻结、漂移），同类事件 30 分钟一次；漂移按「这一批受害者」去重，并带上沙箱 id/名称样本 |
| — | — | **1.9.2**：建议弹窗多三行**差值**（CPU / 内存 / 存活：省 X / 多 X / 持平，省的是绿、多的是琥珀色，从不标红——多出来是「要不要查一下」而不是错误），以及样本不够时直说「还差 N 次采样（现在 1/3）」；`min_samples` 由接口给出，前端不写死门槛 |
| — | — | **1.9.3**：`sandboxctl.py profile` 也给出「现在 vs 建议」的差值行（`now` / `suggested` / `delta`，CPU、内存、剩余存活各一格），`--json` 仍是纯 JSON 供脚本吃；控制台「存活」那一行原先读的是接口里根本不存在的 `item.ttl`——NaN 让差值判定误判成「持平」，现在改读 `ttl_remaining`（永久沙箱直接不显示这行），`fmtDelta` 也拒绝非有限值，不再把「没数据」说成「持平」 |
| — | — | **1.9.4**（只动测试与 CI，运行时代码与版本号不变）：新增 `tests/test_console_contract.py`——真建一台沙箱、读 `/api/sandboxes` 的真实 payload，把 `app.js` 里每个 `item.<field>` 逐一对一遍，接进 `test` job。1.9.3 之前的控制台测试只断言源码字符串，所以「读一个接口从不发的字段」能一路全绿 |
| — | — | **1.9.11**：给审计链加**本机锚点**——`prev`/`hash` 是表里的列，能改库的人可以把整条链重算一遍而「校验哈希链」仍然报 ok；现在每 30 秒把最新 `(id, hash)` 落到数据库旁的 `audit.anchor`（一行 JSON、原子替换、0600），`/api/audit/verify` 多一个 `anchor` 结论，新命令 `sandboxctl.py audit [--limit N] [--strict] [--json]` 把链与锚点并排打印、被重算过就退出码 1。附带把 `tests/test_console_profile.py` 的版本锚点跟到 1.9.11；新增 `tests/test_audit_anchor.py` 27 条 + CLI 契约 9 条进 CI。不做外部依赖（不要求 S3/ETCD），离线单机也有第二条证据 |
| — | — | **1.9.12**：把**按沙箱记的内存表**接上回收——`exec` 里 `cd` 之后记的 `_cwd`（每台一条，值最多 4 KB）、健康缓存里那条结论、快照锁、画像峰值，`_teardown` 原来只清了其中两样，删过的沙箱永远留在内存里；镜像拉取节流表 `_pull_at`/`_pull_locks` 按镜像 ref 键，每发一版就多一条，长跑机器只增不减。现在删除是唯一的确定性回收点（新增 `_forget_sandbox()`，`_teardown` 顶部只剩状态失效 + 它；`_terminals` 故意不动，终端的计数由自己的 socket 关闭时 pop），拉取表加 64 条上限、被持有的锁保留。新增 `tests/test_forget.py` 21 条进 CI（旧代码在「删完 `_cwd` 应为空」处直接 FAIL） |
| — | — | **1.9.13**：把**端口代理的限流表**接上上限——`_PROXY_HITS` 按 `<沙箱 id>:<端口>` 键，同样是只增不减（删沙箱这个模块根本不知道），于是代理过的每一对都留一份「上一分钟的请求时间戳」。现在超过 `_PROXY_HITS_MAX = 1024` 就扫一次：先把最新一次命中已滑出一分钟窗口的键扔掉（正常增长就是这一种），真被洪水打满才按最久未用淘汰，被忘掉的键只意味着那一对重新拿到一整份额度。新增 `tests/test_proxy_budget.py` 17 条进 CI（跑的是 `_proxy_budget()` 本身，不需要 docker） |
| — | — | **1.9.14**：把**审计锚点搬到控制台上**——1.9.11 做到了 API / CLI / 文档，界面上却看不见「链被整体重算过」这件事。审计面板的「校验哈希链」下面多一行：`锚点一致 #1234 · 12 秒前`，`不一致` 红、`比库新`（恢复了旧备份）琥珀、`已归档`（保留策略删了那行，正常）灰，鼠标停留显示文件路径与写入间隔。新增 `GET /api/audit/anchor`（一次小文件读 + 两次索引查询，**不重算链**），面板一打开就拉，手动校验后刷新；只读密钥看不到时明说「需要管理员权限」而不是画一个绿点 |
| — | — | **1.9.15**：修掉锚点的**一个假绿**——`state=match` 只说明「头还在」，不说明「我们还在往下写」：一台锚点三天没更新过的机器，界面上照样是绿色的「锚点一致」。`GET /api/audit/anchor` 现在多返回 `age` / `stale`（超过 2×写入间隔且至少 60 秒才算滞后），控制台改成琥珀 `锚点滞后` + 「锚点有 3 分钟没更新过（每 30 秒写一次），写盘可能一直在失败，或进程被冻住了」。顺带把 `锚点不一致` 那句的双破折号改断句 |
| — | — | **1.9.16**：把**空闲巡检的手**从正在干活的容器上拿开——`exec_command` 只在命令**开始前**写一次 `last_activity`，快照拷贝干脆一次都不写，于是任何跑得比 `SANDBOX_IDLE_SECONDS` 长的事情（一个 40 分钟的构建、一次几 GB 的卷拷贝）在巡检眼里都「没人碰」：容器被 `stop()` 掉，调用方拿到 137 却不知道是谁干的。现在 `exec` 一进入就给自己盖一个**到期时间**（`timeout + 15` 秒，异常路径靠到期自愈，不会把沙箱永久钉醒），快照/恢复在 `finally` 里放行，`_idle_sweep` 见到「正在忙」就跳过这台；表按沙箱记，删沙箱即清。`tests/test_idle_busy.py`（28 条）用一条**被门闩卡住的 exec 流**复现：巡检跑一遍，容器还在 running、exec 回来 exit_code=0 |
| — | — | **1.9.17**：把 1.9.16 的「忙」**搬到界面上**——上一版让巡检别去停正在干活的容器，可从外面看唯一的变化是「这台死活不被回收」，像 bug。现在 `GET /api/sandboxes` 每行多一个 `busy`（`exec` 或快照/还原拷贝在跑），卡片头部一枚灰色「执行中」芯片 + tooltip 说明巡检为什么绕开它；灰色不是琥珀，因为它不是故障，任务结束自己消失。代价是一次带锁的 dict 查询，不 inspect 容器、不新增轮询、不落库（重启后一律 false）。`?v=202` |
| — | — | **1.9.18**：TTL 回收也要看「忙」——`collect_garbage` 逐行删过期沙箱，可它不知道这一刻进程可能正把一个快照从卷里拷出来：`volume rm` 回 409（helper 还挂着）、卷留下、行照删，`drift` 从此每次扫描都报这个孤儿；和 C-05 是同一副牙。现在过期的沙箱若正在忙，只**推迟一个 GC 周期**（不是延长寿命，到期始终会删），并记一行 `deferring expiry of <id>: a call is still running on it (Ns left)`；`_prune_snapshots` 同样跳过正在忙的沙箱的归档（还原正在读它）。`tests/test_gc_busy.py` 19 条：基线照删、忙的留下（行 + 容器 + 无孤儿）、放行后下一轮删掉、一台忙一台闲只删闲的、标记已过期不再保护「任何东西」、永久沙箱忙不忙都不回收 |
| — | — | **1.9.19**：把「忙」说清楚——卡片原来只有一枚灰「执行中」，八秒和四十分钟长得一样，而这两件事对操作员的含义完全不同（等一会儿 / 去看看）。API 在同一行上多给 `busy_kind`（exec / snapshot / restore）和 `busy_since`（这次忙从哪一刻起），芯片满 30 秒后补上时长、悬停说明是哪一类任务；30 秒以下不写，免得每条小命令都闪一下。两个字段只给界面用，`busy` 仍是唯一判断依据，闲置一律 `null` 而不是缺键（缺键会让前端打印「执行中 NaN」）。`tests/test_idle_busy.py` 19 条逻辑 + 引擎两半、`test_console_contract.py` 20 条、`test_console_profile.py` 83 条 |
| — | — | **1.9.20**：巡检自己成了负载——`_idle_sweep` 对每台带 SSH 端口的沙箱都要 `exec_run` 一次去读 `/proc/net/tcp`，而这一步排在**免费的空闲时长判断之前**：五十台正在被用的沙箱，每一轮巡检都要 fork 五十个 shell，只为得出「它们都还太新、不该停」。把时钟判断提到前面，只有已经越过 `IDLE_SECONDS` 的沙箱才值得付一次探测的代价；语义不变（挂着 SSH 会话照样不停机）。`tests/test_idle_busy.py` 45 → 48 条，新增「巡检不会探测它不打算停的沙箱」「该探的那台确实探了」 |
| — | — | **1.9.21**：建沙箱中途被自动修复当成垃圾删掉——`create` 的顺序是「建卷 → 建容器 → `start()` → 写行」，只有最后一步才让沙箱在库里存在；这中间的一两秒里，容器和两个卷都带着 `sbx.managed=true` + `sbx.sandbox=<新 id>` 标签、而库里没有任何行认领它们——那正是两个孤儿清扫函数对「垃圾」的定义。自动修复是按定时器跑的，于是慢一点的创建可能被自己人的巡检删掉：调用方拿到 500，或者拿到 201 却是一张一 exec 就 404 的卡。新增 `_creating` 认领集（`claim` → `try` → `finally` 释放），两个清扫只看「有行 **或** 正在建」的 id；`tests/test_create_race.py` 把创建卡在「容器已起、行未写」那一刻，跑完两条清扫后要求容器、两个卷、认领都还在，并反向确认真孤儿照样被删（否则守卫等于把修复废了） |
| — | — | **1.9.22**：修复不再只说「修了」——`drift(repair=True)` 原来只回 `repaired: true`，三步破坏性动作（删缺容器的行 / 删无主容器 / 删无主卷）删了什么，只有日志知道；03:00 想知道「刚才删了哪台」得翻日志。现在三步共用**一份**存活快照（行 ∪ 正在创建），各自把删掉的东西回上来，报告里多一个 `repair_detail`（`rows` / `containers` / `volumes` 逐个列名）；`repaired` 仍是布尔，脚本不用改。`tests/test_drift_detail.py` 18 条：造出「行在容器没 / 无主容器 / 无主卷」三种垃圾，要求报告点名，并要求健康沙箱不受影响 |
| — | — | **1.12.0**：把「东西已经在库里、只是取不出来」这三件事补上。①快照能写一句备注：行上的 `备注` / `改备注` 打开输入框，空着提交就是擦掉，`PATCH /api/snapshots/{id}` 只动 `label` / `note` 两列，大小、摘要、路径一律碰不到；备注在标签后面以一个小胶囊显示、超长截断悬停看全文，320 上也不会把行撑成两行。老库升级时 `snapshots` 自动补 `note` 列，不需要手动迁移。②`POST /api/maintenance/backup/daily` 一天只写一份库拷贝：当天已经有就回 `skipped: true` 指向那份，点两次不会多一个文件、也不会报错（toast 走黄不走绿，因为它没干活）；`GET /api/maintenance/backups/latest` 直接给最近一份，不用先去列表里认文件名——这条必须声明在 `/backups/{name}` 前面，否则 `latest` 会被当成文件。③`GET /api/maintenance/export/{table}`：单表 CSV 旁路导出，为了导一张审计表不用下整个整包。表名走白名单（`sandboxes` / `snapshots` / `trash` / `jobs` / `api_keys` / `shares` / `audit`），白名单外的名字连 SQL 都到不了；列名里带 `hash` / `secret` / `token` 的一律不出去——一份会被转发来转发去的 CSV 里，哈希过的 key 照样有人能用。`?limit=` 1–200000，默认 20000，`X-Rows` 告诉你截没截。测试 517 → 534（`test_export.py` 15 条新用例：备注写入/清除/不存在返 False、只动两列、白名单拒绝 `sqlite_master`、密钥列被裁，外加一条结构性守卫——`sandbox.py` 里每个 `self.store.x()` 都必须在 `store.py` 里有定义（这一版插新方法时把 `drop_snapshot` 整段吞掉过一次，删快照直接 500，CI 的 e2e 抓到、本地单测照不到）），`?v=278`。50 条候选中第 5 条（快照标签+备注）、第 7 条（备份按日轮动+下载最近一份）落地；第 8 条「一键重建同名沙箱」判定已被 1.11.0 的 `恢复`（默认沿用原名）覆盖，不重复造。 |
| — | — | **1.11.0**：回收站。删掉的沙箱不再等于「没了」：`delete` 顺手把整行记录（模板 / 资源 / 标签 / 私钥指纹）存进新的 `trash` 表，配 `SANDBOX_SNAPSHOT_ON_DELETE` 打开时用删除前的那份快照兜住文件；面板里 `回收站`（维护面板入口）一行一台，写清「4 分钟前删除 · base」，能还原的给活的 `恢复`，还原不是原地复活而是**建一台新沙箱装旧文件**（新 id、新私钥，旧的一律作废），还原完新私钥自动进剪贴板并说明旧私钥不能再用；没快照或快照过期的按钮直接灰掉，悬停写明是哪一种原因，不让点完才报错。`彻底删除` 走一次点名确认，顺手删掉那份快照，toast 会说「连同 1 份快照」。容量 `SANDBOX_TRASH_MAX=50`（设 0 关掉回收站），超出按时间丢最老的，恢复过的行留一条回执不再占名额。`SNAPSHOT_ON_DELETE` 默认是关的，所以默认状态下多数条目不可还原——界面主动用黄字说这件事，而不是骗人点一下。顺手修掉一个会写出「20812 天前删除」的坑：`deleted_at` 不合法时写「删除时间未知」。 |
| — | — | **1.10.0**：外观和自检。①三个强调色（青 / 蓝 / 紫，顶栏 `◈` 循环）：只换 `--cyan` 和渐变的终点 `--violet`，绿 / 琥珀 / 红这些语义色一根都不动——换色不能让人把「正常」读成「警告」；`data-accent` 由 head 里的内联脚本在首帧前写好，刷新不闪一下青色。②列表密度（`▤`）：紧凑档只收 `gap` 和卡片内距，字号一律不动，字小了那叫难读，不叫紧凑。③`GET /api/selfcheck`：数据库 `PRAGMA quick_check`、数据盘占用（过 `DISK_WARN_PERCENT` 就算不正常）、`docker probe`、快照校验和覆盖率，四项一次跑完、各自计时，任何一项炸了只标记不抛异常；维护面板底部多一行「自检」，失败项标红并写人话（`磁盘 68.2 GB 可用，已用 91%（超过 80% 警戒线）`）。④销毁要输名字：原来一次点击就没了，现在弹框让你把沙箱名打一遍，打错只给一条黄 toast、什么都不删。⑤代价：顶栏多了两个图标按钮，1440 下整组又掉到第二行——把 721px 以上的按钮内距收到 9px、间距收到 8px、图标去掉 38px 的下限（那是给手指的，桌面没有手指），回到单行 77px。 |
| — | — | **1.9.94**：快到期一多，抽屉就成了点一次问一次的排队。底部现在有 `全部续 1h（N）`，只在有多台快到期时出现：点它只确认一次（写明 `给 box-01、box-02 各续 1 小时？`，超过三台就写台数；按钮走新加的 `askDo()`——续期不拿走任何东西，用高危红是喊狼来了，删除和清空仍旧走 `askConfirm()`），确认后逐台串行 `POST /api/sandboxes/<id>/renew {ttl_seconds: 3600}`，每成功一台就往提醒里记一条 `renewed` 事实（`recordNotice(kind, name, seen)`，`seen=true` 因为是你自己按的，不涨未读角标），行上的胶囊因此从琥珀 `快到期` 变绿 `已续 1h`，`续 1h` 和批量按钮同时消失——「要不要续一台刚续过的机器」这个问题不再被问第二遍；等它再次临近到期，新的 `快到期` 事件自然会带回按钮（`renewTarget()` 只认这台最新那条事件是不是 `soon`，不再额外记时间戳）。全部失败或部分失败只汇总一条黄 toast（`续了 1 台，1 台没成：box-02`），不留半截报表。320 上批量按钮独占第一行（`.modal-foot .bulk-renew { flex: 1 1 100% }`，写在样式表末尾以免被 720px 规则压住），`清空记录 / 知道了` 平分第二行。测试 484 → 492，`probe1994.py` 14/14（批量按钮只在两台以上出现且带台数、确认框是普通主色且点名、两笔请求按顺序各要 3600 秒、汇总 toast、两行胶囊转绿、按钮消失、单台不给批量、320 三个按钮都点得到）。`?v=275`。 |
| — | — | **1.9.93**：`×2` 原来只说「几次」，不说「什么时候」。现在它是开关：点一下在这行下面展开那台的每一次提醒（`.nhist` 左侧细竖线，每条 `快到期 / 到期` + 相对时间），再点收起。展开的历史跟着当前筛选走——在 `到期` 里展开就只列到期那几次，不会把 `快到期` 混进来。开关是行的兄弟节点（同 `续 1h` 的理由），`aria-expanded` 跟着变；因为它自己会被 `paint()` 重建，展开后用 `pendingFocus` 把焦点放回开关上，键盘用户不会掉回页面。清空记录时连展开状态一起清。测试 479 → 484，`probe1993.py` 13/13（只有重复行带开关、收起时无历史、点开两条且最新在上、其余行不动、焦点留在开关、切筛选后按筛选给历史、来回切仍保持展开、再点收起、320 不出横滚且名字不被省略号吃掉）。`?v=273 → 274`。 |
| — | — | **1.9.92**：快到期那行自己就能续。以前看到「box-01 快到期」得点行跳回卡片、再找「续 1h」，两步路；现在行尾多一个 `续 1h`（`.nrenew`，青色描边胶囊），点完反转成灰色的 `已续 1h` 并禁用，不会让人以为没点上。**按钮是行的兄弟节点，不是行的子节点**——`<button>` 里套 `<button>` 浏览器留不住（`.nrow` 才是那层 flex），点击带 `stopPropagation`，所以续期不会顺带把面板关掉。只给 `快到期` 行、且那台还在列表里时才出现：`到期` 行是已经没了的记录，给个按钮只会点出 404。测试 475 → 479，`probe1992.py` 12/12（只有快到期行带按钮、按钮归属对、一次点击只发一次 renew 且 `ttl_seconds=3600`、`已延长 1 小时` toast、面板不关、按钮变 `已续 1h` 并禁用、不在列表的快到期不给按钮、点行仍然跳转并关闭、320 不出横滚且按钮不出屏）。`?v=272 → 273`。 |
| — | — | **1.9.91**：Tab 不再从弹窗里溜到背后的页面。这段代码原来只抄在 `dialog()` 里一份，`askRead()`（全文）和 1.9.90 之后能用键盘走的提醒面板都没有——面板一开，Tab 就把焦点送到被遮住的卡片上，接着一个回车就是对着看不见的东西下手。抽成 `trapTab(box)`，三处共用：首尾各绕一端、跳过 `disabled` 和 `offsetParent === null` 的控件。测试 472 → 475，`probe1991.py` 7/7（提醒面板连按 12 次 Tab 一次都没出去、`Shift+Tab` 从 × 绕到「知道了」、确认框连按 10 次仍在框内且两端都绕、确认框确实叠在面板之上、320 同样困住且不出横滚）。`?v=271 → 272`。 |
| — | — | **1.9.90**：提醒面板能用键盘了。面板开着时 `1 / 2 / 3` 直接换 `全部 / 到期 / 快到期`（换完焦点落在新选中的那颗胶囊上，键盘用户不会一下子掉回背后的页面），`↑ / ↓` 在行之间走、走到头绕回另一端、`Enter` 就是浏览器自己的 click；面板关着时按 `m` 直接开提醒（帮助页 `?` 里也列着这条，分享只读链接里不给）。提示文字 `1 2 3 换筛选 · ↑↓ 选一行` 就挂在胶囊那一行的 flex 里（桌面不出新行，只有 320 上胶囊已经换行时它才跟着换行）。测试 467 → 472，`probe1990.py` 14/14（m 开面板、提示在胶囊行、每颗胶囊带「按 N 也行」、2/3/1 切换与焦点落点、↑↓ 走行与首尾绕回、帮助页列出 m、320 不出横滚）。`?v=270 → 271`。 |
| — | — | **1.9.89**：提醒列表一长就得筛。面板顶部三个胶囊 `全部 / 到期 / 快到期`（`.notefilter .nchip`，选中是青底墨字，hover/`:focus-visible` 都有过渡）。关键是**筛选筛的是事件、不是分组**：`noticeGroups(kind)` 先按 `n.k` 过滤再合并——否则「到期」里会出现一台最近一次是「快到期」的机器，等于答非所问。顶部那行跟着换口径：`到期 3 条 · 3 台，点一行跳到那台`；筛出来是空的时候给 `这里没有快到期` + `换一个筛选，或点「全部」`，而不是一片空白。选择按标签页记在 `sessionStorage` 的 `sbx_notice_filter`（和审计、任务筛选同一规矩：这是你看的一个视图，不是你存的一个偏好），`全部` 时清掉键。测试 462 → 467，`probe1989.py` 13/13（三个胶囊、`到期` 把 `box-01` 的两条拆出到期那条、headers 换口径、`快到期` 只剩一条、刷新保住选择、空筛选给空态、320 三个胶囊不出屏）。`?v=269 → 270`。 |
| — | — | **1.9.88**：1.9.87 的列表按「事件」记，一台反复到期、续期、再到期，就是同一条名字刷四行 ——一条提醒的价值取决于**同一台被念了几次**，不是它被念过。这版只改展示，不改数据：`noticeGroups()` 按名字合并（保持最新的在前），行上多一个 `×N` 计数（`.nx`，淡色 `tabular-nums`），胶囊永远描述**最近一次**事件（`到期` 之后又来一条 `快到期`＝你续过、又要到期了），组里只要还有未读就整组算未读；顶部一行说明 `共 4 条，合并成 3 台；点一行跳到那台`，没合并时只写 `共 N 条`。点一行仍然跳到那台（`revealCard`）。存储、上限 30、未读口径、清空确认都没动。测试 458 → 462，`probe1988.py` 12/12（预置 3 条历史 → 2 行、`×2`、胶囊取最新、已读那行不算未读、真到期后变 `共 4 条 / 3 台`、点 `box-09` 那行真的滚下去、320 不出屏）。`?v=268 → 269`。 |
| — | — | **1.9.87**：1.9.84/85/86 把话说清楚了，但话说五秒就没了 ——「刚才那台到期的是哪个来着」没人答得上。这版加了一条**提醒**：顶栏多一个按钮，到期与快到期各留一行（最近 30 条，`sbx_notices` 存 localStorage，刷新不丢），未读时按钮变青并带数字（`提醒 2`，超过 9 记 `9+`）。点开是统一的弹窗：每行 `快到期`/`到期` 胶囊 + 名字 + 多久以前，整行都是点击目标，点了直接关窗并跳到那张卡（走 `revealCard`，筛选挡着就先清筛选）；**读一眼就清数字**（关闭时 `markRead()`，Esc、点背景、点知道了都算读过）；`清空记录`要二次确认且只清记录、不动沙箱；空列表给「还没有提醒」而不是空白。另修一处被它顶出来的真 BUG：第 14 个按钮让工具栏超出 1440 容器 25px、整组掉到标题下面（顶栏 133px），`@media (min-width:1024px){.tb-actions{gap:6px}}` 用 12 个间隙换回 48px，顶栏回到 77px 单行；320 上顶栏 229px（五排），仍在 720 屏幕的三分之一以内。测试 451 → 458，`probe1987.py` 13/13（真到期真点：`提醒`→`提醒 2`、两行顺序、点击跳转、读完归零、刷新只剩历史不掉数字、清空要确认、320 弹窗不出屏）。`?v=267 → 268`。 |
| — | — | **1.9.86**：1.9.84/85 的那条提醒，只有你正在看的时候才送得出去 ——标签页在后台时，它冲着空房间说话，你回来时早就凉了。这版让两个 watcher 先看 `document.visibilityState`：隐藏时把消息存进 `state.awayExpired` / `state.awaySoon`（到期只存名字，快到期连 `expires_at` 一起存），一句话都不弹；`visibilitychange` 回到 visible 时 `flushAway()` 一次性交付：`你不在时 2 台到期：box-31、box-32` + `box-33 剩 2 分钟 就要到期了`——分钟数按**现在**重算（`Math.round((at - now) / 60000)`），期间已经死掉的从「快到期」里剔掉（`.filter((s) => s.mins > 0)`），所以汇总永远说当下的事实，不复述过期数字，也不回放你错过的每一条。汇总不带按钮（两条消息各自指向不同的机器，一个按钮代表不了）。测试 445 → 451，`probe1986.py` 11/11（真的藏起来 8 秒、藏的时候 0 条、回来 2 条、之后不再重复、320 不出屏、前台那条老路径照旧立刻开口）。`?v=266 → 267`，`app.css` 未改。 |
| — | — | **1.9.85**：1.9.84 说的是「已经到期了」——诚实，但晚了一分钟：那时候里面的活已经没了。这版提前**两分钟**开口（`SOON_SECONDS = 120`，跑在同一个每秒 tick 上），单台那条自带 `续 1h` 按钮：`toast(..., {label:"续 1h", run: () => renewCore(item)})`——知道它要死的这一刻，就是能救它的这一刻。多台同时进窗合成一条 `box-21、box-22 快到期了（不到 2 分钟）` 且**不带按钮**（一个按钮没法代表两台）。记账键是 `expires_at` 字符串而不是「已提醒」布尔，所以续期把时间推回未来就自动重新武装；首帧只记账，打开一个已经进窗的页面不会被念。`renewSandbox()` 拆出 `renewCore()`，卡片那颗按钮仍有 `withBusy` 转圈，toast 里那颗直接跑。`test_console_profile` 438→445、`probe1985.py` 12 条（真倒计时 + 真点按钮 + 真续期：单/并两路、多台无按钮、已进窗不念、点后续期成功且卡片钟回到 59:5x、不再重复念、320 按钮 ≥24px 不出屏），`?v=266` |
| — | — | **1.9.84**：卡片那口钟会自己变红，但**你没在看的钟等于没说**——沙箱在你干活时到期，是这个控制台唯一会让你白干一场的事件。现在 `tick()` 每秒多跑一次 `watchExpiry()`：以 `state.expires_at` 为准，每台只在**跨进已到期的那一刻**说一次（`state.expiredSeen` 记 id，续 1h 把 `expires_at` 推回未来就重新武装）；同一秒到期的几台合成一条 `box-12、box-13 已到期`，超过三台写 `等 N 台`，单台说 `已到期，没做完的活要重来`，颜色是 warn。首帧只记账不播报，所以半夜打开一个躺着死沙箱的页面不会被弹一脸。分享链接里不播报。`test_console_profile` 432→438、`probe1984.py` 13 条（首帧静默、单/并两路、无重复、已死的 box-11 永不被点名、320 上不出屏），`?v=265` |
| — | — | **1.9.83**：筛选框原来的提示是「f 聚焦，Esc 清空」——那是说给有键盘的人听的，手机上两个键都没有。现在这行字变成输入框右边的独立提示 `f 聚焦 · Esc 清空`（`≤720px` 直接不显示），placeholder 只说它筛什么；框内右侧加了一个 **×**（`#filterClear`，26×26、有 hover/focus 描边），只在有内容时出现，点一下清空并**把焦点留在框里**——和空结果里那颗「清除筛选」走同一条 `setFilter("")` 路。顺带发现 Chromium 自己会在 `type="search"` 里画一个 ×（没有点击余量、没有焦点环、Firefox 没有），两个 ✕ 并排；已用 `::-webkit-search-cancel-button` 关掉，只留一个门。× 的显隐挂在 `renderGrid()` 里的 `syncFilterClear()` 上，所以刷新后恢复的筛选一到就能看见它。`test_console_profile` 425→432、`probe1983.py` 20 条（1440 一行 41px、× 在框内、9/45 计数、点击清空后 45 台回来且焦点留在框里、Esc 老路照旧、320 无横向滚动、恢复的筛选自带 ×），`?v=264` |
| — | — | **1.9.82**：1.9.81 让「走过去」算清了顶栏的高度，却没问那把顶栏为什么这么高——320×720 的手机上它是 **269px，占屏 37%**，滚动时你只看得到三分之二张卡。顶栏不能不要（那一排按钮就是这个控制台唯一的导航），所以它变小，不改变：720px 那一档本来就已经收掉副标题、把按钮内距压到 8/12，新增的 `@media (max-width: 480px)` 再往下走——logo 38→28、站名 17→15、`.topbar` 的内距与下边距收紧、`.tb-actions` 的间距 8→6（8px 在 320 上会多买出一整行工具栏：五行 235px，6px 刚好四行 186px）、图标按钮 32×32 → 表现式 38×38（内距单给只有 37×33，所以 `min-width/min-height` 写成 38 并让它自己居中）。按钮还是那 11 个、顺序不变、一次点击照旧。实测 320×720：**269px → 186px**（−31%），四个断点都验过：1440 一字未动（副标题、17px 站名、38px logo），481 不生效（172px），480 生效（172→142），320 全部按钮仍在屏内、无横向溢出、`新建沙箱` 在缩小后的顶栏下照样能点开。`test_console_profile` 420→425、`probe1982.py` 17 条，`?v=263` |
| — | — | **1.9.81**：1.9.78 的「走过去」有两处偷懒。①`block:"center"` 是在**视口**里居中，而 `.topbar` 是 sticky —— 320 上它是四行工具栏、269px，占屏 37%，于是「居中」正好把卡名压到顶栏底下：你被领到一台认不出的卡跟前（截图对比过）。现在 `scrollUnderHeader()` 在顶栏**留出的那条缝**里居中，缝比卡还矮时改成卡顶贴住顶栏下沿。②圈的寿命是从点击算的 1.2s，`scrollIntoView` 的滚动一旦比它久，你到的时候圈已经灭了 —— 现在 `flashCard()` 一个全局计时器只点亮一张，滚动静止（`scrollend`，外加 900ms 兜底）后再亮一次 1.5s；同一张卡连点两次会真的重新亮（`void node.offsetWidth` 强制回流）。`prefers-reduced-motion` 只亮一次、不滚。`test_console_profile` 412→420，`probe1981.py` 16 条（45 台的长列表、滚动 >1500px、圈亮过 1.3s 且比静止晚 1.2s 以上、自己灭、同卡重亮、reduced-motion、320 下卡名在顶栏下沿之下），`?v=262` |
| — | — | **1.9.80**：1.9.79 那句剩余时间是在渲染时算死的，我还把它写成了「取舍」——它不是取舍：`tick()` 本来就每秒给卡片那口钟走一格，于是面板里写着「剩 59m」、身后那张卡却在倒数，是同一个问题两个答案。现在行的 `data-expires` 直接进 `tick()` 的巡检（`.p-sub` 分支先于 clock/bar 分叉），`paintLeft()` 只在文案真变了才写 `textContent`，九行每秒也不产生一次无谓的布局。顺手修掉 1.9.79 自己的用词分裂：行里写 `已过期`、卡片那口钟一直写 `已到期` —— 同一个状态两个词，现在两边都是 `已到期`，行与钟逐字一致（探针断言到秒）。`test_console_profile` 409→412，`probe1980.py` 9 条（倒计时与钟差 ≤1 秒、21 秒后自己变 `已到期` 并变红、面板没被碰过、`永久` 不被拖进倒计时、320 行仍不出屏），`?v=261` |
| — | — | **1.9.79**：1.9.78 让命令面板能找到卡，可找到之后仍要抬头看卡片才知它还剩多少时间。现在是「名字 + 剩余时间」：`leftText(item)` 直接说卡上那口钟的话（`剩 1h 06m` / `已过期` / `永久`，都用 `fmtDuration` 与同一个 `expires_at`），红字只给 `已过期`（11.5px 的红在深底上会发暗，所以再加 `font-weight: 600`，是警告不是灰标签）。名字可缩（`flex: 0 1 auto` + 省略号），时间不可缩（`flex: 0 0 auto`），所以 320 下长名字挤不掉那句时间；只有 `sbox` 行带 `sub`，命令行一个像素没变。`test_console_profile` 404→409，`probe1979.py` 9 条（原名+剩余时间、已过期带 `expired` 类、永久、命令行无时间、一次查询里 `剩` 与 `已过期` 同屏、320 时间在行且不出屏），`?v=260` |
| — | — | **1.9.78**：`/` 之后打一个沙箱名——**这是最自然会打的字**——面板回你「没有匹配的命令」。其实它认得一点点：每个沙箱有 `终端 / 快照 / 文件 / 按建议重建` 四条命令，可那四条的 label 都是「终端 · box-07」，你要的是**它在哪**，不是再开一个终端。现在沙箱本身也是一条：`kind: "sbox"`、label 就是名字、右边安静地写 id（`kbd.sid`，不是键帽：无边框、14ch 省略号），选中它 `revealCard()` 只做一件事——把那台卡 `scrollIntoView({block:"center"})` 并给 `.card.flash` 一圈青色（是状态不是动画，`prefers-reduced-motion` 下照样看得见是哪台），不发请求、不打开任何面板。排序是**一张榜**：同一个 `fuzzyScore`，名字精确命中 1000 分排在「终端 · box-07」的 995 之前，所以「找到它」在「操作它」上面；沙箱最多四条，免得查 `b` 时命令被名字挤没；空查询仍然只有命令索引。被筛选藏住的那台不会回「已经不在列表里了」——先把筛选清掉并说明，再把卡指给你。`test_console_profile` 393→404，`probe1978.py` 12 条（空查询只有命令、名字与 id 都能搜到 sbox 行、行上名字+id、Enter 关闭面板并给那台挂 flash、带筛选时清筛选并提示、无匹配的两种说法、320 行不出屏且能跳），`?v=259` |
| — | — | **1.9.77**：卡片上唯一要**抄出去**的东西是 id（`sandboxctl exec <id>`、`docker logs` 里那一串），而它是整张卡上唯一不能一键带走的——11.5px 的灰等宽字，只能拿鼠标划准。现在 `id sbx001` 那行是个按钮 （`el("button", "sid")`）：悬停变正文色 + 下划线，点击/`Enter` 复制并走 1.9.53 的唯一说话人 `copyAndSay(item.id, "已复制 id …")`，复制失败红字照旧叫人手动选；`aria-label` 写全「复制沙箱 id …」。视觉上仍是原来那行字——`button.sid` 把通用按钮的边框/玻璃底/9px 内边距全部归零，只用 `text-overflow: ellipsis` 防止长 id 撑宽卡片，`:focus-visible` 给键盘一个青色描边。分享页同一行同一个按钮。`test_console_profile` 387→393，`probe1977.py` 10 条（是 button、每卡一个、读屏名、行高仍 22px 内、点击 toast + 剪贴板真读到 id、聚焦后 `Enter` 同样、刷新后仍是按钮、320 不出卡、320 点一下也能复制），`?v=258` |
| — | — | **1.9.76**：勾着的那台被别人删了，数字掉了一个，却没人说一句——`pickedItems()` 里 `else delete state.picked[id]` 把消失的 id 静默摘掉，批量条从 2 台变 1 台，看起来像面板弄丢了你的勾。现在勾选随身带**名字**（`state.picked[id]` 存 `item.name || id` 而不是 `true`，全选/反选、批量后重新勾回也带名字），id 消失时名字进 `state.pickedGone`（最多留 5 个），批量条上多一行 `· box-01 已经不在了`（悬停给全名单），同一句同时发一条黄色 toast——只有一次，因为 id 已经删了，不会再响。勾选被清空但这句话还没读时**批量条不收起**，那颗按钮从「清掉报告」改读「知道了」，一按收句、条自己退场；换一批勾选则整句作废。`test_console_profile` 377→387，`probe1976.py` 14 条（勾两台、后台删一台、按 `r` 刷新：数字只掉 1、条上点名、toast 点名、另一台还勾着；全部放掉后条仍在、按钮读「知道了」、一按即收、下轮轮询不再回来；320 折行不出屏），`?v=257` |
| — | — | **1.9.75**：批量条滚出视野后只剩右下角那颗药丸，而它说的是「已选 2 台 ↑」——**几个**有了，**哪几个**没有。你勾的是一张张有名字的卡片，回头确认时却只有数字。现在药丸带一个名字：`已选 2 台 · box-01 等 ↑`，单个勾选就不带「等」；完整名单进 `title` 和 `aria-label`（`已选 9 台：box-01、box-02…，回到批量条`），失败点照旧叠在右边。名字是**截断**的（`max-width: 16ch` + 省略号，420px 以下 9ch），因为会随勾选长大的药丸迟早盖住半页；`textContent` 里被 CSS 吃掉的永远在 `title` 里。`test_console_profile` 373→377，`probe1975.py` 8 条（2 选/单选/9 选不越过 280px/320 不出屏），`?v=256` |
| — | — | **1.9.74**：「刷新」点一下就是一个请求，点四下就是四个请求，谁后回来谁说话——于是面板可能停在**最早**那个问题的答案上，两次读还会互相把行画乱。现在审计面板一次只发一个拉取（`auditPull` + `auditPullNow()` 包住 `loadAuditRows()` / `loadUsageRows()`），拉取中再来的请求记成 `again`，当前这次结束后**重读一遍输入框**再跑一次——所以跑的是你现在的问句，不是你点按钮时的。第一版把按钮 `disabled` 掉，探针立刻抓到两个毛病：连点只剩一个请求是好事，但按钮聋了——第二下点击被吞掉，改完筛选后的新问题永远等不到答案。改法是**别禁用**：`aria-busy` + 淡到 0.62 + 文案换「正在刷新」，点击照样排队。三次点击 → 两次请求，且最后一次赢。`test_console_profile` 367→373，`probe1974.py` 9 条（含慢响应中途换筛选、回到明细页只拉一次、320 连点），`?v=255` |
| — | — | **1.9.73**：恢复提示会说「已恢复上次的审计筛选：密钥 ci-runner」，然后跟着你走进另一块面板、甚至在你已经换了别的筛选之后还挂着——一句描述旧状态的话，比它描述的状态活得久，就成了误导。现在 `toast()` 把节点还回来，`restoredToast()` 把它记成 `restoreNote`，三个 saver 写存储时调 `retireRestoreNote()` 让它淡出 200ms 后离场。两处更正都是被探针逼出来的：一是**恢复自己会再读一次并保存**，那次保存和用户改筛选长得一样，所以 `armed` 挪到下一个 task 才置位——同一轮的写入仍算恢复本身，之后的才算你；二是**切面板也会 `readAuditFilters()` → 保存**，它写的是同一串字节，「看起来像改了」被误判成改了，于是 `saveAuditFilters()` / `saveJobFilter()` 先比字符串，写入相同就直接返回——顺带省掉整页切来切去的 sessionStorage 抖动。`test_console_profile` 365→367（两条旧的形状断言按新写法改），`probe1973.py` 10 条，`?v=254` |
| — | — | **1.9.72**：1.9.71 那句话说对了，却只有一个方向——它点出「只看密钥 ci-runner」，然后把你留在一个需要跑到另一个面板去找钉子上的 `放掉` 的状态里。现在名字本身就是那道门（`button.tiny.link.usage-door`），点它走的是钉子同一条 `setAuditKey("", "")`，一规则一实现，不会长出两份会漂的「放掉」；操作人版本同理（清空 actor 框）。门是在一行文字里，所以命中区靠 `padding: 7px 3px` + `margin: -7px 0` 撑到 30px 而不抬高行距（裸内联链接只有 18px，320 上根本点不准，探针从此前 18.4 断言 24）。第二个决定：窗口边缘改用分钟（新的 `whenClock()`）——`whenText()` 留着秒是因为审计行是一个瞬间，而 `从 14:53:59 到现在` 只会让人琢磨那个 `:59`，窗口本身就是按整小时选的。`test_console_profile` 357→361，`probe1972.py` 10 条，`?v=253` |
| — | — | **1.9.71**：1.9.70 教会了服务端说「我按哪个条件算的」（`filters` 回显），界面却一个字不提——于是 `9 次调用 · 1 个来源` 到底是这把 key 的 9 次，还是一个你已经忘了设的窗口里所有人的 9 次，读的人无从分辨。现在汇总页多一行 `只看密钥 ci-runner 的调用 · 从 14:53:59 到现在`：**两个半句都取自响应**（`filters` + `since`/`until`），不是取自 `auditView`，所以一个吞掉参数的旧服务端会以「说法和数字对不上」的形式暴露，而不是一句自信的谎。窗口是开放的（前端只发 `since=`）就写「从现在」，`全部时间` 时写「全部时间」，没有任何条件时老实写 `全部来源 · 全部时间`；`.hint` 的灰让给下面那句说明，这行用正文色 + 6px 下margin，因为它是这一页第一句该读的话。`tests/test_usage_filter.py` 20→22（端点把 `since`/`until` 一起回显，且数字同步收窄），`test_console_profile` 353→357，`probe1971.py` 8 条，`?v=252` |
| — | — | **1.9.70**：密钥面板与用量表把你送到「按 key 汇总」，可那一页只会按**时间窗**收窄——「这把 key 到底调了多少」得在一张列着所有来源的表里用眼睛挑一行，旁边全是别人的调用数。现在 `usage_by_key()` 多两个参数 `key`/`actor`，落到两条 `GROUP BY` 共用的 WHERE 上（**key 优先**：`COALESCE(key_id,'')=` 命中就不再加 actor，否则一张改名前的旧行会被 label 一起带进来）；`/api/usage` 收 `?key=&actor=`，返回体多一段 `filters` 回显**实际生效的那个条件**（两者都发时它说 key 赢了，而不是让你猜），`auditView.key/keyLabel` 复用 1.9.50 的钉子、`usageWindow()` 发 `key=`（无 key 才发 `actor=`），`auditInForce()` 把「密钥/操作人」提到两种模式共用的位置（`请求号/状态/方法` 仍只在明细里——那三个是收窄**行**的，写进汇总页就是一句你没发过的谎），`setAuditMode()` 先 `readAuditFilters()` 再加载，于是框里改了条件只要一切页就生效。顺手修掉一个吞掉回显的真坑：`usage_by_key()` 的逐行循环把参数名 `key` 复用成了「这一行找到的 key」，`filters` 于是在循环后读到 `None`——问句在进循环前先存成 `want_key/want_actor`。320 上六列把「失败」挤掉半个，`@media (max-width:560px)` 少两列（作用域、最慢）换取不横滑。`tests/test_usage_filter.py` 20 条进 CI（6 行审计、两把 key 共用一个 label、窗口叠加、端点回显、前端接线），`test_console_profile` 349→353，`probe1970.py` 11 条，`?v=251` |
| — | — | **1.9.69**：三张表都开始记东西了（列表 1.9.56、审计 1.9.67、任务 1.9.68），三处「已恢复…」却是三句不同的口气，而且恢复本身**没有出口**——只在你屏幕上悄悄改了筛选。现在统一成 `restoredToast(what, words, drop)` 一句话，且每一条都挂同一颗 `放掉`：列表放掉回空筛选（`setFilter("")`，键一起删）、审计放掉走 `clearAuditFilters()`、任务放掉回到 `全部 + 每页 40`（`dropJobFilter()`，就是 `saveJobFilter()` 判默认的同一条件，一规则两方向）。按钮是 1.9.62 那颗 `toast(message, kind, {label, run})`，所以「停留更久」这件事自动继承。`test_console_profile` 346→349，`probe1969.py` 12 条断言，`?v=250` |
| — | — | **1.9.68**：任务面板一关就忘自己筛过什么——而它的用法偏偏是「盯着失败的那几条」，这是每五分钟要重新点一次的问题。现在同一个标签页里它也记得（`sbx_job_filter`：`filter` + `size`）。两个决定：**只记问题，不记位置**——页码不恢复（关着的那段时间任务在动，第 3 页已经指向别的东西），恢复后从同一个问题的第一页开始；**只有真的收窄了才写**——`全部 + 每页 40` 是默认状态，写下来等于留一张「什么都没筛」的便条，所以那种情况直接删键。三条入口统一：芯片（`runJobFilter`）、空态卡「看全部任务」、分页的每页条数，都走 `saveJobFilter()`；首次打开说 `已恢复上次的任务筛选：只看「失败」· 每页 20 条`，一个页面只说一次，关掉再开不复述。`test_console_profile` 340→346，`probe1968.py` 12 条断言，`?v=249` |
| — | — | **1.9.67**：沙箱列表从 1.9.56 起就记得自己筛过什么，审计面板却一关就忘——于是「状态 4xx · 最近 1 小时」成了每次都要重新打一遍的问题。现在同一个标签页里它也记得（`sbx_audit_filter`，与 `sbx_filter` 同一套理由）。三个决定：窗口存的是**往前多久**而不是绝对 `since`（10 点存的「最近 1 小时」到 15 点仍该是最近一小时，否则恢复出来的是一条没人关心的时间线）；恢复发生在**第一次读之前**且一个页面只做一次，并在第一次打开时说出口 `已恢复上次的审计筛选：操作人 ci-bot · 状态 4xx · 最近 1 小时`，之后关掉再开不再复述；从密钥面板/用量表跳进来（`auditForActor`）自带问题，走 `openAudit(true)` 跳过恢复、并把它写成新的记忆。三位码会 `pinAuditCode()` 钉回那个只列类别的下拉（`只看 404`），`method`（表头的动词芯片）与每页条数一併存；把四个控件清空或点 `清空筛选并重读` 就删键，下次打开是干净的面板。顺手修掉一个被这版放大的坑：`$("btnAudit").onclick = openAudit` 会把 MouseEvent 当第一个参数传进去，而 `openAudit` 现在那个位置是 `keepFilters`——不改写就永远不会恢复。`test_console_profile` 333→340，`probe1967.py` 14 条断言，`?v=248` |
| — | — | **1.9.66**：一个槽位还是太少。勾回那两台重试，成功了；接着第三批因为别的原因没成，于是你始终没修好的那两台——不是修好了，是**被忘掉**了。现在最近几批排在一张架子上（`state.reports`，新→旧，`REPORT_KEEP = 5`），`state.bulkFail / bulkFailVerb / bulkFailAt` 永远是架子的**头**（`syncHead()`），所以文件里其他只认得「上一批」的代码一行没改。清理是逐份往回走：点一次 `清掉报告` 掉最新那份，下一份顶上来，说 `收起一份，还剩 N 份更早的`。干净跑完不再一律抹掉——`settledHead(ok)` 只在「那份记录里的每一台这次都成功了」时把它撤下来，短一台就留着（会自我删除的真话最坏）。报告标题挂 `（另 N 份更早的）`，正文与导出的 txt 都带 `更早的批次（还没清掉）` 段；存储结构变成 `{reports: […]}`，而 1.9.63 的单条形状照样能读（升级到一半的标签页不该丢掉手里的消息）。`test_console_profile` 327→333，`probe1966.py` 12 条断言，`?v=247` |
| — | — | **1.9.65**：「取消选择」和「不要这份报告了」一直是同一颗按钮——于是放开勾选的动作顺手把唯一的证据也吃了，而报告恰恰是你要留着的：看完那两台没成，你多半要去勾另外一批。现在它只放开勾选；**当没有东西可取消时，同一颗按钮改名成 `清掉报告`**（`取消选择` 变 `清掉报告`，title 也跟着变），报告只在有人明确说不要时才走：一句 `报告已收起，这份名单不留了`，连同 `sessionStorage` 一起清掉。不加第五颗按钮，因为这颗按钮本来就在那里，只是它以前在做两件事。`test_console_profile` 324→327，`probe1965.py` 11 条断言，`?v=246` |
| — | — | **1.9.64**：报告只能靠剪贴板离开页面，而它通常跟着的那句话是「这台不听话，你自己看」——那句话要的是文件，不是一次粘贴。现在 `bulkFailText()` 一个构造器同时喂三处（弹窗正文、复制全文、下载），三份永远不会互相打脸；文件自带抬头 `Sandbox Console · 批量「冻结」失败记录 / 失败：2 台　跑完于 2026-12-25 14:30:31（刚刚）`，否则十台名单发给别人是一份没有主语的清单。文件名跟着批次走：`sandbox-report-20261225-1430.txt`。下载走 Blob + `<a download>`，没有新接口、没有服务端落盘；存完 toast 报出文件名（落在哪个下载目录里太容易被忽略），浏览器拒绝时退回「复制全文」。`test_console_profile` 317→324，`probe1964.py` 10 条断言（含真下载后读回文件内容），`?v=245` |
| — | — | **1.9.63**：一成一败的那个批次，报告只在内存里活到下一次刷新——而「刷新一下看看是不是真没成」正是人在那一刻会干的事，于是唯一的记录被自己按掉了。现在报告写进 `sessionStorage`（`sbx_bulk_report`，和筛选记忆同一套理由：属于这个标签页的活），刷新、回退键、切到终端再回来都还在；「续期」这类失败也照样留。货架期半小时（`REPORT_TTL`），过期的自己消失——今早的报告不是任务，是考古；不像记录的残行（少了 id / 名字没了）直接丢掉，不让老页面留下的东西把新页面渲染成 `undefined（undefined）`。恢复出来时不安静地摆一颗按钮，而是明说：`上次「冻结」有 1 台没成（12 分钟前），点批量条能看`；报告正文里也带 `这批跑完于 2026-12-25 14:23:01（刚刚）`，免得「只勾回这 1 台」被当成刚发生的事。清空勾选、干净跑完、半小时过期，三条路都会把这份记录一起清掉。`test_console_profile` 310→317，`probe1963.py` 8 条断言，`?v=244` |
| — | — | **1.9.62**：冻结错了十台，只能一台台解冻——`冻结 / 解冻 / 标签 / 备注` 本来都是可逆的，可面板只给你一条「2 台已冻结」的通知，回退全靠自己记住每台原来的样子。现在 `toast(message, kind, action)` 能带一颗按钮：干净跑完的可逆批次，那句绿话后面多一颗 `撤销`（停留时间抬到 9 秒，悬停不消失，320 上按钮换到下一行）。撤销不是「反向再点一次」而是**逐台写回各自的原值**：冻结→解冻、解冻→冻结、标签写回每台操作前那份 map（`env=debug` 不会因为加了 `owner` 又被撤没了）、备注写回原句；逐台失败的点名。`续期` 与 `销毁` 永远没有撤销——TTL 只增不减，删除更没得谈；半成功的批次也不给（撤一半留一半是第三种烂摊子，它只给报告）。撤回后那几台自动重新勾上，好让你看见它们。`test_console_profile` 299→310，`probe1962.py` 13 条断言，`?v=243` |
| — | — | **1.9.61**：续完十台，勾还勾着十台——下一次按 `续 1h` 会把刚续过的八台再续一遍，而真正该重试的那两台混在里面看不出来。现在每个批量动作都走同一个收尾 `bulkWrap()`：存下没成的 → 重读列表 → `settlePicks()` 把勾**收窄成还没成的、且还在列表里的那几台**（替换而不是叠加）→ 一句话说完。全成时勾选直接放开并明说 `3 台已续期，勾选已放开`；半成时 `1 台已续期，2 台没成（还勾着的就是这 1 台）`，接着按一次只对那一台发请求。连「勾都勾不回来」的极端情况也照顾到了：全都没成且都已不在列表时，批量条**不跟着消失**（报告长在条上），但 `看名单`/`标签`/`备注`/`销毁` 一律藏起来，只剩 `看没成的 N 台` 和 `取消选择`——空选择配三颗只会骂人的按钮不如不给。`test_console_profile` 291→299，`probe1961.py` 15 条断言，`?v=242` |
| — | — | **1.9.60**：报告看完了，下一步就是「重试那几台」——而重试要先关掉弹窗、再一台台把勾补回来，勾的还不是失败的那几台（成功的那几台也在勾里）。现在只读弹窗 `askRead()` 多了可选的第三个参数：底部追加按钮，每个按钮拿到 `close`，于是「只勾回还在的 N 台」就长在报告里，点完关窗、清掉旧勾选、只勾失败且仍在列表里的那几台，一条 toast 说清 `勾回 1 台，另 1 台已经不在列表里`（已被删除或到期的勾不回来，不许闷掉）；紧接着按 `续 1h` 只对那一台发一次请求，失败还会重新计数。顺带 `.modal-foot` 加 `flex-wrap`：三颗按钮在 320 上原来是贴着边，现在换行。`test_console_profile` 284→291，`probe1960.py` 13 条断言，`?v=241` |
| — | — | **1.9.59**：一次批量十条，两条没成——那句话原来把十个名字全塞进一条 toast，两秒后连截图都来不及。现在 toast 只说数：`8 台已续期，2 台没成`；批量条上多一颗琥珀色 `看没成的 2 台`（只在有失败时出现，数量写在按钮里，半成功的批次绝不会看起来像全成），点开是一份可复制的只读清单——每台一行 `名字（id）`，下一行缩进写服务端原话，末尾提醒先看是不是同一个原因。失败记录改存成 `{name, id, err}` 三段而不是一句拼好的字符串；`取消选择` 时连同报告一起清掉（陈旧的失败清单比没有更坏），滚出视野时胶囊补一颗琥珀小圆点，同一份消息不因为你滚动就消失。`test_console_profile` 278→284，`probe1959.py` 14 条断言，`?v=240` |
| — | — | **1.9.58**：勾完往下翻，批量条就不在屏幕上了——`已选 3 台` 和那六颗按钮一起留在顶部，越往后滚越像「勾选没了」。现在屏幕右下角多一颗常驻小胶囊 `已选 3 台 ↑`，只在批量条滚出视野且仍有勾选时出现（`IntersectionObserver` 判可见，无滚动监听、不逐帧重排），点它把批量条平滑滚回视野并把焦点放到第一颗动作按钮上——不是复制一份按钮：离列表很远的第二颗 `销毁` 只会更危险。`prefers-reduced-motion` 下改瞬移；隐藏的勾选（1.9.57）由批量条自己说，胶囊只报总数。`test_console_profile` 272→278，`?v=239` |
| — | — | **1.9.57**：勾选比筛选活得久——1.9.56 让筛选当选择器用，可筛完再改筛选，`已选 3 台` 里就有一台不在屏幕上了，而 `销毁` 照样会把它删掉。现在批量条自己算：`· 其中 2 台被筛选藏住了`（琥珀色）、一颗 `放掉看不见的 2 台`（悬停/长按列出名字，点了只删勾选、不发任何请求），`销毁` 的确认框也把看不见的那几台点名；`已选 N 台` 旁边多一颗 `看名单`，用只读弹窗把名字 / id / 状态列出来（手机上没 hover）。`test_console_profile` 267→272，`?v=238` |
| — | — | **1.9.56**：筛出来的那几台要一台台点勾——筛栏刚把三台挑出来，机器却不知道。现在 `2 / 3 个匹配` 旁边多一颗 `勾选筛出的 N 台`（有筛选且筛出东西才出现，再点一次变 `取消勾选这 N 台`），一次把可见的 id 全勾上/全放掉，接上 1.9.54 的批量条；筛选本身也记住了（`sessionStorage` 的 `sbx_filter`，一个标签页一份），刷新后框里还是那句话、列表还是那几台，并明说 `已恢复上次筛选：ci（Esc 清空）`——列表莫名变短正是记住筛选最常见的坏下场。chip / 空态清除 / Esc / 创建后清空全走同一个 `setFilter()`；勾选重画收成 `paintPicks()`（不再用 `cssEsc()` 拼选择器），320 下输入框独占一行。`test_console_profile` 257→267，`?v=237` |
| — | — | **1.9.55**：十台机器要的是同一个 `owner=客户A`，不是十次弹窗——1.9.54 的批量条只会续期/冻结/销毁，标签和备注还是一次一台。现在 `标签` / `备注` 两颗按钮就在批量条上，规则只有两条：① **合并，绝不替换**——PATCH 发的是 `Object.assign({}, item.labels, add)`，一台已经有 `tier=gold`、这次只加 `owner` 的机器不会因为批量打标把 `tier` 弄丢（这是那种事后一个月才发现、且找不回原值的 bug）；② **说清写了什么**——`2 台已加上标签（owner、tier）`，不是一句「已保存」；一台拒绝时黄字点名并带服务端原因。顺手把批量循环收成一处：`bulkEach(items, btn, label, fn)` 负责串行 + 记账，`bulkSay(done, failed, verb)` 负责那一句话，五个批量动作共用，省得第二份「两成一败」的措辞慢慢走偏。标签名先在浏览器按 `/^[A-Za-z0-9_.-]{1,32}$/` 拦下（服务端也拦，但没必要发一趟）；留空不算「清空全部」，只回一句「没有要加的标签」——批量清标签不是这个按钮的活。备注留空才是清空，而且会先问一句「这 N 台原有的备注会被清空」，取消则一个 PATCH 都不发。`test_console_profile` 248→257，`?v=236` |
| — | — | **1.9.54**：一次只能管一台——卡片上每颗按钮都只认自己那张卡，于是「把 CI 留下的四台一起冻起来」是四次点击、四次请求、四条 toast，销毁更狠：四扇「请确认」弹窗，第二扇和第一扇问的是同一件事。现在每张卡头多一个 22px 的勾方格（`button.pick`，`aria-pressed` 就是它的状态），筛栏下面多一条批量条：`已选 N 台` + 续 1h / 冻结 / 解冻 / 销毁 / 取消选择。三件小事决定了它可用：① **只列出打得到的动作**——`bulkApplies()` 逐台判断能不能续（没有 `expires_at` 的永久沙箱不算）、能不能冻（已经 paused 的不算）、能不能解冻，按钮上直接写命中数（`冻结 2`），命中 0 就整颗隐藏（第一版是灰掉写「冻结 0」，截图里那行字纯属自我解释）；② **顺序发、逐台算**——`for (const item of items)` 一台一台等回来，manager 后面只有一个 docker socket，十几条 DELETE 并发只会让它看起来像卡死；③ **结果说实话**——全成给绿 `3 台已续期`，有失败给黄 `2 台已销毁，1 台没成：keep-forever（卷被其他容器占用，先解绑再删）`，全败才红；批量销毁的确认框把名字列出来（前 5 台 + `等 N 台`），取消则一个请求都不发。选中状态存在 `state.picked`（按 id 键），所以 15 秒轮询重建卡片、筛掉卡、销毁掉行之后，勾还在原位；列表里已经不存在的 id 会被 `pickedItems()` 丢掉，不让徽标数一个幽灵。分享链接里根本不出现勾方格。`test_console_profile` 232→248，`?v=235` |
| — | — | **1.9.53**：复制失败也照样说「已复制」——`copyText()` 从来不返回值，八个调用点各弹各的绿 toast，剪贴板有没有接住没人知道。局域网纯 http 打开控制台时 `navigator.clipboard` 直接被拒（不是安全上下文），退路是隐藏 textarea + `execCommand`，而那条路的**返回值也一直被丢掉**——于是屏幕上说「私钥已复制」，操作员去粘，粘出来是空的。现在 `copyText()` 返布尔（两条路都算：`execCommand` 报 false 就是 false，抛异常也算 false，textarea 一定被移除），并新增唯一的说话人 `copyAndSay(text, said)`：成了弹调用方那句话（`已复制 42 行` / `私钥已复制` 各不相同），没成弹红字 `复制没成功，请手动选中再复制`（`role="alert"`，6 秒）。八处全部改走它：只读弹窗「复制全文」、审计时间格复制请求号、密钥面板 `copyBtn()`（新 key 与前缀共用）、私钥/连接命令/连接脚本、日志导出。`test_console_profile` 227→232，`?v=234` |
| — | — | **1.9.52**：密钥面板上最该被带走的两段字，都只能靠鼠标划——新签的 key 下面写着「只显示这一次，复制保存好」，然后递给你一段哪儿都能折行的等宽字，**没有复制按钮**；丢了只能再签一把，再去改一遍 CI。另一段是前缀：一把 key 401 之后，日志里只有 `sbx_bbbb22`，想拿去搜得先把那五个字划准。现在两处都走同一个 `copyBtn()`（`navigator.clipboard` + 老的 `execCommand` 兜底 + 成功 toast）：签完新 key，句子里直接跟一颗「复制」主按钮，key 本体从内联样式搬进 `.key-code`（等宽、`word-break`、`user-select: all`，一次点击整段选中，320 下折行不撑破弹窗）；前缀列变成一棵安静的等宽链接，悬停才转青，点一下复制并 toast `已复制前缀 sbx_bbbb22`（按钮上写的就是前缀本身——四颗「复制」长得一模一样等于没有按钮）。没有前缀的行（理论上不该有）写 `—` 而不是 `null`。`test_console_profile` 216→227，`?v=233` |
| — | — | **1.9.51**：任务面板的空态是 1.9.48 没扫到的那一格——点「失败」芯片之后，副标题还写着 `32 个任务 · 平均 41s`，表里只有两行，读者第一反应是「筛选没生效」；筛到没有时，空态只说「这个状态暂时没有任务」，既不说**哪个**状态，也不给回来的路——唯一能回到「全部」的芯片在表格上方，320 宽的屏上正好在视野外。现在：① 有筛选时副标题把两个数一起说清（`32 个任务 · 只看「失败」2 条`），总量和命中量不再互相冒充；② 空态把条件翻成人话（`当前在看：状态 失败`）并在卡里放一颗「看全部任务」，和 1.9.48 审计那颗同一个形状；③ 芯片栏和空态卡改走同一个 `runJobFilter()`——原来「点芯片」这句 `jobsView.filter = f.key; jobsView.page = 1;` 只写在一处，第二个人想改筛选就得再抄一遍，抄漏 `page` 就会落在不存在的第 3 页上；④ 芯片补上 `aria-pressed`，读屏和 CSS 说的是同一件事。顺带修掉一个从 1.9.35 就在的显示 bug：副标题把总数和单位拆成数组两项交给 `join(" · ")`，于是每刷新一次都写成 `2 · 个任务 · 平均 2m`——数字没错，句子是坏的，所以一直没人报。文件不新增接口、不改后端，`test_console_profile` 209→216，`?v=232` |
| — | — | **1.9.50**：名字不是身份——两个 `ci-bot` 的调用混成一团。1.9.47 从密钥行或用量表跳到审计时，带过去的是**label**，而 label 可以重复：上周吊销的那把和昨天新签的那把都叫 `ci-bot`，点「记录」看到的是两把 key 混在一起的 400 次，屏幕上没有一句话说这件事。审计行本来就存 `key_id`（`api_keys.id`，改备注不会变、也永远不撞），`/api/usage` 早就按它归组——只有审计这条线还只会按名字问。现在 `_audit_filter()` 多一个 `key`，`audit_tail` / `audit_count` / `audit_range` / `audit_iter` 四个 reader 一起认（导出与分页因此同口径），`/api/audit` 与 `/api/audit/export` 都收 `key=`（与 `actor` 是两个条件，可叠加）；前端把「这一把 key」钉成筛选栏里的一枚 chip（`正在只看这一把 key：ci-bot` + `放掉`），因为看不见的筛选就是撤不掉的筛选；钉住时**不再同时发 `actor`**（改名后的老行还写着旧名字，`actor =` 会把它们悄悄丢掉）；手动改 `actor` 框即视为接管这个问题，chip 自动撤掉。落点全部改成带 id：密钥行「记录」传 `row.id`，用量表传 `row.key_id`，审计行点操作人用自己的 `row.key_id`。`tests/test_audit_key.py` 27 条进 CI，`?v=231` |
| — | — | **1.9.49**：导出被截了一半，看起来和导全了一样——`/api/audit/export` 默认上限 50 000 行，命中 84 120 行时 CSV 就那么停在第 50 000 行，表头正常、字节数正常、toast 只说「已导出 1.2 MB」，没有任何地方告诉你尾巴被切掉了。CSV 走的是 `StreamingResponse`，流一旦开始就不能再改响应头，所以在开流**之前**先用同一个 WHERE 跑一次 `audit_count()`（成本本来就被 `AUDIT_LIMIT` 限住）把 `x-audit-total` / `x-audit-limit` 写进头里，JSON 分支同样多给 `total` / `limit` 两个字段（`count` 仍是实际返回条数，脚本不用改）。前端按 `total > cap` 分岔：没截断给绿 toast `已导出 84,120 条 · 1.2 MB`，截断了给黄 toast `命中 84,120 条，只导出了前 50,000 条；缩小时间范围可以导全`；遇上老 manager（没有这两个头）退回只报字节数，不说假话。同一条链路上还补了两处：下载期间按钮进 `导出中…`（慢链路上原来几秒没有任何反馈，还能连点两次下两个文件），以及 `onclick` 改成显式把按钮传进去——`onclick = handler` 交给回调的是 MouseEvent，`withBusy()` 拿到的会是一只事件、按钮根本不会被按住。`tests/test_audit_export_count.py` 19 条进 CI，`?v=230` |
| — | — | **1.9.48**：空面板是个死胡同——十点手点了一个「只看 404」的芯片，十一点回来时那格还是 404、一行不剩，而屏幕上五个控件没有一个能看出是它在拦。现在空态不再只说「没有符合这些条件的调用记录」，而是**把生效的条件用自己的话说出来**（`当前在看：状态 4xx`），下面一颗「清空筛选并重读」把五处一起归零（`actor`/请求号/状态/钉进去的具体码/时间窗口，`method` 没有输入框，靠重读把每颗芯片的 `aria-pressed` 复位），并给一条 toast。明细与「按 key 汇总」两个面板共用这一张卡——用量那边唯一的筛选项是时间窗口，同样是「看着像从来没有调用」。没筛任何条件时仍是原来那张安静的空态卡，不会凭空长出一颗没用的按钮。顺带把副标题的 `这一页 0 条` 改成 `没有记录`：0 条读起来像翻页坏了。`test_console_profile` 203→209，`?v=229` |
| — | — | **1.9.47**：「这把 key 到底在干什么」原来要跨两个面板手工接起来——用量表告诉你 `ci-bot` 调了 400 次，想看是哪 400 次，得关掉面板、开审计、把屏幕上已经有的那个名字重新敲进筛选框。现在点用量表里的**密钥名**，或者密钥管理里那一行的**记录**，就直接落到审计，并且 `actor` 已经填好、状态清空、时间窗口回到「全部时间」（这一步不能省：窗口停在「近 1 小时」，一把早上用过的 key 会看起来像从没调用过）。这不是新接口——审计记的 `actor` 本来就是 key 的 label（`main.py` 写 `who.label`），用量表也按 label 显示，所以两个面板说的是同一个词；`tests/test_key_trail.py` 12 条把这条**没写下来的约定**钉住：同一把 key 在 `/api/usage` 里的 label 与本 key 在 `/api/audit?actor=` 的行数必须对得上，且 `actor=nb` 不能命中 `nb-trail`（精确匹配，所以按钮必须送整串）。`test_console_profile` 197→203，`?v=228` |
| — | — | **1.9.46**：审计的`状态`列是最后一张只能看、不能收窄的格——面板上的下拉只有 2xx/4xx/5xx 三档，而「哪几条 404」得靠肉眼翻页。其实服务端一直收得下具体状态码（`status_bounds()` 早就能把 `404` 变成 404..404），只是前端从没这么问过。现在点状态芯片就只看这个码，再点放掉；被选中的码会作为临时选项钉进那个下拉（`只看 404`），下拉仍是「当前在看什么状态」的唯一权威——手选一个区间，钉进去的码就自己撤掉。芯片沿用原来的`state-tag` 外观（不加下划线、不位移），生效时只多一圈 `box-shadow`。顺带把 `status=abc` 这条路径测实：400 + 一句人话，不是堆栈。`tests/test_audit_code.py` 18 条进 CI（含「403 不能被 404 命中」「导出 JSON/CSV 同一口径」「表头一个字没变」），`test_console_profile` 193→197，`?v=227` |
| — | — | **1.9.45**：任务面板也有同一扇「猜出来的门」——任务行上的沙箱名是拿 `payload.sid` 和**这张标签页轮询过的列表**比对的：一分钟前用 CLI 建的沙箱，在它自己的快照任务上写着「（已删）」；一分钟前删掉的沙箱，还留着一个点进去空空的门。现在 `/api/jobs` 与 `/api/jobs/{id}` 在返回前就从数据库挂上 `sandbox: {id, name}`（复用 1.9.44 的 `sandbox_names()`，每页多一条查询），`null` 才表示真没了；前端列表里有更新的名字就以列表为准，「在不在」只认行上的答案。`tests/test_job_sandbox.py` 进 CI（含「改名后行跟着数据库走，不是旧名字的快照」「多一条横线的 id 仍命中」「删掉后同一行变 null」），顺带修掉一处：门虽然有了，点下去还是走 `openSandboxFiles(sid)` 自己再查一遍列表——查不到就 toast「已经不在了」。现在把行上的答案一起递进去（`openSandboxFiles(sid, box)`），刚建的沙箱也能真的走进去。`test_console_profile` 189→193，`?v=226` |
| — | — | **1.9.44**：审计里的门原来是前端自己猜的——`/api/sandboxes/<id>/...` 拿去和**这张标签页加载过的那份列表**比对。那份列表永远落后一个轮询：一分钟前用 CLI 建的沙箱还不在里面（它自己的记录看起来像孤儿、没有门），一分钟前删掉的沙箱还在里面（点进去是一片空）。现在后端在返回时就从数据库把答案挂在行上（`sandbox: {id, name}`，每页多一条 `SELECT id, name FROM sandboxes`，表本来就被配额限得很小），`sandbox: null` 才真正表示「没了」；前端列表里有就以列表为准（名字更新）、没有就用行上的答案。路由去横线/大小写归一，和 `sidKey()` 一致。`tests/test_audit_sandbox.py` 14 条进 CI（含「删掉后同一行变 null」「JSON 导出同样带字段」「CSV 表头一个字都没变」），`test_console_profile` 186→189，`?v=225` |
| — | — | **1.9.43**：审计里还有一列是死的——`方法`。想看「谁在 PUT」得自己记住页面上的写法，而筛选框只有操作人/请求号/状态，没有动词。现在点 `GET`/`PUT`/`POST` 就只看这个动词，再点放掉，和 1.9.42 的操作人是同一套样式与 `aria-pressed` 语义，两个筛选还能叠在一起（`method=POST&actor=ci-bot`）。顺带修掉一个真 bug：`/api/audit/export?format=csv` 走 `audit_iter()`，而它**从来没有 `req` 参数**——按请求号筛选后导出的 CSV 是全量。`store.py` 里审计过滤原本有三份 WHERE（`_audit_filter` / `audit_range` / `audit_iter`），现在 `audit_range` 与 `audit_iter` 都改成调 `_audit_filter`，三处口径只剩一份，`method` 只加在一个地方。`tests/test_audit_filter.py` 17 条进 CI（含「三种 reader 结果必须一致」与「导出口径一致」），`test_console_profile` 182→186，`?v=224` |
| — | — | **1.9.42**：审计里最常问的一句是「这条是谁调的」，可 `ci-bot` 是死文字——想看这个 key 的全量调用，得把屏幕上已经有的名字重新敲进左边那个筛选框。现在点它就筛，再点一次放掉（`aria-pressed` 表状态，正生效时变青色实下划线），同时给一条 toast 说明当前只看谁。平时不喧哗：跟正文同色、虚线底边，悬停才变青。`button.tiny.link` 是 (0,2,1)，覆盖必须带 `button.tiny.link.audit-actor` 前缀，否则青色下划线会盖回来。`test_console_profile` 178→182，`?v=223` |
| — | — | **1.9.41**：审计里半数的路径都在点名一台沙箱（`/api/sandboxes/<uuid>/files`），可那个 uuid 没人认得出是哪台。现在这种行会在路径前面带上沙箱名（`payload` 同款的 id 归一化，横线有没有都认），点名字先关审计、再开那台的目录面板。沙箱已经没了的行**不给**门，路径照旧可读——审计记录比沙箱活得久，这里不能像任务行那样标「已删」，那会让一屏历史全是灰标签。门和路径放在同一个子容器里：手机上 `td` 是「标签 + 值」两列 grid，两个松散子节点会把路径挤进标签列。`test_console_profile` 174→178，`?v=222` |
| — | — | **1.9.40**：任务行不再只写「快照 / 失败」。那行唯一能看出是哪个沙箱的地方，是错误文本里的 tar 路径；现在种类下面一行就是沙箱名（`payload.sid` 去 `state.list` 里认，长短横线都无所谓），点它直接开那个沙箱的目录面板，不用关掉任务面板再去格子里找。沙箱已被删的，显示「deadbeef（已删）」灰字，点了给一条黄色提示而不是开个空面板。没有做成第六列：手机上的任务表是按五格 grid 排的，名字是这一行的注解，不是一个测量值；长名字 15ch 截断加省略号，「已删」这种定长标签不截。`test_console_profile` 170→174，`?v=221` |
| — | — | **1.9.39**：快捷键和帮助面板改成同一张表。帮助原来是一段手写 HTML，所以 `f`（搜索沙箱）实现了很久、帮助里一直没有；现在 `SHORTCUTS` 一张表同时喂键盘处理和帮助弹窗，新键不可能只出现在一边。顺手补上面板缺的两个键：`f` 和 `Esc`（关闭当前面板）。更实的两个：① **分享链接（`/s/<token>`）也吃快捷键**——那些面板按钮是 `hidden`，可 keydown 不管 `hidden`，`j` / `u` / `y` 能把只读访客送进满是 403 的面板，命令面板里还列着「新建沙箱 / 维护 / 审计」；现在 `admin: true` 的键在分享模式下不响应，面板也按同一标记过滤，只留刷新 / 主题 / 帮助 / 文件。② **Esc 关错面板**——`querySelector('.overlay.open')` 拿的是文档顺序第一个，两个面板叠着时关掉的是下面那个；改成取最后一个（真正在最上面的）。另外空查询的命令面板原来只显示 9 条，「主题 / 帮助 / 审计 / 用量」永远排在九行之后又滚不到；空查询现在就是完整索引（列表本身可滚），输入内容时仍是 9 条。`test_console_profile` 161→170，`?v=220` |
| — | — | **1.9.38**：320px 也是手机。把每个面板在 320×800 下走了一遍，三处真问题：① 整个页面**比自己所在的屏幕宽 30px**——卡片网格是 `minmax(330px, 1fr)`，`minmax` 的下限不会缩，于是 320 屏上页面实宽 350，卡片、状态标签、筛选框全在右边界外挂着；改成 `minmax(min(330px, 100%), 1fr)`，330 以上一点没变。② 顶栏只在 ≤720 换行，**721~1000 这段（平板）最后一个按钮跑出屏幕**——768 上「新建沙箱」在右边界外 184px；按钮现在是一个组（`tb-actions`），整组只在自己放不下时才换行，1280 以上仍是单行。③ API Key 是唯一没有堆叠的表，320 下「吊销」在自己弹窗外面 28px；同时它的「最近使用」还在用 `toLocaleString()`，是控制台里最后一个没跟着 1.9.36 走的时间格（`12/25/2026, 4:50:40 AM`）——现在也是 `whenText()`，今天 `04:58:37`、tooltip `2026-12-25 04:58:37 · 1 分钟前`。顺带：手机上的首屏三张统计卡从竖排 370px 压成一行 68px（第一张沙箱卡提前约 300px 出现），「全文 / 全路径」这类小链接的点击高度补到 28px，320 下弹窗标题不再从「管 / 理」中间断行。`test_console_profile` 154→159，`?v=219` |
| — | — | **1.9.37**：被切掉的文字**看不全**。任务失败的原因、审计的路径、卡片备注都只留了 `title`——那是只有鼠标能兑现的承诺，而这个面板最常被在手机上看：失败的任务在你手机上展开，错误停在 `No space left on…`，一半的原因和另一半的英文一起消失。现在超长的文本自己带一个「全文」按钮，点开是本版新增的**只读弹窗**（等宽、保留换行、`复制全文` + `收起`、Esc 关闭、关闭后焦点回原位），标题会写清 `全文 · 3 行 · 228 字`；截断本身改成在**词边界**收尾，不再把 `device` 劈成 `dev`。顺带修掉手机上的连带问题：任务表在 390px 下被压成每列一个汉字、`全文`/`重试` 被顶到屏幕外，审计表七列并排让**最该看的路径**跑出右边——现在两张表在 ≤640px 各自变成「标签 + 值」的堆叠行，备注超过两行自动展开而不是被 clamp 吃掉。`test_console_profile` 143→154，`?v=218` |
| — | — | **1.9.36**：时间戳只写了**几点**——审计面板、任务面板、按 key 汇总的「最近一次」都用同一个 `clockTime()`，输出 `14:22:31`。可审计面板的筛选条件**就是**时间窗（最长 7 天），于是在那张最需要看日期的表上，昨天和今天读起来一模一样。现在一个 `whenText()` 按新旧自动降精度：今天 `14:22:31`、昨天 `昨天 14:22`、今年内 `12-19 14:22`、跨年 `2025-12-24`；单元格的 tooltip 带**完整时间戳 + 相对时间**（`2025-12-24 08:36:11 · 3 天前`），审计的时间列还在末尾保留自己的「点击复制请求号」。顺带把只认 KB 的 `kbLabel()` 删掉——导出 1.4 MB 的 CSV 原来提示「已导出 1400 KB」，现在走已有的 `fmtBytes()` 说「1.3 MB」。`test_console_profile` 138→143，`?v=217` |
| — | — | **1.9.35**：两处**悄悄截断**——控制台的任务列表拿到全量之后 `.slice(0, 40)`，第 41 条起的任务（连同它们身上的「重试」按钮）在界面上**根本不存在**，也没有任何提示；审计面板只能看最新那 `limit` 条，翻不到更早；更糟的是「导出 CSV」复用了同一条查询，于是**导出被页面大小截断**（默认 200 行，一万行审计也只能导 200 行）。现在一个自研 `pagerBar()` 管两张表：`共 N 条 · 第 x / y 页` + 每页 20/40/100 + 上一页/下一页 + 跳页输入框（Enter 也生效，页码越界给琥珀提示而不是静默）；条数选择用最小档 20 做门槛，所以把每页选成 100 不会把翻页控件一起选没。后端 `/api/audit` 新增 `offset`（`ge=0`，负数 400）与 `total`（同一套筛选条件数一遍，`Store._audit_filter()` 让 `audit_tail` 与 `audit_count` 共用一条 WHERE，避免两处条件各自漂移），导出只带筛选条件、不带页。审计页翻到保留策略扫掉的位置时自动退回最后一页，不假装「这个条件没有记录」。新增 `tests/test_audit_page.py` 19 条进 CI，`test_console_profile` 126→138，`?v=216` |
| — | — | **1.9.34**：`留空则清除` 其实清不了——输入弹窗用 `null` 同时表示「取消了」和「什么都没输」，于是「备注（留空则清除、最多 200 字）」和「标签（留空则全部清除）」这两处**永远清不掉**：清空输入框再点确定，弹窗回 `null`，调用方当成取消直接 return，卡片上的备注还在。现在弹窗多一个 `allowEmpty`：Enter /「确定」在开关开着时回 `""`，取消、Esc、点遮罩、点 × 仍然回 `null`；`askText(body, value, allowEmpty)` 往下透传，两个说「留空则清」的调用点显式打开它。后端本来就接受`note: ""` 与 `labels: {}`（`None` 才是「不动这个字段」），所以只改了前端。`test_console_profile` 122→126，`?v=215` |
| — | — | **1.9.33**：卡片上那三颗按钮跟上 1.9.32 的规矩——`冻结`/`解冻`、`续 1h`、`销毁` 原来各自手写`btn.disabled = true`，而 `销毁` 更糟：**确认框开在 disable 之前**，双击就是两个确认框，第二个 `DELETE` 回来一条404 的红条紧跟在「已销毁」的绿条后面。现在三颗都走 `withBusy()`，文案换成「冻结中… / 解冻中… / 续期中… / 销毁中…」，确认框挪进按住区间内（连点只弹一次框）。`finally` 还原原 disabled 状态，所以重渲染之后也不会留下半截状态。`test_console_profile` 119→122，`?v=214` |
| — | — | **1.9.32**：一个按钮同一时刻只干一件事——维护面板那十颗按钮（快照保留、只清到期、拉回副本、补算摘要、试清理、清理、自检、修复、立即备份、刷新列表…）和快照表里的「删除」，点下去就是一次几秒到几十秒的请求，中间**什么都不挡**：双击「清理悬空镜像」等于两次清扫同时扫同一批悬空镜像，双击「删除」则是在「已删除」的绿条后面再跟一条 404 的红条。现在统一 `withBusy(按钮, 文案, fn)`：第一下点击后按钮自己按住（`data-busy` 挡住后续点击、`aria-busy` + `cursor: progress` 说明它在干活），文案换成「清理中… / 备份中… / 删除中…」，`finally` 里连**原来的 disabled 状态**一起还原（「拉回副本」「补算摘要」本来就不该点，结束后不能变成能点）。确认弹窗也在按住区间里，所以连点两下只会弹一次框。`test_console_profile` 115→119，`?v=213` |
| — | — | **1.9.31**：慢的地方得说自己慢——`docker df` 本来就是几秒的事，可维护面板在等它的时候一片空白，看起来和「没有数据」一模一样；快照、备份、录像、API key、任务、审计、用量这七处也一样。现在统一 `beginLoad(容器, 文案)`：空容器就先放一张 **loading 卡**（实线边 + 灰字 + 旋转小环），**已经有的内容不清空**——所以「刷新」「修复后重读」不会再闪一下白屏，这正是实时面板最像坏掉的地方。`maintTable` 原来那句 `加载中（docker df 需要几秒）…` 的纯文本也换成同一张卡。小环在 `prefers-reduced-motion` 下停转（换成静态描边），不动的圆环比转的更不礼貌。`test_console_profile` 112→115。`?v=212` |
| — | — | **1.9.30**：空列表和报错，十五个地方十五个样子——控制台里「还没有快照 / 还没有备份 / 这个条件下没有调用记录」这类空态，原来是一句内联的 `<div class="hint" style="padding:10px 6px">` 写了十五遍，各自带各自的 padding 和颜色；更糟的是它们被 `innerHTML` 塞进 **`<table>`** 里——浏览器会把游离的 `<div>` 养到表格外面，于是那句提示其实没落在它该落的格子里（`snapTable`、`jobsTable`、备份、录像、审计、用量都中招）。现在统一走 `emptyBox(text, hint, tone)`：一块虚线框的空态卡（一句话 + 一行往后怎么做），报错走 `failedBox(err)` 同一样式染红——十三个调用点全部换过来，面板之间再也没有第二种空态长相。同一轮把提示条按严重程度排时长：红色 6 秒、黄色 4.2 秒、绿色 2.6 秒（原来三种一律 3 秒，docker 的长报错还没读完就没了），长文案给 `max-height: 40vh` 可滚动而不是被裁掉；补上缺失的 `.toast.warn` 琥珀色（此前 warning 与普通提示长得一样）；最后把漂移「修复」上残留的浏览器原生 `confirm()` 换成全站同一个确认弹窗——原生框在手机上、暗色下都读不清，也没法用主题按钮关。`test_console_profile` 105→112。`?v=211` |
| — | — | **1.9.29**：建沙箱的那一两秒不再被当成漂移——`create` 的顺序是「卷 → 容器 → start() → 写行」，行没写之前容器和两个卷都带着 `sbx.managed=true` + `sbx.sandbox=<新 id>` 标签，而库里没有这行。清扫函数 1.9.21 起就靠 `_creating` 认领集绕开它了，**读的那一趟没学**：`drift()` 拿库里的行当「存活集合」去比，于是正常创建的沙箱回成「1 个无主容器 + 2 个无主卷」，控制台打印「漂移：1 个容器没人认领（sbx-…）」，开了漂移告警的还会发 webhook——没人能处理，还专挑忙的时候来。现在读也看 `_live_ids()`（行 ∪ 正在建），认领在就闭嘴、认领撤了照常报（否则真孤儿会被藏起来）。新增 `tests/test_drift_creating.py` 11 条并进 CI |
| — | — | **1.9.28**：一个容器抽风，不该让整个自检瞎掉——`drift()` 原来把「逐个问容器状态」整段包在一个 `except ENGINE_ERRORS` 里，所以只要有一台容器 docker 答不出来（半死的 daemon、卡在怪状态的容器），整份读就抛 500：`GET /api/maintenance/drift` 报错、控制台「自检漂移」按钮什么也给不出。现在那种记录改成**计数**（`unread`），报告、摘要、`/metrics` 的 `sandbox_manager_drift_unread` 都带着它，控制台那行补「N 条记录没查成（docker 报错），按现状算」并转琥珀色；这些记录**保留不删**（靠猜删等于让活着的沙箱丢卷），而 daemon 真的挂了时后面的 list 调用照样失败，仍按 500 处理。同一轮把 `_seed_drift` 与 `drift()` 里两份 15 键摘要字面量收敛成单一 `_drift_summary()`（这个字段 1.9.22/24/25/28 各补过一次，每次都要改两处）。新增 `tests/test_drift_partial.py` 16 条并进 CI，`test_console_profile` 103→105 |
| — | — | **1.9.27**：关掉自动巡检不该报警——`SANDBOX_DRIFT_CHECK=0` 是支持的设置（GC 循环的条件是 `> 0`），但接口把 `0` 原样给了控制台：面板写着「还没扫过（每 0 分钟自动扫一次）」，陈旧判定的尺子退化成 `(0 || 300) × 2`，于是一份**没人再刷新**的旧读数会一直挂着琥珀色「巡检可能卡住了」——没有巡检，哪来的卡住。现在两个接口在关闭时给 `check_seconds: null`（新增 `drift_every()`，一处判断），控制台据此说「自动巡检已关闭，点「自检漂移」可以现在扫」、行尾补「（自动巡检已关闭）」且**不再**染色；服务端没给间隔（旧版 manager）时同样闭嘴，不自己发明一把尺子。`tests/test_drift_freshness.py` 9→13 条覆盖开关两种状态，`test_console_profile` 101→103 |
| — | — | **1.9.26**：摘要只说「一致」，不说**是多久之前**的一致——GC 循环卡在长任务后面（慢镜像拉取、慢 exec）时，一条 40 分钟前的「一致 · 看护 3 个沙箱」和刚扫完的长得一模一样，而这正是最该怀疑的时候。现在摘要的 `checked_at` 变成三个读者共用的一把尺：控制台行尾写「· 2 分钟前」，超过 2 个巡检周期改写成琥珀色的「这份摘要是 12 分钟前的，巡检可能卡住了」并把整个值染成 `--amber`；`/api/maintenance` 与 `/api/maintenance/drift` 都带 `age_seconds`，`/metrics` 出 `sandbox_manager_drift_age_seconds`（没有读数时**不输出**，而不是输出 0）；时钟回拨/超前时年龄取下界 0，不出现负数。新增 `tests/test_drift_freshness.py` 9 条并进 CI，`test_console_profile` 97→101 |
| — | — | **1.9.25**：启动那趟自检不再白跑——`startup()` 本来就会 reconcile + 扫两种孤儿，但结果直接丢掉，于是每次重启后的 `SANDBOX_DRIFT_CHECK` 秒内维护面板写着「还没扫过（每 N 分钟自动扫一次）」，把刚做完的检查当成没做。现在启动结果按巡检同一结构写成首份摘要（`origin: "startup"`），删掉的记录连名字一起（reconcile 之前先拍 id→name 照片，否则只能报「1 条」）；控制台那行改说「启动时查过：一致 / 启动时清掉了：… / 启动时清了半截：…」，巡检自己写的摘要标 `origin: "gc"`，重启后立刻就知道宿主状态。`test_drift_detail` 31→41，`test_console_profile` 94→97 |
| — | — | **1.9.24**：`repaired: true` 不再等于「修好了」——docker 在自检读完、清扫跑之前没响应时，两个 `_sweep_orphan_*` 各自 `return removed`（空表），`_reconcile` 里查不到的记录也原地保留，三处都会让报告写着「修好了，什么都没删」，和「宿主本来就干净」长得一模一样。现在三处都把没干成的活记进 `repair_detail.skipped`（容器列表读不到 / 卷列表读不到 / 某条记录查不成 / 某个东西删不掉），并给出 `repair_incomplete: true`；控制台 verdict 改说「没修全：…卡在…下一轮自动扫描会再试」，主表那行写「修了一半」。顺手修掉一个 1.9.23 遗留的显示 bug：摘要里的 `drifted` 是**修复前**的值，原来先判 `drifted` 就先渲染，成功的修复后主表仍显示「漂移：…」，现在先判 `repaired`。`test_drift_detail` 19→31，`test_console_profile` 90→94 |
| — | — | **1.9.23**：修复的结果要落到界面上——`drift(repair=True)` 从 1.9.22 起会回 `repair_detail`，但控制台点完「修复」只说一句「修好了」，自动修复更是连一句都没有。现在控制台把删掉的东西逐个念出来：点修复时是「修好了，一共删掉 1 条失效记录（sbx-victim）、1 个无主容器（leftover-box）、1 个无主卷（leftover-vol）。现在 2 个沙箱三方对得上」，没漂移时明说「这次没动任何东西」；主表那行在自动修复后写「刚修复：…」。`/api/maintenance` 的 `drift.summary` 也带上 `repaired` / `repair_detail`，控制台不用再单独问一次。`test_console_profile` 86→90，`test_drift_detail` 18→19 |
| — | — | **1.9.10**：修掉审计 JSONL 滚动的死路——滚动把文件改名成 `.1` 之后，进程还在用**旧句柄**往里写：结果 `audit.jsonl` 从磁盘上消失、下一次 `stat()` 拿不到文件、滚动再也不触发，`.1` 一路涨到上限，而所有新行都写进了没有名字的 inode。现在滚动后关句柄重开，`audit.jsonl` 永远在原位；文件被人删掉/移走时也会自动重建，不用重启。同一次还收紧了告警节流表（按 dedupe bucket 记时间，漂移按「受害者集合」分桶，等于一次事故一行、永不回收 → 加了超过 256 行才做的过期清理），以及队列满时**不再白拿 30 分钟静默**（先把桶还回去，下一 tick 还能再发）。新增 `tests/test_notify.py` 22 条进 CI；顺手修掉版本锚点测试的子串误判（`1.9.10` 含 `1.9.1`，老写法一升版就红） |
| — | — | **1.9.9**：`sandboxctl.py` 补上最后一块缺口 `share`——发链接、列链接、废一条、废全部，以前只能在控制台点。token 只出现一次（服务端存哈希），所以命令把它打在 stdout 第一行并提示「copy it now」；`--read` 限定只读、`--ttl 0` 明确念出「永不过期 = 漏出去的 shell」、`--revoke-all` 只作用于当前沙箱且非 tty 必须 `--yes`。CLI 契约测试 53 → **74** 条，其中一条拿新签的 token 真去开沙箱，另一条确认公开视图不带 `id`/`share_token`/`ssh` 三样东西。服务端零改动，版本串不动 |
| — | — | **1.9.8**：把 `docs/FOOTPRINT.md` 的数字从 1.6.7 重测到 1.9.7（**纯文档，零代码改动**）——八个版本的功能压下来没有变胖：GHCR 上 amd64 镜像压缩后 **71.16 MiB**（arm64 71.35 MiB，逐层相加，不是换算）、镜像内 site-packages **34.1 MiB wheels**、启动峰值 RSS **32.7 MB**、`import app.main` 中位 **374 ms**（2 核云主机，别跟老机器上的 238 ms 比）、启动加载 **497** 个模块（比 1.8.6 多 2 个，就是 `health`/`profile`）。顺带实测否掉一个「预编译 `app/` 能省启动时间」的假设：有没有 `.pyc` 都在 376–385 ms，不改 |
| — | — | **1.9.7**：修掉 1.9.6 的结论新鲜度问题——结论只描述「运行中的容器」，`freeze` 之后卡片是 `paused`，那个 `unhealthy` 却还在，于是暂停的沙箱被画上一枚「健康检查失败」。现在 `lookup()` 认状态：条目必须是在 running 时取的，调用方传进来的当前状态也必须是 running，否则一律当没有结论；`freeze` 的沙箱也不再被巡检。不新增任何 inspect，静态资源无改动（`?v=199` 保持不变，不为同样的字节让浏览器重下） |
| — | — | **1.9.6**：健康检查结论从弹窗推到卡片，且**不给列表轮询加任何 inspect**——1.9.5 的结论只有点开弹窗才看得到，而列表每 15 秒轮询一次、逐容器 inspect 得不偿失。新增 `app/health.py`：后台按 `SANDBOX_HEALTH_INTERVAL`（默认 60 秒）只 inspect **一台**最久没检查的运行中沙箱，结论存内存（上限 512 条，删沙箱即丢）；`GET /api/sandboxes` 白送这个结论，卡片只对 `unhealthy` 打一枚琥珀 chip（点它直接开「建议」弹窗），`healthy`/`starting`/`unknown` 一律不出声——一直在的 chip 没人看。顺带修掉一个真问题：单台读取（`GET /api/sandboxes/{id}`）会顺手刷新缓存，否则刚在弹窗里看到的结论要等一分钟才一致；CLI `list` 的 marks 列同样只在 `health=unhealthy` 时出现 |
| — | — | **1.9.5**：建议弹窗多一行「现在状态」——`status: running` 不代表里面还活着（运行镜像的 HEALTHCHECK 探的是容器内 sshd），所以 `/profile` 现在带回 `status` / `health` / `ttl_remaining` / `permanent`（一次 inspect，只在点击时发生，不进轮询）；健康检查失败显示琥珀色「重建更划算」，没配健康检查就说「这个镜像没有健康检查」，停机则「已停止」；`sandboxctl profile` 的 `now` 行同步成 `running / healthy`；契约测试从 `item.<field>` 扩到 `renderProfile` 里的 `data.<field>`，两个 payload 一起对 |
| — | — | **1.9.1**：命令面板多一条「按建议重建 · <名字>」（`Ctrl/⌘+K` → 输入「建议」），跳过弹窗直接按实测数字把新建框填好；两条路径共用 `applyRecommendation()`，只填表不提交 |
| — | — | **1.9.0**：控制台每张卡片多一个「建议」——把实测峰值和「重建该开多少」摊开（核数 / 内存 / TTL / 置信度），下面一个「按这个建一个」把数字填进新建框，不会动正在跑的那一台；只多发一个 `GET .../profile`，关掉弹窗就不再请求 |
| — | — | **1.8.9**：`GET /api/sandboxes/{id}/profile` 给出实测峰值与建议配额（`sandboxctl.py profile <id>` 直接看） |
| — | — | 1.8.8 新增事件 `sandbox_leftovers`：删沙箱成功但卷/网络被拒（还被快照/克隆助手挂着），按沙箱 id 去重，`names` 字段点名留下的资源；记录会被正常删除，这些残留跟着 `drift` 的无主卷一起清 |
| `SANDBOX_AUDIT_LIMIT` / `SANDBOX_AUDIT_JSONL_MAX_BYTES` | `20000` / `32 MiB` | sqlite 审计保留行数 / JSONL 滚动大小 |
| `SANDBOX_DISK_WARN_PERCENT` | `80` | 磁盘水位告警线 |
| `SANDBOX_IDLE_STOP` | `true` | 长时间无操作原地 `stop` |
| `SANDBOX_IDLE_SECONDS` / `SANDBOX_IDLE_CHECK` | `1800` / `60` | 空闲阈值与扫描间隔 |
| `SANDBOX_DRIFT_CHECK` | `300` | 每多少秒把数据库和 docker 对一次账，0 = 不查（见下） |
| `SANDBOX_DRIFT_AUTOREPAIR` | `false` | 发现漂移就自动修——**会删卷**，所以默认关 |

`/metrics` 里除了计数器和 gauge，还有一条自研的耗时直方图 `sandbox_manager_request_seconds`：0.005 到 30 秒共 12 个桶，外加 `_sum` / `_count`，标准的 `histogram_quantile(0.95, ...)` 直接能算。它的 `path` 标签只取路径的**固定形状**（`/api/sandboxes/:id/files`），沙箱 id 一律替换成 `:id`——否则每个沙箱都会长出一条新时间线，Prometheus 的基数会被拖爆。埋点用的桶阶梯是写死的，所以序列数只随端点数量增长，不随流量增长。

快照也有自己的三条 gauge：`sandbox_manager_snapshots_stored`、`_bytes`、`_without_digest`。最后一条是给 1.6.6 之前建的档用的——那些行没有 `sha256`，恢复时只能跳过校验；这个数不为 0 就说明该重新打一份了。三个数都来自一条 `SELECT COUNT/SUM` 聚合，不会因为快照多是去扫表。

漂移的三条 gauge（`sandbox_manager_drift_missing` / `_orphan_containers` / `_orphan_volumes`）读的是**上一次巡检的结果**，不在 scrape 里去扫全宿主的容器和卷——否则 Prometheus 每 15 秒抓一次就等于每 15 秒做一次全量 docker 查询。要看实时值就手动 `GET /api/maintenance/drift?fresh=true`。为什么需要它：数据库里的记录和 docker 里的容器是两份状态，有人在宿主上 `docker rm -f` 之后，控制台照样列出那个沙箱，但每次 exec 都 404，看起来像管理器的锅。

### 7.6 快照、录制与备份

| 变量 | 默认 | 说明 |
|---|---|---|
| `SANDBOX_SNAPSHOT_DIR` | `/data/snapshots` | 快照目录 |
| `SANDBOX_SNAPSHOT_VOLUME` | `sandbox-manager-snapshots` | 对应的命名卷（tar helper 必须挂同一个） |
| `SANDBOX_SNAPSHOT_TTL` | `2592000`（30 天） | 快照保留期，0 = 永久。到期时间可在控制台「维护 → 快照保留」或 `GET /api/maintenance/snapshots` 里逐条看到 |
| `SANDBOX_SNAPSHOT_MAX_BYTES` | `2147483648` | 单个快照上限，超了删档报错 |
| `SANDBOX_SNAPSHOT_ON_DELETE` | `false` | `true` = 销毁前自动打 `pre-delete-*` 快照 |
| `SANDBOX_RECORD_TERMINAL` | `true` | 每个浏览器终端落一个 asciinema `.cast` |
| `SANDBOX_RECORD_DIR` | `/data/recordings` | 录制目录 |
| `SANDBOX_RECORD_MAX_BYTES` | `16777216`（16 MB） | 单个录制超过此大小停止写入 |
| `SANDBOX_RECORD_TTL` / `SANDBOX_RECORD_KEEP` | `604800` / `200` | 录制保留期与份数上限，0 = 不限 |
| `SANDBOX_BACKUP_DIR` | `/data/backups` | 备份目录 |
| `SANDBOX_BACKUP_KEEP` | `7` | 保留份数 |
| `SANDBOX_BACKUP_INTERVAL` | `86400` | 自动备份间隔，0 关闭 |
| `SANDBOX_BACKUP_SHA256` | `true` | 备份旁生成 `.sha256`，支持重新校验 |
| `SANDBOX_BACKUP_MAX_BYTES` | `10737418240`（10 GiB） | 所有备份的总字节上限，超了先删最旧的；0 = 不限 |
| `SANDBOX_S3_BUCKET` / `SANDBOX_S3_PREFIX` / `SANDBOX_S3_REGION` / `SANDBOX_S3_ENDPOINT` / `SANDBOX_S3_ACCESS_KEY` / `SANDBOX_S3_SECRET_KEY` | 空 | 填了就把快照额外传 S3（MinIO / R2 用 endpoint）；本地档丢了会自动从 S3 回拉，删除快照会同步删远端对象 |

每个快照在 `snapshots.sha256` 里留一份自己的摘要（创建后按 1 MiB 块读一遍算出）。恢复或克隆前会重新算一次：对不上就 **409 拒绝覆盖**，本地那份坏档直接删掉，下次还能从 S3 干净地重拉一遍。早期建的快照没有摘要，行里是 `NULL`，恢复时跳过校验而不是判失败。控制台快照表里「摘要」列显示前 10 位，鼠标悬停看全文。

### 7.7 更新与反代

| 变量 | 默认 | 说明 |
|---|---|---|
| `SANDBOX_AUTO_UPDATE` | `false` | 定时比对 `:latest` 远端 digest，有新版就 pull |
| `SANDBOX_AUTO_UPDATE_RESTART` | `true` | 拉到新镜像后是否重启自身 |
| `SANDBOX_UPDATE_INTERVAL` | `900` | 检查间隔（秒，最短 60） |
| `SANDBOX_MANAGER_IMAGE` | `ghcr.io/.../sandbox-manager:latest` | 用于比对 digest 的自身镜像引用 |
| `SANDBOX_PORT_PROXY` | `true` | 开 `/p/{sandbox}/{port}/...` 反代 |
| `SANDBOX_PORT_PROXY_WS` | `true` | 反代透传 websocket |
| `SANDBOX_PORT_PROXY_RPM` | `0` | 每 沙箱+端口 每分钟请求预算 |
| `SANDBOX_PORT_PROXY_MAX_BODY` | `16777216`（16 MB） | 反代请求体上限，超了直接 413 |
| `SANDBOX_COMPOSE_PATH` | `/data/compose.rendered.yaml` | `GET /api/compose` 落盘位置 |
| `SANDBOX_KEEP_IMAGES` | `2` | `prune` 时每个 runtime 仓库保留的 tag 数 |
| `SANDBOX_TERMINAL_ENABLED` / `SANDBOX_TERMINAL_SHELL` | `true` / `/bin/bash` | 浏览器终端开关与 shell |
| `SANDBOX_TEMPLATES` | 空 | JSON 覆盖模板表 |

### 7.8 登录（可选）

| 变量 | 默认 | 说明 |
|---|---|---|
| `SANDBOX_OIDC_ENABLED` | `false` | 是否启用 OIDC 单点登录 |
| `SANDBOX_OIDC_ISSUER` / `SANDBOX_OIDC_CLIENT_ID` / `SANDBOX_OIDC_CLIENT_SECRET` | 空 | provider 参数 |
| `SANDBOX_OIDC_REDIRECT_URI` | `/api/oidc/callback` | 回调地址，必须与 provider 一致 |
| `SANDBOX_OIDC_GRANT_SCOPE` | `write` | 登录用户拿到的 scope |
| `SANDBOX_OIDC_ALLOWED_DOMAINS` | 空 | 允许的邮箱域，逗号分隔 |

### 7.9 多 key 与 scope

`SANDBOX_API_KEY` 是 **bootstrap admin**。其他 key 在控制台「密钥」或 API 签发，库里只存 `sha256` 哈希，明文只在签发那一刻出现：

```bash
curl -s -X POST $API/api/keys -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' -d '{"label":"ci","scope":"read"}'
# {"id":"...","key":"sbx_xxxxx","scope":"read",...}
```

| scope | 能做什么 |
|---|---|
| `read` | 列表、查看、下载文件、看统计/快照/日志 |
| `write` | 上面 + 建/删沙箱、exec、上传、续期、快照、终端、分享 |
| `admin` | 上面 + 签/吊销 key、SSH 私钥、审计、更新、TLS |

`DELETE /api/keys/{id}` 吊销。连续 10 次认证失败会被限流 60 秒。

---

### 7.10 快照异地存储（S3 / MinIO / R2）

想让快照在"服务器整台没了"之后还能用，就配这几行：

```ini
SANDBOX_S3_BUCKET=my-sandbox-snapshots
SANDBOX_S3_PREFIX=snapshots
SANDBOX_S3_REGION=us-east-1
# 非 AWS 的 S3 兼容存储填 endpoint，例如 MinIO
SANDBOX_S3_ENDPOINT=https://minio.example.com:9000
SANDBOX_S3_ACCESS_KEY=...
SANDBOX_S3_SECRET_KEY=...
```

行为（不用记别的）：

1. 每次打快照，先落地到 `/data/snapshots/<沙箱>/`，再上传到 `s3://bucket/prefix/<沙箱>/<文件>`，记录里存 `remote: s3://...`。
2. **回滚时本地档不在（比如换了机器）会自动按 `remote` 回拉**，拉到本地再解包；回拉失败才报 404，`detail` 里带远端地址。
3. 删快照会同时删远端对象（失败只记日志，不影响本地删除）。
4. 上传失败不影响快照本身，本地档照常可用，日志里有 `s3 upload failed`。
5. `GET /api/maintenance` 的 `snapshot_remote` 会显示是否启用、bucket、prefix。

MinIO 快速验证：

```bash
docker run -d --name minio -p 9000:9000 -p 9001:9001 \
  -e MINIO_ROOT_USER=minio -e MINIO_ROOT_PASSWORD=minio12345 \
  minio/minio server /data --console-address ":9001"
# 控制台 http://127.0.0.1:9001 建桶 my-sandbox-snapshots，再按上面填 .env
```

### 7.11 控制台指标采样

控制台的迷你曲线由 manager 自己采样，不引任何外部组件：

| 变量 | 默认 | 说明 |
|---|---|---|
| `SANDBOX_HISTORY_INTERVAL` | `20` | 采样间隔（秒）。0 = 完全关掉采样，`/api/metrics/history` 返回空表，曲线隐藏 |
| `SANDBOX_HISTORY_POINTS` | `720` | 环形缓冲保留的点数。720 × 20 秒 = 4 小时；调大只是多占几十 KB 内存 |
| `SANDBOX_HEALTH_INTERVAL` | `60` | 健康巡检间隔（秒）：每这么多秒 inspect **一台**最久没检查的运行中沙箱，结论存内存喂给卡片。0 = 关掉巡检，此时只有点开过弹窗的沙箱知道健康结论；与沙箱数量无关，10 台和 1 台都是一分钟一次 |

一个点里只有五类便宜数据：沙箱总数、运行数、排队任务数、运行任务数、manager 进程的 RSS 与 CPU 百分比、数据盘占用百分比。**不调 `docker stats`**——那玩意儿每个容器一次阻塞调用，采样本身就会把机器压忙。要看逐容器的 CPU/内存，点「监控」，那是按需拉的。

Windows 上没有 `/proc`，`rss_bytes` / `cpu_percent` 会是 `null`，曲线照样画（只是那两项空着）；manager 本身是跑在 Linux 容器里的，正常部署不会遇到。

## 8. API 快速上手

> 全量端点表（方法 / 路径 / scope / 参数 / 错误码）在 [docs/API.md](docs/API.md)。本节只走一遍最常用的流程。

所有 `/api/*` 需要 `Authorization: Bearer $KEY`（也接受 `X-API-Key` 头）。公开的只有 `/healthz`、`/readyz`、`/api/share/*`。

```bash
export API=http://127.0.0.1:55221
export KEY=<你的 key>
```

### 8.1 建 / 查 / 删

```bash
# 建一个 30 分钟、2 核 2G 的沙箱
curl -s -X POST $API/api/sandboxes \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"name":"demo","ttl_seconds":1800,"cpus":2,"memory":"2g"}' | jq .

# 列表 / 单个 / 宿主机总览
curl -s $API/api/sandboxes -H "Authorization: Bearer $KEY" | jq '.items | length'
curl -s $API/api/sandboxes/<id> -H "Authorization: Bearer $KEY" | jq .
curl -s $API/api/host -H "Authorization: Bearer $KEY" | jq .

# 销毁
curl -s -X DELETE $API/api/sandboxes/<id> -H "Authorization: Bearer $KEY"
```

### 8.2 执行命令

```bash
curl -s -X POST $API/api/sandboxes/<id>/exec \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"command":"cd /workspace && git clone https://github.com/x/y && ls","timeout":300}' | jq .
```

返回 `stdout` / `stderr` / `exit_code` / `truncated`。实现细节：`bash -lc` 执行、工作目录 `/workspace`、容器内 `timeout -k 5` 兜底（超时 `exit_code=124`）、输出各截断到 400 KB。

常驻服务请自己后台化，否则 exec 会一直等到超时：

```bash
nohup ./server > /tmp/server.log 2>&1 &
```

### 8.3 文件

```bash
# 上传
curl -s -X PUT "$API/api/sandboxes/<id>/files?path=src/main.py" \
  -H "Authorization: Bearer $KEY" --data-binary @./main.py

# 下载（支持断点续传 Range）
curl -s "$API/api/sandboxes/<id>/files?path=src/main.py" \
  -H "Authorization: Bearer $KEY" -o ./out.py

# 目录列表
curl -s "$API/api/sandboxes/<id>/files?path=/workspace&list=true" \
  -H "Authorization: Bearer $KEY" | jq .

# 新建目录（等价于 mkdir -p）
curl -s -X POST "$API/api/sandboxes/<id>/files/mkdir" \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"path":"notes/2026"}' | jq .

# 改名 / 移动（同一沙箱内，跨目录也可以）
curl -s -X POST "$API/api/sandboxes/<id>/files/rename" \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"path":"notes/2026","to":"notes/archive"}' | jq .

# 删除文件或整个目录（rm -rf；/workspace 与 /home/sandbox 根会被拒）
curl -s -X DELETE "$API/api/sandboxes/<id>/files?path=notes/archive" \
  -H "Authorization: Bearer $KEY" | jq .
```

路径只能落在 `/workspace` 或 `/home/sandbox`，带 `..` 穿越会被 400 拒绝；删除这两个挂载根本身也会 400。三个写操作需要 `write` 及以上 scope，`read` key 只有列表和下载权限。

路径检查不止比对字符串：真要动文件之前，管理器会让容器自己跑一次 `realpath`，把结果再和这两个根比一遍。所以在沙箱里造 `ln -s /etc /workspace/out` 拿不到 `/etc/shadow`，读写都会 400：

```bash
docker exec -u sandbox <容器> ln -s /etc /workspace/out
curl -s "$API/api/sandboxes/<id>/files?path=/workspace/out/shadow" -H "X-API-Key: $KEY"
# {"detail":"/workspace/out/shadow resolves to /etc/shadow, outside /workspace and /home/sandbox"}
```

镜像里连 `realpath` / `readlink` 都没有时，这一步会退化成字面路径（和以前一样），不会因为少个工具就把正常读写弄挂。

### 8.4 生命周期

```bash
# 续期 1 小时
curl -s -X POST $API/api/sandboxes/<id>/renew \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"ttl_seconds":3600}'

# 冻结 / 解冻
curl -s -X POST $API/api/sandboxes/<id>/freeze -H "Authorization: Bearer $KEY"
curl -s -X POST $API/api/sandboxes/<id>/thaw   -H "Authorization: Bearer $KEY"

# 轮换 SSH 私钥 / 再取一次私钥
curl -s -X POST $API/api/sandboxes/<id>/ssh -H "Authorization: Bearer $KEY"
curl -s $API/api/sandboxes/<id>/ssh-key -H "Authorization: Bearer $KEY"
```

### 8.5 快照与回滚（可异步）

```bash
# 同步打快照
curl -s -X POST $API/api/sandboxes/<id>/snapshots \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"label":"before-refactor"}'

# 异步：返回 202 + job_id，用 /api/jobs/{id} 轮询
curl -s -X POST "$API/api/sandboxes/<id>/snapshots?async=true" \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' -d '{"label":"bg"}'
curl -s $API/api/jobs/<job_id> -H "Authorization: Bearer $KEY" | jq .state

# 回滚（先停容器 → 清卷 → 解包 → 恢复原状态）
curl -s -X POST $API/api/sandboxes/<id>/restore \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"snapshot_id":"<snapshot id>"}'
```

同一个沙箱同时只允许一个快照/恢复，撞车返回 **409**。

### 8.5.1 克隆：从一个快照派生新沙箱

```bash
curl -s -X POST $API/api/sandboxes/<id>/clone \
  -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"snapshot_id":"<snapshot id>","name":"second-env","ttl_seconds":3600}' | jq '{id, name, ssh}'
```

返回体就是 `POST /api/sandboxes` 的那一份（含 `ssh.private_key`，只在这时给）。行为：

1. 新沙箱：新 id、新的两个卷、新的 SSH 端口和私钥，CPU / 内存 / 进程数 / 模板沿用源沙箱。
2. 卷里是快照那一刻的内容（`/workspace` + `/home/sandbox`）。
3. 源沙箱完全不动，也不要求它停着。
4. 快照不属于这个沙箱（或者快照 id 不存在）→ 404；快照属于别的沙箱 → **400**。
5. 沙箱自带私有网络（`SANDBOX_ISOLATED_NETWORK=true`）→ **400**，理由写在 `detail` 里：私有网络是按容器名建的，克隆就得再建一套网络和出口规则，这个不猜。
6. 解包失败会**回滚删掉**刚建的新沙箱，不会留下来一个空壳。
7. 克隆需要 `write` scope。

### 8.5.2 后台任务与撤回

```bash
# 看队列
curl -s $API/api/jobs -H "Authorization: Bearer $KEY" | jq '.items[] | {id,kind,state}'

# 队列的汇总（按状态计数 + 已完成任务的平均/中位耗时）
curl -s $API/api/jobs -H "Authorization: Bearer $KEY" | jq '.summary'

# 撤回一个还没开始跑的任务（queued → cancelled）
curl -s -X POST $API/api/jobs/<job_id>/cancel -H "Authorization: Bearer $KEY" | jq .state
```

`summary` 的形状固定：`{total, inflight, counts:{queued,running,done,failed,cancelled}, finished_avg_seconds, finished_median_seconds}`。`count` 仍然是「这次返回了几行」，老脚本不会被打断。已撤回的任务不计入耗时统计——它们根本没干活。

只有 `queued` 能撤。已经在跑的返回 **409**——写了一半的 tar 或解了一半的卷比多等几秒更糟。任务不存在 → 404。

**失败了不想再回忆参数，就重试它：**

```bash
# 按存档参数重排一次，返回 202 + 新的 job_id（老记录留着，两次尝试都看得到）
curl -s -X POST $API/api/jobs/<job_id>/retry -H "Authorization: Bearer $KEY" | jq .
```

能重试的只有已经结束（`done` / `failed` / `cancelled`）且带 `payload` 的任务；还在排队或正在跑 → 409，老任务没有存档参数 → 409。

**重启不会把排队的活儿扔掉。** 任务提交时参数（沙箱 id、标签、快照 id）按 JSON 写进 SQLite；管理器重启时，凡还停在 `queued` / `running` 且有参数的任务，会用同一个 `id` 重新排队一次，`attempts` 记 +1，面板上多一个紫色的「续跑」标。同一条连续撞两次重启就判毒、停在 `failed`，不会变成无限重启循环；没有参数的任务、或者 `kind` 已经没有处理函数的任务，直接标 `interrupted`，不假装还在跑。这条路径就是 `POST /api/update` 那种「升级即重启」时你正在打的快照能活下来的原因。

### 8.5.3 指标历史

```bash
curl -s "$API/api/metrics/history?points=60" -H "Authorization: Bearer $KEY" | jq '{interval, capacity, count, last: .items[-1]}'
```

`points` 取值 1–720（默认 120，超过 422）。每个点：`t` / `sandboxes` / `running` / `jobs_queued` / `jobs_running` / `rss_bytes` / `cpu_percent` / `data_used_percent`，拿不到的就是 `null`。响应里还有 `enabled`（配置开没开）、`running`（采样线程活不活）和 `capacity`（实际环大小）。`read` scope 即可。

`GET /api/maintenance` 的 `metric_history` 会给出同样的判断，多一个 `last_sample_at`：如果 `enabled` 是 true 但 `running` 是 false 且没有 `last_sample_at`，说明采样线程没起来（通常是容器刚重启、lifespan 还没跑完），重启一次 manager 即可。

### 8.6 分享链接

一个沙箱可以同时发好几条链接（一人一条、一张工单一条），各自独立撤销——撤掉张三那条，李四那条照常能用。

```bash
# 1) 发一条：只读、24 小时、带备注
curl -s -X POST "$API/api/sandboxes/<id>/share?ttl_seconds=86400&scope=read&label=for-alice" \
  -H "Authorization: Bearer $KEY" | jq .
# {"id":"1a2b3c4d","token":"...","hint":"Xy7pQ2mN","scope":"read","label":"for-alice",
#  "expires_at":1798065655,"url":"http://host:55221/s/...","scope_note":"read-only: ..."}

# 2) 看看发过哪些（永远不含 token 本身）
curl -s $API/api/sandboxes/<id>/shares -H "Authorization: Bearer $KEY" | jq .
# {"items":[{"id":"1a2b3c4d","hint":"Xy7pQ2mN","scope":"read","label":"for-alice",
#            "created_at":1798062055,"expires_at":1798065655,"revoked_at":null,
#            "created_by":"bootstrap","state":"active"}],
#  "active":1,"note":"tokens are stored hashed: a link can be revoked but not re-printed"}

# 3) 只撤这一条
curl -s -X DELETE $API/api/sandboxes/<id>/shares/1a2b3c4d -H "Authorization: Bearer $KEY"

# 4) 慌的时候：全撤（连 1.7.0 之前那条老的也一起）
curl -s -X DELETE $API/api/sandboxes/<id>/share -H "Authorization: Bearer $KEY"
```

要点：

- **库里只有哈希**（`sha256:` + `token_hint` 前 8 位），所以链接只在生成那一刻出现一次；关掉控制台的「分享」弹窗就再也拿不回来——弄丢就撤掉重发一条。这不是限制，是设计：数据库泄漏也不等于 shell 泄漏。
- `state` 只有三种：`active` / `expired` / `revoked`。撤销的行**不会删**，控制台里留着「谁在什么时候撤的」，30 天后由 GC 清掉。
- 过期返回 `410`，撤销返回 `404`（撤销后连「这个沙箱存在」都不告诉你），只读链接调 exec / 上传返回 `403`。
- 删沙箱会连带删掉它的所有链接，不会留下指向空物的凭证。
- 1.7.0 之前发的那一条仍然有效，在列表里显示为 `id: "legacy"`，可以单独撤销（`DELETE /api/sandboxes/<id>/shares/legacy`）。
- 命令行：`sbx share <id> --ttl 2h --scope read --label for-alice`、`sbx shares <id>`、`sbx unshare <id> --share <id>` / `--all`。

### 8.7 备份与维护

```bash
# 立刻备份数据库
curl -s -X POST $API/api/maintenance/backup -H "Authorization: Bearer $KEY" | jq .

# 整包（db + 录制 + 快照 + 审计 + TLS）
curl -s -X POST "$API/api/maintenance/backup?full=true" -H "Authorization: Bearer $KEY" | jq .

# 列表 / 校验 / 下载（下载响应头带 X-SHA256）
curl -s $API/api/maintenance/backups -H "Authorization: Bearer $KEY" | jq '.items[].name'
curl -s -X POST "$API/api/maintenance/backups/<name>/verify" -H "Authorization: Bearer $KEY" | jq .
curl -sJO "$API/api/maintenance/backups/<name>" -H "Authorization: Bearer $KEY"

# 审计哈希链校验（返回 ok / checked / broken_id / window / legacy_hash_rows）
curl -s $API/api/audit/verify -H "Authorization: Bearer $KEY" | jq .
# 只查最近 500 行（怀疑刚被人动过时够用，也不用把两万行全算一遍）
curl -s "$API/api/audit/verify?limit=500" -H "Authorization: Bearer $KEY" | jq .

# 磁盘水位 + 清理（支持 dry_run）
curl -s $API/api/maintenance -H "Authorization: Bearer $KEY" | jq .
curl -s -X POST $API/api/maintenance/prune -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' -d '{"images":true,"snapshots":true,"dry_run":true}' | jq .
```

### 8.8 常用错误码

| 码 | 含义 | 怎么办 |
|---|---|---|
| 401 | 没带 key 或 key 错 | 检查 `Authorization: Bearer` |
| 403 | scope 不够（比如 read 去 exec） | 换 `write` / `admin` key |
| 404 | 沙箱/快照/备份不存在 | 先 `GET /api/sandboxes` |
| 409 | 超并发上限 / 快照撞车 | 删旧沙箱或等前面的任务结束 |
| 413 | 上传超过上限 | 拆分或改大 `SANDBOX_MAX_TRANSFER_BYTES` |
| 422 | 参数不合法 | 看 `detail` |
| 429 | 触发限流或配额 | 看 `Retry-After`，或调大 RPM |
| 410 | 分享链接过期 | 重新生成 |
| 503 | `/readyz` 依赖未就绪 | 看 `docker compose logs` |

---

## 9. 命令行工具

仓库里有两套 CLI，都只需要 Python 3.8+。

### 9.1 `scripts/sandboxctl.py`（纯标准库）

```bash
export SANDBOX_MANAGER_URL=http://<host>:55221
export SANDBOX_API_KEY=<你的 key>

python3 scripts/sandboxctl.py create --name demo --ttl 3600
python3 scripts/sandboxctl.py list
python3 scripts/sandboxctl.py list --label owner=客户A
python3 scripts/sandboxctl.py label <id> --note "客户 A 的调试环境" --set owner=客户A --set env=debug
python3 scripts/sandboxctl.py label <id> --unset env
python3 scripts/sandboxctl.py exec <id> -- bash -lc "python3 -V"
python3 scripts/sandboxctl.py put <id> ./app.py app.py
python3 scripts/sandboxctl.py get <id> app.py ./back.py
python3 scripts/sandboxctl.py ssh <id>
python3 scripts/sandboxctl.py rm <id>

# 快照与清理（1.7.3 起，不依赖控制台）
python3 scripts/sandboxctl.py snapshot list                  # 每份的到期倒计时 + 是否已到期
python3 scripts/sandboxctl.py snapshot list --due            # 只看下一次清扫真会删的那些
python3 scripts/sandboxctl.py snapshot list --sandbox demo   # 按沙箱 id 或名字过滤
python3 scripts/sandboxctl.py snapshot create <id> --label before-upgrade --wait
python3 scripts/sandboxctl.py snapshot restore <id> <snap_id>
python3 scripts/sandboxctl.py snapshot rm <snap_id> --yes
python3 scripts/sandboxctl.py snapshot repair                 # 本地归档丢了但有远端的，拉回来
python3 scripts/sandboxctl.py snapshot repair --dry-run       # 只报数，不下载
python3 scripts/sandboxctl.py prune --snapshots --dry-run

# 分享链接（1.9.9 起，不依赖控制台）
python3 scripts/sandboxctl.py share <id>                                  # 24 小时的 exec 链接
python3 scripts/sandboxctl.py share <id> --read --ttl 3600 --label "给同事看日志"
python3 scripts/sandboxctl.py share <id> --list                           # 谁发过、还剩多久、撤销了没
python3 scripts/sandboxctl.py share <id> --revoke <share_id>              # 只废这一条
python3 scripts/sandboxctl.py share <id> --revoke-all --yes               # 这个沙箱的所有链接一次废掉
```

`snapshot list` 读的是保留计划（`GET /api/maintenance/snapshots`），所以表里的 `DUE` 和「到期」列就是**下一次清扫真会删**的那份，不是另算的一套；`marks` 列还会标 `unsigned`（没有 sha256）、`remote-only`（本地没了但对象存储有）、`LOST`（两边都没有）。

`snapshot create --wait` 用 `?async=true` 提交后台任务再轮询，打大卷时不会把连接吊死；`snapshot rm` 在非交互（管道/定时任务）里必须显式 `--yes`，否则直接以退出码 2 拒绝；`prune` 需要 admin key，`--dry-run` 只报数字不删东西。

`snapshot repair` 是「仅远端」「文件已丢失」那两行的对症动作：把本地缺失的归档从对象存储拉回来并校验 sha256，**不重启容器、不碰数据库**（行里本来就有 path/sha256/remote，缺的只是文件），所以可重复执行。无法挽回的行（没有远端副本、或拉回来校验不过）会原样列出原因并以**退出码 3** 结束——和「连不上管理端」的 1 区分开，定时任务可以据此决定要不要报警。

`share` 打印的 token **只出现一次**：服务端存的是哈希，链接没复制就只能重新发一条，不会「再显示一遍」。所以它把 URL 直接打在 stdout 第一行，方便 `$(...)` 抓走；`--json` 给出 `token`/`url`/`expires_at` 供脚本用。`--read` 只给「看信息 + 下文件」，不给 exec、不给上传；`--ttl 0` 是永不过期，命令会把这句话原样念出来（`a link without a deadline is a leaked shell`）。`--revoke-all` 只作用于**这一个沙箱**，同一个调用不会碰到别人的链接，非交互环境必须带 `--yes`，否则退出码 2。

`list` 的最后一列就是「标记」：标签写成 `k=v`，后面跟备注。`label` 会先把现有标签读回来再合并——`--set env=debug` 不会把 `owner` 抹掉，要删就用 `--unset env`。

### 9.2 `cli/sbx`（更短，需 `requests`）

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

### 9.3 SSH / scp / sftp

创建时返回的私钥会被 `sandboxctl` 存成 `~/.ssh/sandbox-<id>`（600）：

```bash
ssh -i ~/.ssh/sandbox-<id> -p <port> sandbox@<host>
scp -i ~/.ssh/sandbox-<id> -P <port> ./app.py sandbox@<host>:/workspace/
```

密钥丢了：`POST /api/sandboxes/{id}/ssh` 换一把。

---

## 10. 安全须知（必读）

### 10.1 三条红线

1. **别把 55221 裸奔在公网。** 拿到 API key 等于拿到宿主 root（manager 握着 docker.sock）。公网必须套 TLS 反代（Nginx / Caddy）+ IP 白名单，或直接开 `SANDBOX_TLS=true`。
2. **分享链接等于 shell。** 别往公开群发，用完就撤销。
3. **`SANDBOX_SECRET_KEY` 一定要备份。** 开了它之后私钥在库里是密文，密钥丢了这些沙箱的 SSH 私钥就再也读不出来（沙箱本身还能用 Web 终端/exec）。

### 10.2 已经帮你做掉的

| 项目 | 做法 |
|---|---|
| 文件不落宿主 | 不 bind mount，只挂两个命名卷，删沙箱时 `volume rm` |
| 权限 | `cap_drop=ALL` + 只回补 sshd 必需的 8 个 |
| 提权 | `no-new-privileges`，容器内是普通用户 `sandbox`(1000)，没有 sudo |
| 文件系统 | 只读 rootfs，只有 `/workspace` `/home/sandbox` 可写 |
| 资源 | `memory` + swap 上限、`cpus`、`pids_limit`、日志大小上限 |
| 逃逸 | 沙箱碰不到 docker.sock |
| 销毁 | 容器 force remove + 卷删除 + 网络删除 |
| 内网穿透 | `SANDBOX_HARDEN_EGRESS=true` 时，建沙箱前用一次性特权 helper 在 `INPUT` / `DOCKER-USER` / `raw.`+`mangle.PREROUTING` 插 DROP 规则（挡宿主、局域网、`169.254`、云元数据 `100.100.100.200`） |
| 私钥 | `SANDBOX_SECRET_KEY` 开了就 AES-GCM 加密落库 |
| 分享 token | 库里只存 `sha256:` 哈希 |
| 审计导出 | 只在 `fetchmany` 时持锁，慢客户端不会锁死数据库 |
| 上传 | 流式写入 4 MB 内存阈值外的临时文件，不再整包翻倍占内存 |
| CSRF | 带会话 Cookie 的写请求校验 `Origin` / `Sec-Fetch-Site`，跨站直接 403 |
| CSV | 导出时给 `= + - @` 开头的内容加 `'` 前缀，防公式注入 |
| 限流 | 滑窗用 `deque`，每来源 IP 只保留最近 60 秒的记录 |
| 端口反代凭据 | 转发前剥掉 `Authorization` / `X-API-Key`，并从 Cookie 里剔除 manager 自己的会话，沙箱里的代码拿不到宿主 key |
| 端口反代体积 | 请求体先落 spool 文件并卡上限，chunked 大包不会打爆 1g 内存 |
| 审计防篡改 | 每行带 `prev`/`hash` 串成哈希链，`GET /api/audit/verify` 可重算；库被外部改过会报 `broken_id` |
| 依赖 | CI 跑 `pip-audit`、Trivy（源码 + 构建出的镜像，CRITICAL 直接失败）并产出 SPDX SBOM |
| 依赖版本 | `requirements.lock` 带 hash，Docker 镜像按锁安装，重建结果可复现 |

不想让 manager 自己改 iptables，就设 `SANDBOX_HARDEN_EGRESS=false`，在宿主机手动跑：

```bash
sudo ./scripts/harden-egress.sh apply
sudo ./scripts/harden-egress.sh show
sudo ./scripts/harden-egress.sh remove
```

规则不持久，重启后要重跑（自动模式会在建沙箱时补）。

### 10.3 按需要加的

```ini
# 完全断网（装不了包）
SANDBOX_NETWORK_EXTERNAL=false

# 沙箱之间互相隔离（每个沙箱一个 network）
SANDBOX_ISOLATED_NETWORK=true

# 只要本机访问控制台
SANDBOX_MANAGER_BIND=127.0.0.1
```

---

## 11. 日常运维

> 升级、**回滚**、备份恢复演练、迁移、月检清单都在 [docs/OPERATIONS.md](docs/OPERATIONS.md)。

### 11.1 看状态

```bash
docker compose ps
docker compose logs -f manager
curl -s http://127.0.0.1:55221/readyz | jq .
curl -s -H "Authorization: Bearer $KEY" http://127.0.0.1:55221/api/maintenance | jq .

docker ps --filter "label=sandbox.managed=true"
docker volume ls --filter "label=sandbox.managed=true"
```

### 11.2 升级

控制台顶栏「更新」→ 比对 digest → 有新版才允许拉取并重启（约 35–45 秒，页面会短暂失连后自动恢复）。

命令行等价操作：

```bash
curl -s -X POST $API/api/update -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' -d '{"restart":true}'
curl -s $API/api/update -H "Authorization: Bearer $KEY" | jq .   # 只看不拉
```

判定依据是**镜像 digest**，不是 tag。回滚不会被识别（远端 digest 只前进），要回滚就把 tag 改成固定 revision 再重建。

### 11.3 备份与恢复

```bash
# 每天自动备份（默认），也可以手动
curl -s -X POST "$API/api/maintenance/backup?full=true" -H "Authorization: Bearer $KEY"

# 备份落在容器里的 /data/backups，取出来
docker cp sandbox-manager:/data/backups ./backups
```

恢复单库（会覆盖现有元数据，先停 manager）：

```bash
docker compose stop manager
docker cp ./backups/sandbox-20261202T000000Z.db \
  sandbox-manager:/data/sandbox.db
docker compose start manager
```

恢复整包：

```bash
tar -xzf bundle-xxxxxxxx.tar.gz -C restored/
# 里面是 sandbox.db / recordings/ / snapshots/ / audit.jsonl / tls/
```

### 11.4 磁盘不够了

1. 控制台「维护」看是哪一项占的（镜像层 / 卷 / 快照）。
2. 先试清理：`POST /api/maintenance/prune {"dry_run":true}`。
3. 确认后真清：`{"images":true,"snapshots":true,"dry_run":false}`。
4. 还不行就删掉不用的沙箱（卡片「销毁」），或缩短 `SANDBOX_SNAPSHOT_TTL` / 调小 `SANDBOX_KEEP_IMAGES`。

---

## 12. 故障排查

| 现象 | 最可能的原因 | 怎么办 |
|---|---|---|
| 浏览器打不开 55221 | 端口没映射 / 防火墙 / 容器没起 | `docker compose ps`、`ss -lntp \| grep 55221`、看云厂商安全组 |
| 打开页面一直转圈 | 浏览器缓存了旧 `app.js` | 强刷（Ctrl+F5）；`app.js?v=` 版本号会随构建变化 |
| 401 一直在转 | key 错或没填 | 重新粘 `.env` 里的 key；清 localStorage 后重进 |
| `pull` 报 401 / denied | GHCR 包还是 private | 见 3. 方式 A 的两种解法 |
| 建沙箱 500，日志里有 `permission denied /var/run/docker.sock` | manager 没有 docker.sock 权限 | 确认 compose 里挂了 `/var/run/docker.sock` |
| 建沙箱 500，提到 `harden` / `iptables` | 宿主没有 iptables 权限或已有冲突规则 | 临时设 `SANDBOX_HARDEN_EGRESS=false`，或手动跑 `scripts/harden-egress.sh` |
| 沙箱里 `curl` 宿主地址超时 | 出口加固生效（这是正常且想要的） | 要访问宿主就加白名单，不要关加固 |
| 沙箱里装不了包 | `SANDBOX_NETWORK_EXTERNAL=false` 或宿主机 DNS 问题 | 改回 `true`；`docker exec` 进沙箱看 `cat /etc/resolv.conf` |
| exec 一直超时 | 命令里起了常驻前台进程 | 后台化：`nohup ... >/tmp/x.log 2>&1 &` |
| `exec` 返回 `truncated: true` | 输出超过 400 KB | 让命令写到文件，再用文件接口下载 |
| 回滚快照 409 | 同一个沙箱正在快照/恢复 | 等 `/api/jobs` 里那个任务结束 |
| 快照不见了 | 超过 `SANDBOX_SNAPSHOT_TTL`（默认 30 天）被 GC 清掉 | 需要长期保留就设 0 或调大 |
| `verify` 报哈希不符 | 备份文件被改过/传坏了 | 换一份备份，或重新打一份 |
| 页面显示 `paused` 但已经解冻 | 极少见的缓存 | 刷新；1.5.1 起已修 |
| `readyz` 503 | docker 不可达 / 磁盘满 | `docker info`、`df -h`，看 `/api/logs` |
| 429 Too Many Requests | 限流（默认每 IP 1200/分钟） | 等 60 秒，或调大 `SANDBOX_IP_RPM` |
| 更新后版本没变 | 镜像还没构建完 / digest 没更新 | `GET /api/update` 看 `remote_digest`；CI 完成后重试 |
| 列表里有沙箱，`exec`/文件全 404 | 容器被人在外面删了（漂移） | `POST /api/maintenance/reconcile` 看一眼，确认后 `?repair=true`；见 `docs/OPERATIONS.md` 7.1 |

排障顺序建议：`/api/logs?tail=120`（manager 日志）→ `docker compose logs manager` → 容器日志 `GET /api/sandboxes/{id}/logs` → 最后才怀疑浏览器。

---

## 13. 常见问题 FAQ

**Q：沙箱删了数据还能找回吗？**
不能。卷是随容器一起删的。要留产物，销毁前打快照，或用文件接口下载。

**Q：TTL 到了但我在跑长任务怎么办？**
`POST renew` 续期，或建的时候 `ttl_seconds: 0`（永久，需要手动删）。空闲停机、冻结的时间不会扣 TTL。

**Q：能不能用 root？**
容器内是普通用户 `sandbox`，有免密 sudo 吗？没有。需要 root 的场景请换镜像，但那样会削弱隔离，不建议。

**Q：沙箱之间能互相访问吗？**
默认在同一个 `sandbox-net` 网络里，能。要隔离设 `SANDBOX_ISOLATED_NETWORK=true`。

**Q：能跑 docker in docker 吗？**
不能，也不建议。沙箱没有 docker.sock。

**Q：为什么 SSH 端口每次都不同？**
随机高位端口映射，删除沙箱即失效。想固定就在返回的 `ssh.port` 里看，或用 Web 终端。

**Q：分享给别人安全吗？**
只读分享只能执行命令和读写文件，删不掉也续不了期。但执行权限等于 shell，给谁要心里有数。

**Q：能放在 NAS / 小主机上跑吗？**
可以，1 核 2G 就够；注意 `SANDBOX_HARDEN_EGRESS` 在部分精简系统上可能因缺 iptables 失败，可先设 false。

**Q：支持 ARM（树莓派 / M 系列 Mac）吗？**
CI 同时构建 `linux/amd64` 和 `linux/arm64`，直接 pull 即可。

**Q：怎么换沙箱镜像？**
改 `SANDBOX_IMAGE`，或建沙箱时用 `template`。注意：老沙箱不会自动换镜像，要销毁重建。

**Q：manager 重启会丢沙箱吗？**
不会。元数据在 SQLite，重启后会对接已有容器，并回收无主容器/卷。后台任务里带存档参数的那些会自动接回来重跑一次（面板上标「续跑」）；没有参数、或者连续撞两次重启的会标 `interrupted`，那才需要手动重跑。

**Q：为什么 `curl` 宿主机地址不通？**
出口加固故意挡的（防沙箱摸宿主/内网/云元数据）。这是安全特性，不是 bug。

**Q：能多台服务器一起管吗？**
目前是单机。多机就每台部署一套，上层按沙箱 id 路由。

**Q：日志会不会把 key 打出来？**
不会。审计只记 actor 前缀、路径、状态、耗时、request id。

**Q：怎么对接 AI Agent？**
`examples/tools.json` 是现成的 function calling schema（create / exec / write / read / destroy），任何能发 HTTP 的 Agent 都能用。

---

## 14. 开发与测试

```bash
pip install --require-hashes -r requirements.lock   # 与镜像完全一致的依赖
pip install -r requirements-dev.txt
make test                      # 不需要 Docker 的端到端测试（进程内假引擎）
ruff check app tests           # 代码规范
python tests/test_path_guard.py  # 文件 API 的路径守卫（纯逻辑，无 docker）
python scripts/footprint.py    # 体积/内存实测（wheels、import、峰值 RSS）
```

依赖改动后要重新生成锁：`pip-compile --generate-hashes -o requirements.lock requirements.txt`（S3 额外包装在 `requirements-s3.lock`，默认镜像带 boto3，`docker build --build-arg MANAGER_WITH_S3=0` 可出精简版且不再支持 S3 快照）。

测试覆盖 403 项断言：鉴权与 scope、吊销即失效、分享 token 冒充 API key 被拒、创建参数加固（cap_drop / no-new-privileges / read_only / 限额 / 只挂两个卷）、exec 的 stdout/stderr/超时、上传下载与路径穿越（含容器内符号链接指向 `/etc` 被 400 拒）、文件新建/改名/删除（含拒绝删根）、分享发放/执行/撤销/过期、多链接并存与单独撤销、旧版单链接兼容、token 不落明文、只读分享不能 exec 也不能上传、TTL 回收、模板白名单、`/metrics`、stats、快照打点→改动→回滚、块备份轮转与哈希校验、限流、jobs 持久化与背压、任务续跑与重试、私钥加密、CSV 公式转义、上传拖尾与 Range、反代凭据剥离与体积上限、备份下载与容量上限、审计哈希链、按 key 用量聚合（含吊销后仍保留历史、未来时间窗为空、只读 key 403）、漂移自检与修复（摘要保留缺失沙箱的 id/名称）、告警按受害者集合去重、标签与备注过滤。

除主 e2e 之外还有两份专项用例：`tests/test_job_resume.py`（16 项，任务队列崩溃后续跑）、
`tests/test_path_guard.py`（20 项，文件 API 的路径守卫，纯逻辑、不需要 docker）。
风险账本与下一步计划分别记在 `docs/AUDIT.md` 和 `docs/ROADMAP.md`。

真机才暴露的问题（sshd 在只读 rootfs + 降权 cap 下能否起来、tmpfs 参数、真实隔离强度、浏览器终端手感）用：

```bash
make smoke
```

CI 在 `.github/workflows/build.yml`：push 到 `main` 先跑测试（ruff + pyright 提示 + pip-audit + 403 项 e2e + 16 项续跑 + 20 项路径守卫），再 buildx 出 `linux/amd64` + `linux/arm64` 两个镜像推 GHCR（`:latest`、`:短sha`、`:分支名`），最后对构建出的 manager / runtime 镜像跑一遍 Trivy 镜像扫描。也可以在 Actions 页手动 `workflow_dispatch`。

**发版流程（维护者）**：改 `app/` → 本地 `make test` → `git push` → 等 Actions 绿 → 服务器 `POST /api/update {"restart":true}` → `GET /api/info` 看 `version`。

---

## 15. 目录结构与已知限制

```text
sandbox-manager/
├── .github/workflows/build.yml   # CI：测试 + 双架构镜像
├── docker-compose.yml            # 拉 GHCR 镜像，控制台 55221
├── compose.dockge.yaml           # Dockge 用的等价 compose
├── Dockerfile.manager            # manager 镜像（基础镜像按 digest 固定）
├── .env.example
├── app/
│   ├── config.py                 # 全部开关走环境变量
│   ├── models.py                 # 请求/响应 schema
│   ├── store.py                  # SQLite（WAL、token 哈希、私钥加密、jobs 表）
│   ├── sandbox.py                # 建/exec/文件/分享/快照/GC/备份
│   ├── jobs.py                   # 线程池 + 持久化的后台任务
│   ├── auth.py                   # key、scope、限流、会话
│   ├── main.py                   # HTTP 路由、审计、指标、页面托管
│   └── static/                   # index.html + app.css + app.js + vendor/xterm
├── sandbox/                      # 沙箱镜像（debian 12 + 工具链）
│   ├── Dockerfile
│   ├── sshd_config
│   └── entrypoint.sh
├── scripts/
│   ├── sandboxctl.py             # CLI（纯标准库）
│   └── harden-egress.sh          # 宿主机出口加固
├── cli/sbx                       # 更短的 CLI
├── tests/
│   ├── fake_docker.py            # 进程内假 Docker
│   └── test_e2e.py               # 端到端断言
├── docker/entrypoint-manager.sh  # 可选 TLS 自检后起 uvicorn
└── examples/tools.json           # function calling schema
```

已知限制：

- exec 输出超过 `SANDBOX_MAX_OUTPUT_BYTES` 会截断，要全量走文件接口
- exec 靠容器内 `timeout` 兜底，常驻服务务必后台化
- 单机部署，不做多节点调度
- 卷不跨主机，删了就是真没了
- 备份和源在同一个 `/data` 卷，要异地灾备得自己把 `backups/` 拉走；快照已支持传到 S3/MinIO，且能自动回拉（见 7.10）
- 分享链接和控制台共用一个端口，跨公网必须套 TLS
- 自更新只认"变新"，不做回滚

---

## 附录 A：场景配方（可直接抄）

下面四段是真实用起来的写法，复制到终端就能跑。先设两个变量省事：

```bash
export API=http://127.0.0.1:55221
export KEY=<你的 SANDBOX_API_KEY>
```

### A.1 让 AI / 脚本"跑完即焚"

给 Agent 一个可以乱跑命令的地方，做完立刻销毁，机器上不留痕：

```bash
SID=$(curl -s -X POST $API/api/sandboxes -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' \
  -d '{"name":"agent-run","ttl_seconds":900,"memory":"1g"}' | jq -r .id)

curl -s -X POST $API/api/sandboxes/$SID/exec -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' \
  -d '{"command":"cd /workspace && git clone --depth 1 https://github.com/psf/requests.git && cd requests && python3 -m pytest -q","timeout":600}' \
  | jq '{exit_code, stdout: (.stdout[-800:]), stderr}'

curl -s -X DELETE $API/api/sandboxes/$SID -H "Authorization: Bearer $KEY"
```

要点：`ttl` 是保险绳（脚本挂了你忘了删，到点也会自己消失）；`timeout` 给足，默认只有 120 秒。

### A.2 并行跑 N 个任务（每个一个独立环境）

```bash
for i in $(seq 1 5); do
  sid=$(curl -s -X POST $API/api/sandboxes -H "Authorization: Bearer $KEY" \
    -H 'Content-Type: application/json' -d '{"ttl_seconds":600}' | jq -r .id)
  curl -s -X POST $API/api/sandboxes/$sid/exec -H "Authorization: Bearer $KEY" \
    -H 'Content-Type: application/json' \
    -d "{\"command\":\"python3 -c 'print(\"task $i ok\")'\"}" | jq -r .stdout &
done
wait
curl -s $API/api/sandboxes -H "Authorization: Bearer $KEY" | jq '.sandboxes | length'
```

并发上限是 `SANDBOX_MAX_TOTAL`（默认 20），到顶会返回 409，别指望能开 200 个。

### A.3 把沙箱里的服务临时给别人看

```bash
SID=$(curl -s -X POST $API/api/sandboxes -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' -d '{"ttl_seconds":3600}' | jq -r .id)

# 沙箱里起一个静态站点
curl -s -X POST $API/api/sandboxes/$SID/exec -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' \
  -d '{"command":"mkdir -p /workspace/site && echo \"<h1>hi</h1>\" > /workspace/site/index.html && cd /workspace/site && nohup python3 -m http.server 8099 >/tmp/http.log 2>&1 &"}'

# 自己能看：/p/<沙箱>/<端口>/（要带 key）
curl -s "$API/p/$SID/8099/" -H "Authorization: Bearer $KEY"

# 给别人看：发一个 2 小时有效的只读分享链接（不需要对方有 key）
curl -s -X POST "$API/api/sandboxes/$SID/share?scope=read&ttl_seconds=7200" \
  -H "Authorization: Bearer $APIKEY" | jq -r .url
```

链接长得像 `http://服务器:55221/s/<token>`。用完 `DELETE /api/sandboxes/$SID/share` 立刻全部失效（只想撤一条就 `DELETE /api/sandboxes/$SID/shares/<share-id>`）；不想留沙箱就整个销毁。

### A.4 在 GitHub Actions 里用

```yaml
- name: integration test in a throwaway box
  env:
    API: https://sandbox.example.com
    KEY: ${{ secrets.SANDBOX_API_KEY }}
  run: |
    set -e
    JSON='Content-Type: application/json'
    sid=$(curl -fsS -X POST "$API/api/sandboxes" -H "Authorization: Bearer $KEY" -H "$JSON" -d '{"ttl_seconds":1200,"cpus":2,"memory":"2g"}' | jq -r .id)
    trap 'curl -fsS -X DELETE "$API/api/sandboxes/$sid" -H "Authorization: Bearer $KEY" >/dev/null' EXIT
    curl -fsS -X POST "$API/api/sandboxes/$sid/exec" -H "Authorization: Bearer $KEY" -H "$JSON" -d '{"command":"make test","timeout":900}' | jq -e '.exit_code == 0' >/dev/null
```

`trap ... EXIT` 保证 job 挂了沙箱也删得掉。key 用 `write` scope 就够（建/删沙箱要 admin，那就给 admin，但别把 key 写进日志）。

### A.5 想保住进度？先打快照

```bash
curl -s -X POST $API/api/sandboxes/$SID/snapshots -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' -d '{"label":"before-upgrade"}'
# 改坏了就回滚（会重启容器，等 3 秒）
curl -s -X POST $API/api/sandboxes/$SID/restore -H "Authorization: Bearer $KEY" \
  -H 'Content-Type: application/json' -d '{"snapshot_id":"<上面返回的 id>"}'
```

快照只覆盖 `/workspace` 和 `/home/sandbox` 两个卷，系统里装的 apt 包**不会**被回滚。

---

## License

MIT
