# 安全与稳定性审计清单

这份清单是给维护者自己看的账本，不是宣传页。每一条都写清楚：**问题是什么、为什么现在这样、怎么复核**。
标「已修」的条目都带着回归用例，标「接受」的条目是权衡后决定不做，理由写在后面。

审计范围：`app/`（FastAPI 后端）、`app/static/`（原生前端）、`scripts/sandboxctl.py`、`tests/`、
`docker-compose.yml` / `compose.dockge.yaml` / `app/compose.template.yaml`。

最近一次审计：1.8.8（删沙箱的失败路径，见第 4 节 C-05；上一轮 1.8.7 清理路径，再上一轮 1.8.6 删 `docker` 依赖见第 8 节）。工作方式：逐文件读实现 + 对每条假设写一个能失败的用例，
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
| A-03 | 低 | 已修（1.7.0） | 分享链接一旦泄漏只能等过期，没法按链接撤销 |
| A-04 | 低 | 已确认安全 | `/api/usage` 按 `key_id` 聚合，`key_id` 不在哈希链覆盖范围内 |
| A-05 | 中 | 已确认安全 | 1.7.0 的 `shares` 表：只存哈希、撤销行保留 30 天、删沙箱级联删链接 |
| A-07 | 中 | 已加固（1.9.11） | 审计链的**自身盲区**：`prev`/`hash` 都是可写列，能改库的人把整条链重算一遍后 `audit_verify()` 照样 `ok`，「谁动过日志」无从证明。1.9.11 加本机锚点 `audit.anchor`（每 30 秒一行 `(id, hash)`，tmp+rename、0600，`off` 可关），`audit_verify()` 多返回 `anchor`，链被重算就 `mismatch`、库被换回旧备份就 `behind`。明确不做外部依赖（S3/etcd）：单机离线要能用，锚点与数据库必须分卷/分机备份才有效，这条写进 `docs/OPERATIONS.md` 4.4 |
| A-06 | 低 | 已确认安全 | `shares.label` 是自由文本，进表格一律 `textContent`，不进 URL 也不进日志模板 |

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

A-03 原本是设计取舍：老实现里分享链接是「单 token + 过期时间」，一个沙箱只能有一条，
撤 = 换，换了就把所有人挡在门外。1.7.0 改成一张 `shares` 表，一行一条链接：

- **只存哈希**：`token_hash = sha256(token)`，另存 `token_hint`（前 8 位）只为让两行能被人区分。
  代价是链接不可二次展示（控制台弹窗里明写了「关掉就取不回来」），收益是库泄漏 ≠ shell 泄漏。
- **撤销是写 `revoked_at`，不是删行**：`GET /api/sandboxes/{id}/shares` 因此能回答「谁在什么时候撤的」。
  行在 30 天后由 GC 清（`store.purge_share_links`），避免小表长期膨胀。
- **删沙箱级联删链接**（`store.delete` 里一条 `DELETE FROM shares WHERE sandbox_id = ?`），
  不留「指向已删沙箱的凭证」这种尴尬状态。
- **老链接不迁移**：1.7.0 之前那条还躺在 `sandboxes.share_token` 上，`find_by_share()` 先查新表、
  再回落到老列，列表里显示 `id: "legacy"`，可以单独撤。这样升级那一刻不会把正在用的链接打断。
- **一次查询的代价**：每次 `/api/share/*` 多一次 `token_hash` 唯一索引查找（SQLite，微秒级），
  换来的是可撤销。这条比「每次请求验签」更便宜。

A-05 的残余风险：能直接改库的人可以把某条 `revoked_at` 清空，让撤销失效。这与「能改库的人
能改一切」是同一类风险，本项目的信任边界是数据库文件本身（0600、在 `/data` 卷里），
所以评估为「已确认安全」，但写在这里，免得以后误以为撤销是密码学保证。

