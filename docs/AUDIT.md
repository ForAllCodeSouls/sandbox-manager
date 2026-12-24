# 安全与稳定性审计清单

这份清单是给维护者自己看的账本，不是宣传页。每一条都写清楚：**问题是什么、为什么现在这样、怎么复核**。
标「已修」的条目都带着回归用例，标「接受」的条目是权衡后决定不做，理由写在后面。

审计范围：`app/`（FastAPI 后端）、`app/static/`（原生前端）、`scripts/sandboxctl.py`、`tests/`、
`docker-compose.yml` / `compose.dockge.yaml` / `app/compose.template.yaml`。

最近一次审计：1.6.8（第十四批）。工作方式：逐文件读实现 + 对每条假设写一个能失败的用例，
而不是只看 lint 输出。

---

## 1. 路径与文件访问

| 编号 | 严重度 | 状态 | 说明 |
| --- | --- | --- | --- |
| P-01 | 高 | 已修（1.6.7） | 文件 API 只做字符串级校验，容器内符号链接可越界 |
| P-02 | 中 | 已确认安全 | 快照包解包不走 `extractall`，不存在 `../` 写入宿主 |
| P-03 | 低 | 已确认安全 | 备份下载文件名来自白名单目录枚举，不拼接用户输入 |
| P-04 | 低 | 接受 | `/workspace` 与 `/home/sandbox` 两个根之外一律 400 |

### P-01 容器内符号链接越界（已修）

**问题**：`SandboxManager._resolve()` 是纯字符串归一化——`normpath` 之后比对
`ALLOWED_ROOTS`（`/workspace`、`/home/sandbox`）。它看不见容器里的链接，于是：

```bash
# 任何有 write 权限的调用者（含分享链接的写权限档）可以在沙箱里造一个链接
ln -s /etc /workspace/out
# 然后让管理器的文件 API 去读它
curl -H "X-API-Key: $KEY" "http://host:55221/api/sandboxes/$SID/files?path=/workspace/out/shadow"
```

字符串检查通过（路径确实以 `/workspace/` 开头），`docker get_archive` 跟着链接走，
容器的 `/etc/shadow`、`/etc/environment`、以及镜像里任何被挂进来的东西都会被读出来；
写方向更糟：`put_archive` 会顺着链接把内容写到链外。

**单靠容器权限挡不住**：文件 API 以 `user="sandbox"` 跑，但链接目标不一定是 0600 的 root 文件，
而且写方向的破坏是「沙箱内任意位置可写」，本来就该被 API 自己的契约挡住。

**修复**：新增 `SandboxManager._live_path(container, full)`，在动文件之前让**容器自己**
用 `realpath -m` 归一化一次，再拿结果和 `ALLOWED_ROOTS` 比：

```python
# app/sandbox.py
script = (
    'p=$(realpath -m -- "$1" 2>/dev/null) || '
    'p=$(readlink -f -- "$1" 2>/dev/null) || p=""\n'
    '[ -n "$p" ] || p="$1"\n'
    'printf %s "$p"'
)
```

要点：

- 镜像里既没有 `realpath` 也没有 `readlink` 时，退化成字面路径——**和加这个守卫之前的行为一致**，
  不会因为工具缺失把正常文件操作弄挂。
- 引擎抛错（`APIError`/`DockerException`）也退化成字面路径，宁可少一层防护也不要 500。
- 返回非 `/` 开头、或退出码非 0，同样退化。
- 越界时报 `400`，错误信息里带上「解析到了哪里」，方便用户自己看出是哪个链接。

**代价**：每次读写多一次 `exec`（实测容器内 `realpath` 十几毫秒），
换来的是文件 API 的承诺变成真的。`read_file` / `read_file_range`（内部复用 `read_file`）/
`write_file` / `list_dir` 四个入口全部接入。