A-06：`label` 最长 64 字符，只做展示。写入路径是 `POST .../share?label=`（Pydantic 校验长度），
读取路径是控制台 `el("td", "", link.label)`，全程 `textContent`，没有拼进 HTML 或 URL。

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
| C-12 | 中 | 已修 | **审计日志的滚动是一条死路（1.6.x–1.9.9 一直在）**：`record_audit` 滚动时把 `audit.jsonl` 改名成 `.1`，但进程持有的追加句柄仍指向那个 inode，于是后续所有行继续写进 `.1`。后果是三重的：`audit.jsonl` 从磁盘消失（出事后按文档去 tail 的位置是空的）、下一次 `path.stat()` 直接 `OSError` 提前返回（滚动再也不触发）、`.1` 无限增长直到磁盘。实测 200 行 × 1 KB 上限：旧代码只剩一个 6.5 KB 的 `audit.jsonl.1`，没有 `audit.jsonl`。1.9.10 把「判断」和「改名」拆开：`_file_state()` 只回答 `rotate` / `reopen` / `keep`（`FileNotFoundError` 就是 `reopen`，文件被外部 logrotate 或人手删掉时进程自己重建，不用重启），`_rotate_files()` 只负责改名；顺序改成**先关句柄再改名**，改完立刻重开。先关不只是为了躲开 inode 跟随——Windows 上一个被别人打开的文件根本不能改名，所以先改名后关的写法在 Windows 上会把滚动变成永久失败（本机跑用例时被抓到，`WinError 32`），现在按预期保留 `.1`–`.4`、丢掉最旧的。附带修掉两处同源小问题：写失败时句柄只置 `None` 不关（fd 泄漏），以及告警节流表按 dedupe bucket 无限增长（漂移按受害者集合分桶，一次事故一行），现在超过 256 行才做过期清理；告警队列满时不再留下 30 分钟静默（桶会被还回去）。用例 `tests/test_notify.py` 22 条进 CI，其中滚动与「删文件后重建」两条在旧代码上分别于第 17 行与重建处直接失败 |
| C-13 | 低 | 已修 | **按沙箱记的内存表从不回收（1.6.x–1.9.11）**：`exec` 里 `cd` 之后要把工作目录记下来，`_cwd[sid]` 每个沙箱一条（值就是 shell 打回来的路径，最多 4 KB），而 `_teardown` 只做 `profile.forget` + 弹 `_snap_locks` + 失效状态缓存——`_cwd` 与健康缓存里的那条结论就这么留着，管理过多少台就留多少条。同一类问题还有镜像拉取节流表 `_pull_at` / `_pull_locks`：键是镜像 ref，每发一版就是一个新 tag，表只增不减。1.9.12 把「删掉一台沙箱」当成唯一一次确定性的回收点：新增 `_forget_sandbox(sid)` 统一弹 `_cwd` / `profile` / `health` / `_snap_locks`——**故意不动 `_terminals`**，终端的计数由自己的 socket 关闭时 pop，在这里清会让空闲扫描以为活着的 shell 没了；`_teardown` 顶部只留状态失效 + `_forget_sandbox`。拉取表加 `_PULL_TABLES_MAX = 64`，`_trim_pull_tables()` 在 `_pull_guard` 里丢最旧的溢出项，仍被持有的锁保留（不能把别人正在拉的那把丢掉）。用例 `tests/test_forget.py` 21 条进 CI，旧代码在「删完 `_cwd` 应为空」处直接 FAIL |
| C-14 | 低 | 已修 | **端口代理的限流表只增不减（1.6.x–1.9.12）**：`SANDBOX_PORT_PROXY_RPM > 0` 时`/p/{sid}/{port}/…` 按 `<sid>:<port>` 记一分钟命中，`_PROXY_HITS` 里的键从来没人删，而且这个模块收不到「沙箱被删」的通知——代理过多少对就留多少份时间戳列表。`auth.py` 的两张表早就加了 2048 上限，这里漏了。1.9.13 加 `_PROXY_HITS_MAX = 1024` 与 `_trim_proxy_hits()`（在 `_PROXY_LOCK` 内置顶调用）：先扔「最新命中已滑出一分钟窗口」的键，仍超限才按最久未用淘汰；被忘掉的键只意味着那一对重新拿到一整份额度，是故意选择的失败方向（宁可放过一次，不要无界增长）。稳态上限是 `MAX + 1`（触发扫描的这次请求在扫描之后才落自己的键）。`tests/test_proxy_budget.py` 进 CI |
| C-15 | 低 | 已修 | **锚点只活在文档里（1.9.11–1.9.13）**：链被整体重算过这件事，`/api/audit/verify` 与 `sandboxctl audit` 都能看出来，控制台却只有一个「哈希链」的绿字——于是最需要看见它的人（在网页上点校验的人）看不到。1.9.14 加 `GET /api/audit/anchor`（`Store.audit_anchor_state()`：一次 `open()` + 两次索引查询，**不遍历链**，避免开面板就重算 2 万行）与控制台一行结论：`match` 绿 / `mismatch` 红（锚点哈希在库里对不上，链很可能被整条重写）/ `behind` 琥珀（库比锚点旧，像恢复旧备份）/ `trimmed` 灰（保留策略删掉那行，正常）/ `missing` 琥珀 / `disabled` 灰，`title` 带文件路径与写入间隔，写盘失败次数一并显示。只读密钥请求被拒时打印「需要管理员权限」，不画绿点 |
| C-16 | 低 | 已修 | **绿色的「锚点一致」是个假绿（1.9.11–1.9.14）**：`state=match` 只证明「这个头当时确实存在过」，不证明「管理器还在继续写」。一块写满的盘、一个被冻住的进程，或者有人只是把 `audit.anchor` 设成了只读，都会让锚点停在三天前，而界面照样是绿的——等于把一条已经失效的证据画成健在。1.9.15 在 `audit_anchor_state()` 里加 `age`（秒）与 `stale`（`age > max(60, 2 × interval)`，容忍一次漏写，不轻易喊狼来了），控制台把 `match + stale` 画成琥珀 `锚点滞后` 并写明多久没更新、间隔多少、两种可能原因（写盘一直失败 / 进程被冻住）。`verify` 侧语义不动：链的结论还是链的 |
| C-17 | 中 | 已修 | **空闲巡检会砍掉正在干活的容器（1.6.x–1.9.15）**：`exec_command` 只在命令开始前写一次 `last_activity`，快照/恢复一次都不写，于是任何跑得比 `SANDBOX_IDLE_SECONDS` 长的事情——一个 40 分钟的构建、一次几 GB 的卷拷贝——在 `_idle_sweep` 眼里都是「没人碰」，容器被 `stop()` 掉，调用方拿到 exit 137 而日志里只有「stopped idle sandbox」。挂着的终端有 `_has_terminal` 保护，这条路径没有。1.9.16 加 `_busy_until`（按沙箱记**到期时间**，不是计数器——异常路径不回卷，靠到期自愈，不会把沙箱永久钉醒）：`exec_command` 进入时盖 `timeout + 15` 秒、结束前放行，快照/恢复在 `finally` 里放行（兜底 3600 秒），`_idle_sweep` 见到正在忙就跳过，`_forget_sandbox` 删沙箱即清。`tests/test_idle_busy.py` 28 条，含一条被门闩卡住的 exec 流：巡检跑过之后容器仍 running，exec 回来 exit_code=0 |
| C-18 | 中 | 已修 | **TTL 回收会把正在干活的沙箱连卷一起拆（1.6.x–1.9.17）**：`collect_garbage` 只看到 `expires_at` 过了，不知道这一刻有线程正从这台卷里拷快照或往还原：`_teardown` 里 `volume rm` 撞 409（helper 容器还挂着），按 C-05 的设计它不因此失败、卷留作 leftover、`store.delete` 照删行——于是这台沙箱从库里消失、卷留在盘上，`drift` 从此每次扫描都报一个孤儿，只能人工清。1.9.16 把「忙」记进了 `_busy_until`，但只接进了 `_idle_sweep`。1.9.18 让 `collect_garbage` 对忙的过期沙箱**推迟一个 GC 周期**（到期是契约，不延长寿命，只等手上这次调用结束），并打 `deferring expiry of <id>: a call is still running on it (Ns left)`；`_prune_snapshots` 同样跳过忙的沙箱的归档行（还原正在读那个 tar）。`tests/test_gc_busy.py` 19 条锁住「删 / 不删 / 不产生孤儿 / 到期标记失效 / 永久沙箱永不回收」 |
| C-19 | 低 | 已修 | **空闲巡检的成本随「活跃沙箱数」线性增长（1.6.x–1.9.19）**：`_idle_sweep` 里 `_has_ssh_session` 是容器内一次真实 `exec_run`（`sh -c 'cat /proc/net/tcp ...'`），却排在 `now - last_activity < IDLE_SECONDS` 这个纯内存比较**前面**。于是每一轮巡检都对每一台开了 SSH 端口的沙箱 fork 一个 shell，绝大多数结果只是「还年轻，别停」，探测白做。沙箱一多，巡检本身变成主机上最稳定的负载来源，与「体积与运行内存极简」背道而驰。1.9.20 把时钟判断提前，探测只对已经越过阈值的沙箱执行；提醒：挂着 SSH 会话的沙箱每轮仍会被探一次（这是它活着的唯一证据），数量少、代价可接受，若将来变多再考虑给探测结果一个几十秒的负缓存 |
| C-20 | 高 | 已修 | **自动修复会删掉正在创建的沙箱（1.6.x–1.9.20）**：`create` 先建卷、再建容器、`start()`，最后才 `store.insert`；孤儿清扫以 `store.list()` 为唯一真源，于是「有标签、没行」在它眼里就是垃圾，而创建过程中的容器与卷正好长这样。`DRIFT_AUTOREPAIR` 打开时 GC 循环会定期调 `drift(repair=True)`，一次两秒的创建就可能被撞上：容器被 `remove(force=True)`、两个卷被删，随后行照写——用户得到一张点开就 404 的卡，或者直接 500。1.9.21 用 `_creating` 认领集把这个窗口关掉：`create` 从建卷前认领、到 `store.insert` 之后（含异常路径）在 `finally` 里释放，两个清扫改用 `_live_ids()`（行 ∪ 认领）。`tests/test_create_race.py` 锁住「半成品不被删 / 认领会释放 / 真孤儿仍被删」 |
| C-01 | 中 | 已确认安全 | `reconcile` / `drift` 端点是同步 `def`，FastAPI 丢线程池，不阻塞事件循环 |
| C-02 | 中 | 已确认安全 | GC 循环里的漂移扫描走 `asyncio.to_thread` |
| C-03 | 低 | 已确认安全 | 审计导出是 `StreamingResponse`，逐行 yield，不攒 5 万行在内存 |
| C-04 | 低 | 接受 | 上传/下载单文件上限 `MAX_TRANSFER_BYTES`，超过 413 |
| C-07 | 低 | 接受 | 1.9.0 的「资源建议」弹窗只读：点一次拉一次 GET /api/sandboxes/{id}/profile，不写库、不改配置；建议值只填进新建表单，提交仍走原有校验与配额；1.9.1 的命令面板入口同样先读 `/profile` 再填，不自己推算数值；1.9.2 只增加派生展示（差值、还差几次采样），不新增请求、不写库、阈值由服务端下发 |
| C-08 | 低 | 已修 | 1.9.2 的差值行里「存活」读 `item.ttl`，而 `GET /api/sandboxes` 从不下发这个字段 → `NaN` → `!NaN` 为真 → 无论建议多少都显示「持平」，是对着空气给出的确定结论。1.9.3 改读 `ttl_remaining`，永久沙箱不显示该行，`fmtDelta` 加 `Number.isFinite` 闸门（缺数据就整行不出现）；同一处逻辑在 CLI 里同样按 `ttl_remaining` 输出，避免两边对同一个沙箱给出不同答案 |
| T-01 | 中 | 已补 | 控制台测试（`test_console_profile.py`）断言的是 `app.js` **源码里的字符串**，所以 1.9.2 读一个接口从不返回的 `item.ttl` 也能全绿——源码断言无法证明字段存在。1.9.4 新增 `tests/test_console_contract.py`：真建一台沙箱、读 `/api/sandboxes` 的真实 payload，把 `app.js` 里每个 `item.<field>` 逐一对一遍，并钉住「有 `ttl_remaining`、没有 `ttl`」；allow-list 只允许写有理由的例外，且例外必须仍被使用（第一版把 `note` 错列为例外，被这条自检抓到）。只改测试与 CI，运行时代码不变 |
| C-09 | 低 | 已修 | 1.9.0–1.9.4 的「资源建议」只讲峰值与配额，从不讲这台**现在**怎么样：容器内 sshd 已经死了，`status` 仍是 `running`，卡片与弹窗都是绿的，直到点开终端才失败。1.9.5 让 `/profile` 带回 `status`/`health`/`ttl_remaining`/`permanent`（点击时一次 inspect，不进轮询），弹窗据此显示「健康检查通过 / 失败（重建更划算，琥珀）/ 没配健康检查 / 已停止」；契约测试同步覆盖 `data.<field>`，字段再漂移会红 |
| C-11 | 低 | 已修 | 1.9.6 的缓存结论没认状态：`freeze` 之后沙箱是 `paused`，缓存里那条 `unhealthy` 还在，卡片就被画上一枚「健康检查失败」——对着一个明明已经暂停的容器报警。1.9.7 让 `lookup(sid, status)` 只在「条目是 running 时取的」且「当前状态也是 running」时返回结论，冻结的沙箱也不进巡检队列；结论不丢，只是不再冒充现在的状态。用例 `tests/test_health.py` 增到 37 条（冻结后列表 `health=None`、冻结的不被巡检、解冻后结论回来） |
| C-10 | 低 | 已修 | 1.9.5 的健康结论只在点开「建议」弹窗时才看得到，而卡片上明晃晃写着 `running`——一台 sshd 已经死掉的沙箱可以在列表里绿一整夜，只有点进终端才诈尸。1.9.6 把结论搬到卡片，但**不给列表轮询加 inspect**（列表 15 秒一次，逐容器 inspect 是 5–20 ms/台 × 台数 × 每分钟 4 次，纯浪费）：改为后台巡检，每 `SANDBOX_HEALTH_INTERVAL`（默认 60 秒）只 inspect 一台最久没检查的运行中沙箱，结论存内存（上限 512 条、删沙箱即丢），列表只做一次 dict 查询。修的过程中还抓到两处不一致：单台读取（`GET /api/sandboxes/{id}`）必须顺手刷新缓存，否则刚在弹窗里看到 `healthy`、回头列表还显示一分钟前的 `unhealthy`；`DELETE` 必须 `forget()`，否则重建同一 id 会继承旧结论。用例 `tests/test_health.py`（26 条：巡检成本、轮转顺序、cap、异常不冒泡、列表零成本、单台刷新、删除清理），CI 里跟在 `test_profile.py` 后面 |
| C-06 | 低 | 接受 | 1.8.9 的资源画像表常驻内存（上限 256 条 × 8 个数字 ≈ 50 KB），不落库、重启即空；`recommend()` 只读不写，不会因为建议而改动任何运行中的沙箱 |
| C-05 | 高 | 已修（1.8.8） | `DELETE` 曾经是「两个都失败才算失败」：容器强制删掉之后，卷/网络只要回一个非 404（409 表示还被快照/克隆助手挂着、500 表示 daemon 卡住），异常就冒出去变成 500，而 `store.delete` 在它后面 —— 于是**记录活过了自己的容器**：`drift` 永远报它，重试 `DELETE` 每次都撞同一个卷，只能改库 |

C-01 复核：`def maintenance_reconcile(...)` / `def maintenance_drift(...)` 都没有 `async`，
且内部直接调 `manager.drift()`（同步 docker 调用）。如果哪天有人把它们改成 `async def`
却忘了 `to_thread`，整个事件循环会被 docker 调用卡住——改这两个函数时必须一起看这条。

### C-05 删除沙箱必须一次成功（已修 1.8.8）

**问题**：`delete()` 的顺序是「预删快照（尽力）→ `_teardown` → `store.delete`」。
`_teardown` 里容器删除是 `try/except ENGINE_ERRORS`，但卷和网络两步只 `except NOT_FOUND_ERRORS`。
引擎回 `409 volume is in use` 的场景很常见，而且正好都在删除路径上：

- `SNAPSHOT_ON_DELETE=1` 时刚起的预删快照助手容器还在 `volumes_from` 这个卷；
- 崩过一轮的 `restore` / `clone`，助手容器变僵尸，卷一直「被引用」；
- 宿主 `docker.service` 重启中，`/volumes/{name}?force=1` 直接 500。

**后果不是 500 本身，而是顺序**：容器已经被 `force=True` 删掉，异常在 `store.delete` 之前抛出，
于是「库里有一行、宿主上没有容器」。这一行是毒药：