**回归用例**：`tests/test_path_guard.py`（20 checks，无 docker 依赖，桩容器返回构造好的输出），
覆盖：根内放行、`/etc/shadow` 拒绝、`/workspacex` 前缀兄弟拒绝、返回 `..` 拒绝、
空输出/非路径输出/引擎异常三种退化、两个根都可达。已接进 CI 的 `test` job。

**真机复核**（在有 docker 的机器上，把 `$SID` 换成真实沙箱）：

```bash
docker exec -u sandbox <容器名> ln -s /etc /workspace/out
curl -s -o /dev/null -w '%{http_code}\n' -H "X-API-Key: $KEY" \
  "http://127.0.0.1:55221/api/sandboxes/$SID/files?path=/workspace/out/shadow"
# 期望 400，body 里能看到 "resolves to /etc/shadow, outside /workspace and /home/sandbox"
docker exec -u sandbox <容器名> rm /workspace/out
```

### P-02 快照包解包（已确认安全）

`_tar_members()` / `_snapshot_name()` 只做「读成员名 → 映射到容器路径」的展示用途，
不落盘。恢复走容器内的 `tar -x`，作用域是卷本身；没有任何 `tarfile.extractall` 出现在
宿主机路径上（`grep -n extractall app/*.py` 为空）。快照包里的 `../` 成员只会被映射成
`None` 然后被忽略。

### P-03 备份下载（已确认安全）

`/api/maintenance/backups/{name}` 的 `name` 先过目录枚举白名单再拼路径，
不是直接 `open(dir + name)`。文件名由服务端生成（时间戳），用户改不了。

---

## 2. 鉴权、会话与分享链接

| 编号 | 严重度 | 状态 | 说明 |
| --- | --- | --- | --- |
| A-01 | 中 | 已确认安全 | 作用域是粗粒度三级，`write` 不隐含 `admin` |
| A-02 | 中 | 已确认安全 | 会话 cookie 是 HttpOnly + 12h TTL，退出即删 |
| A-03 | 低 | 开放 | 分享链接一旦泄漏只能等过期，没有按链接撤销 |
| A-04 | 低 | 已确认安全 | `/api/usage` 按 `key_id` 聚合，`key_id` 不在哈希链覆盖范围内 |

`scope_allows()` 用 rank 表（`read`=1、`write`=2、`admin`=3，未知作用域 rank 0 直接拒绝），
`PATCH /api/sandboxes/{sid}` 落在 `require_write`，删除 / 发 key / 升级落在 `require_admin`。
分享链接的 token 只走 `/api/share/*` 与 `/p/{id}/{port}/` 那一组依赖，**不能**用来调管理端点——
这条在 `tests/test_e2e.py` 里有对应用例（分享 token 打 `/api/keys` 期望 401/403）。

A-04 的具体内容：1.6.8 给审计表加了 `key_id` 列（每 key 用量面板按它分组），它**不参与哈希链**——
链的 9 个字段（`ts`/`actor`/`scope`/`ip`/`req`/`method`/`path`/`status`/`ms`）一个都没动，
所以 1.6.7 及更早的行照旧校验通过。代价是：能改库的人可以单独改 `key_id` 而不破坏链，
从而把用量记到别的 key 头上。评估为「低」的理由是 `actor`（key 的可读名字）仍然被链覆盖，
两个字段对不上就是一条肉眼可见的线索，而且用量面板只是账本，不是授权依据——它不参与任何
准入判断。复核：`GET /api/audit/verify` 仍 `ok`，且同一个 key 的 `actor` 与 `key_id` 在
`GET /api/audit?actor=` 里始终成对出现。

A-03 是设计取舍：分享链接当前是「签名 token + 过期时间」，无状态、不需要查库，
好处是重启不失联，坏处是不能单独撤销某一个。真要做撤销表，代价是每次分享请求多一次查询，
且要把 token 的 `jti` 纳入库；这不是当前阶段的瓶颈，记在 `docs/ROADMAP.md` 的 P2。

---

## 3. 注入与输出编码