- `drift` 每次扫描都把它算成受害者，告警响个不停；
- 重试 `DELETE /api/sandboxes/{id}` 会走同一条路径撞同一个卷，永远失败；
- `GET /api/sandboxes` 里它还在，控制台点进去 exec/file 全 404。

**修复**：`_teardown` 改成「**保证不抛**、返回没删掉的资源名」，三个步骤（容器/卷/网络）
都只分「已不存在」「拒绝」两类，拒绝就记 `warning` + 收进 leftover；`delete()` 拿到 leftover 后
照常 `store.delete`，然后打一条 `sandbox deleted; host leftovers not cleaned yet: …` 并
`notify.alert("sandbox_leftovers", dedupe_key=sid, names=…)`。`_reconcile()`（启动对账）复用 `_teardown`，
同样不会因为一个卷删不掉而留下僵尸记录。

**为什么不「删不掉就不删记录」**：容器已经没了，记录的唯一作用就是让人误以为沙箱还在。
卷留在宿主上是**磁盘**问题，有 `drift` 的无主卷清单和 `sandbox_leftovers` 告警两条路能看到；
记录留着是**一致性**问题，除了改库没有别的路。两害相权，选前者。

**回归用例**：`tests/test_teardown.py`（29 checks，注入式假引擎，无 docker 依赖）。覆盖：
干净删除的调用顺序、卷 409 不中断且另一卷照删、网络 500、容器 409、`volumes.get` 超时、
leftover 精确点名（删成功的不报）、`NotFound` 不算 leftover、`_reconcile` 遇拒仍删记录、
`collect_garbage` 遇拒仍计数、告警只发一条且 `dedupe_key` 是沙箱 id、干净删除不发告警。
已接进 CI。**这套用例在 1.8.7 的 `sandbox.py` 上会红 10 条**（当时的实现直接抛 `Conflict`），
不是照新代码写的橡皮图章。