| 编号 | 严重度 | 状态 | 说明 |
| --- | --- | --- | --- |
| I-01 | 中 | 已确认安全 | 审计 CSV 已做公式中和（`=`、`+`、`-`、`@`、`\t`、`\r` 前置 `'`） |
| I-02 | 中 | 已确认安全 | 前端一律 `textContent` / `value`，没有把接口数据塞进 `innerHTML` |
| I-03 | 低 | 已确认安全 | 日志 grep 是子串过滤，不是正则，不存在 ReDoS |

I-01 复核方式：`_safe()` 在 `csv.DictWriter.writerow` 之前逐字段过一遍，
`path` 完全可能以 `=` 开头（`/api/...` 不会，但 `actor` 标签是用户起的名字，可以叫 `=cmd|...`）。

---

## 4. 并发、阻塞与资源

| 编号 | 严重度 | 状态 | 说明 |
| --- | --- | --- | --- |
| C-01 | 中 | 已确认安全 | `reconcile` / `drift` 端点是同步 `def`，FastAPI 丢线程池，不阻塞事件循环 |
| C-02 | 中 | 已确认安全 | GC 循环里的漂移扫描走 `asyncio.to_thread` |
| C-03 | 低 | 已确认安全 | 审计导出是 `StreamingResponse`，逐行 yield，不攒 5 万行在内存 |
| C-04 | 低 | 接受 | 上传/下载单文件上限 `MAX_TRANSFER_BYTES`，超过 413 |

C-01 复核：`def maintenance_reconcile(...)` / `def maintenance_drift(...)` 都没有 `async`，
且内部直接调 `manager.drift()`（同步 docker 调用）。如果哪天有人把它们改成 `async def`
却忘了 `to_thread`，整个事件循环会被 docker 调用卡住——改这两个函数时必须一起看这条。

---

## 5. 配置与误操作

| 编号 | 严重度 | 状态 | 说明 |
| --- | --- | --- | --- |
| M-01 | 高 | 已确认安全 | compose 里 `SANDBOX_API_KEY` 缺失时 `${VAR:?}` 直接失败，不会静默起一个无 key 实例 |
| M-02 | 中 | 已修（本批文档） | 漂移自动修复会删卷，默认关闭且需要显式 `?repair=true` 或环境变量 |
| M-03 | 中 | 已确认安全 | 控制台的删除 / 修复都要过一次 `confirm()` |
| M-04 | 低 | 接受 | 改名只改记录，不改 docker 容器名 |

M-04：`PATCH /api/sandboxes/{sid}` 的 `name` 是**展示名**，docker 容器名保持创建时的
`sbx-<id>` 不变。理由：容器名被 `docker ps`、日志、卷名引用，改名的失败模式（重名、容器运行中）
远多于收益；对账按 `container_id` 走，改展示名不影响漂移判定。README 与控制台文案都按
「展示名」措辞。

---

## 6. 已知开放项（不修，但要知道）

1. **分享链接不可单独撤销**（A-03）——靠短 TTL 控制暴露面。
2. **审计哈希链只能发现篡改，不能阻止篡改**——本机 sqlite，拿到文件系统就能重写整条链。
3. **`read_file_range` 会先读整个文件再切片**——docker archive API 没有 offset；
   单文件上限兜底，超过就 413，不会把内存打爆。
4. **漂移自检不覆盖「容器在跑但内容被改」**——它比的是「记录 ↔ 容器 ↔ 卷」三方存在性，
   不是内容一致性；内容层面靠快照 `sha256`。

---

## 7. 复核这份清单的方法

```bash
# 路径守卫：不依赖 docker
SANDBOX_API_KEY=test-key python3 tests/test_path_guard.py

# 全量 e2e：需要 Linux（Windows 上建软链会 OSError 1314）
SANDBOX_API_KEY=test-key python3 tests/test_e2e.py

# 任务队列续跑
SANDBOX_API_KEY=test-key python3 tests/test_job_resume.py

# 三个静态检查（CI 同款）
ruff check app tests && python3 -m py_compile app/*.py && node --check app/static/app.js
```