**真机复核**（有 docker 的机器）：

```bash
SID=$(curl -s -H "X-API-Key: $KEY" -H 'content-type: application/json'   -d '{"name":"deltest","ttl":600}' http://127.0.0.1:55221/api/sandboxes | python3 -c 'import json,sys;print(json.load(sys.stdin)["id"])')
# 造一个「卷被占用」的场面：拿一个容器挂着它的卷
docker run -d --name hold --volumes-from sbx-$SID busybox sleep 300
curl -s -o /dev/null -w '%{http_code}\n' -X DELETE -H "X-API-Key: $KEY" http://127.0.0.1:55221/api/sandboxes/$SID
# 期望 204，且 docker logs 里出现 "host leftovers not cleaned yet"
curl -s -H "X-API-Key: $KEY" http://127.0.0.1:55221/api/sandboxes | python3 -c 'import json,sys;print([s["id"] for s in json.load(sys.stdin)])'
# 期望列表里已经没有它
docker rm -f hold && docker volume ls -qf name=sbx-$SID   # 现在可以手工清掉
```

---

## 5. 配置与误操作

| 编号 | 严重度 | 状态 | 说明 |
| --- | --- | --- | --- |
| M-01 | 高 | 已确认安全 | compose 里 `SANDBOX_API_KEY` 缺失时 `${VAR:?}` 直接失败，不会静默起一个无 key 实例 |
| M-02 | 中 | 已修（本批文档） | 漂移自动修复会删卷，默认关闭且需要显式 `?repair=true` 或环境变量 |
| M-03 | 中 | 已确认安全 | 控制台的删除 / 修复都要过一次 `confirm()` |
| M-04 | 低 | 接受 | 改名只改记录，不改 docker 容器名 |
| M-05 | 高 | 已修（1.8.7） | `prune(images=true)` 的「过期运行时标签」只按时间排序，不认引用关系：`sandbox-runtime:latest` 一旦被更新构建压在后面，就会被当成过期标签 untag —— 运行中的容器活着，但**下一个建沙箱会找不到镜像**（要么去 pull，要么直接失败）。现在 `_protected_image_refs()` 把默认镜像、所有模板镜像、库里每个沙箱实际用的镜像都保护起来，且不受 `KEEP_IMAGES` 配额影响；用例 `tests/test_image_cleanup.py` 16 条 |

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

# 删沙箱的失败路径（不需要 docker）
SANDBOX_API_KEY=test-key python3 tests/test_teardown.py

# 三个静态检查（CI 同款）
ruff check app tests && python3 -m py_compile app/*.py && node --check app/static/app.js
```

## 8. 1.8.6 迁移审计：SDK 替我们兜过的那部分语义

1.8.0–1.8.5 的写法有个共同点：默认值还是 `sdk`，所以只要哪条调用在 `api` 档没说通，
线上跑的是 SDK，问题看不见。1.8.6 把默认翻成 `api`、并把 `docker` 包删掉之后，这些「一直存在、
一直被兜住」的差集才暴露出来。这一节的每一条都是**先看到现象、再定位到语义差、再补用例**。

| 编号 | 严重度 | 状态 | 说明 |
| --- | --- | --- | --- |
| D-01 | 高 | 已修（1.8.6） | 端口反代要 `network.connect(container)`，门面里没有 → `AttributeError`，而调用点只 `except NOT_FOUND_ERRORS`，等于把反代整条打挂 |
| D-02 | 高 | 已修（1.8.6） | `networks.list(names=[…])` 抛 501，而 `_ensure_shared_network()` 每个建沙箱的请求都会走它 |
| D-03 | 高 | 已修（1.8.6） | `volumes.list()` / `images.list()` / `networks.list()` 返回裸 dict，调用点读 `.attrs` / `.name` / `.remove()` → GC 与运行时清理直接崩 |
| D-04 | 中 | 已修（1.8.6） | `images.prune(filters=…)` 未迁移 → 维护页「清悬空镜像」501 |
| D-05 | 中 | 已修（1.8.6） | `filters` 查询参数语义差：docker 要 `{"key": ["value"]}`，我们原样 `json.dumps`，`{"dangling": true}` 与 `{"label": "a=b"}` 都会被 daemon 拒 |
| D-06 | 中 | 已修（1.8.6） | `log_config` 只认小写 `type/config` 键，docker-py 的 `LogConfig` 是大写 `Type/Config` → 容器的 `max-size`/`max-file` 其实一直没生效（1.8.3 引入，SDK 档掩盖） |
| D-07 | 低 | 接受 | pyright 剩 15 个类型告警（`oidc` 的 `float()` 入参、`notify` 的句柄可空、`PtySession.on_close` 赋值），都不是运行期缺陷，pyright 不在 CI 门禁里；1.8.5 基线是 18 errors + 6 warnings，现在是 15 + 1 |

**它们为什么能活八版**：`tests/fake_docker.py` 是照 SDK 的形状写的（`list()` 返回对象、`prune` 存在、
`connect` 存在），e2e 注入的是它，所以 e2e 一直在验证「SDK 语义」而不是「我们的客户端」。这不是 fake 写错了，
而是它**只能**验证到接口这一层；真语义只能靠 `tests/test_dockerapi.py` 那套真 UDS 契约用例，而它到 1.8.5
为止只覆盖了「我们主动迁移过的调用」。

**加固方式（已落地）**：契约用例按 `app/sandbox.py` 的**真实调用形状**补齐——`volumes.list(filters={"label": "…"})`
返回对象、`images.list(name=repo)` 走客户端匹配、`images.prune` 报 `SpaceReclaimed`、`networks.list(names=[…])`、
`networks.get(...).connect(id)`、以及 `exec_start(stream=True, demux=True)`（exec 路径用的正是这一组参数）。
现在契约 125 条，任何一条再被「简化」成返回裸 dict 都会红。

**复核方法**：`grep -rn "import docker" app tests scripts` 必须为空；`./.venv-nodeck/bin/python tests/test_dockerapi.py`
（一个没装 docker 的 venv）必须全绿；再对照 `/api/info` 的 `docker_client` 与 `version` 确认线上跑的是 1.8.6。
