# 路线图

优先级只有三档，成本按「一个人、本地改、跑通 e2e」估：

- **P0**：现在就在伤人或随时会伤人，做完之前不谈新功能。
- **P1**：明显提升日常使用，风险可控。
- **P2**：创新 / 探索，收益不确定，先想清楚再动手。

成本口径：**S** ≤ 半天，**M** 1–2 天，**L** 3 天以上（含文档与用例）。

最后更新：1.9.47（从「这把 key 调了多少」一步到「它都调了什么」：用量表的密钥名与密钥管理行的「记录」都成了门，落进审计时 `actor` 已填好、状态清空、时间窗口回「全部时间」（否则早上用过的 key 看着像没调用过）；不是新接口——审计的 `actor` 本来就是 key 的 label，用量表也按 label 显示，`tests/test_key_trail.py` 12 条钉住这条约定并确认 `actor=nb` 不命中 `nb-trail`，`test_console_profile` 197→203，`?v=228`）；1.9.46（审计的`状态`列也成了筛选项：下拉只有 2xx/4xx/5xx，而服务端一直收得下具体码（`status_bounds()` 的 404..404），于是点芯片只看这个码、再点放掉，选中的码作为临时选项钉进下拉（`只看 404`），手选区间时自动撤掉；`tests/test_audit_code.py` 18 条进 CI，`test_console_profile` 193→197，`?v=227`）；1.9.45（任务行也自己说它属于哪台沙箱：`payload.sid` 原来是拿本标签页的列表比对的，于是刚用 CLI 建的沙箱在自己任务上写「（已删）」、刚删的沙箱还留着门；现在 `/api/jobs`、`/api/jobs/{id}` 返回前从数据库挂 `sandbox: {id, name}`，`null` 才真没了，`tests/test_job_sandbox.py` 进 CI，`test_console_profile` 189→193，`?v=226`）；1.9.44（审计行自己带上它点名的沙箱：后端按路径里的 id 查库，`sandbox: {id, name}` 随行下发，`null` 表示已删；前端列表有就以列表为准、没有就用行上的答案——此前「刚用 CLI 建的沙箱」没有门、「刚删的沙箱」还留着门。`tests/test_audit_sandbox.py` 14 条进 CI，`test_console_profile` 186→189，`?v=225`）；1.9.43（审计里的动词也成了门：点 `GET`/`PUT`/`POST` 只看这个动词、再点放掉，复用 1.9.42 的 `aria-pressed` + 青色实下划线，且能与操作人筛选叠加；同时修掉 `/api/audit/export?format=csv` 丢掉 `req` 筛选的真 bug——`audit_range`/`audit_iter` 收敛到同一个 `_audit_filter()`，三份 WHERE 变一份，`tests/test_audit_filter.py` 17 条进 CI，`test_console_profile` 182→186，`?v=224`）；1.9.42（审计行里的操作人变成可点的筛选入口：点一下只看这个 key，再点一下放掉，正生效时链接转青色并 `aria-pressed="true"`，配一条 toast；`test_console_profile` 178→182，`?v=223`）；1.9.41（审计里点一条 `/api/sandboxes/<id>/...` 的路径能直接进那台沙箱：路径前带上沙箱名，点名字先关审计、再开目录；沙箱已删的行不给门，路径照旧可读。`test_console_profile` 174→178，`?v=222`）；1.9.40（任务行带上它属于哪个沙箱，点名字直接进那个沙箱的目录面板；沙箱已删的标「（已删）」并给黄色提示，不开空面板。名字是种类下面的一行注解，不是第六列——手机上的任务表仍是五格 grid。`test_console_profile` 170→174，`?v=221`）；1.9.39（快捷键与帮助同源：`SHORTCUTS` 一张表同时喂 keydown 和帮助弹窗，补上漏掉的 `f`；分享链接不再响应 `j/u/y/n`、命令面板也过滤掉 admin 条目；`Esc` 改成关最上面那层（原来关的是文档顺序第一个）；空查询的命令面板从 9 条放开为完整索引。`test_console_profile` 161→170，`?v=220`）；1.9.38（320px 也是手机：`.grid` 的 `minmax(330px,1fr)` 让整页比屏幕宽 30px；顶栏只在 ≤720 换行，768 平板下「新建沙箱」出屏幕 184px（按钮改为一个 `tb-actions` 组整体换行）；API Key 表 320 下「吊销」出弹窗，且它是最后一个还在用 `toLocaleString()` 的时间格。顺带：手机首屏统计卡竖排 370px→一行 68px，小链接点击高度 28px，弹窗标题不再断字。`test_console_profile` 154→159，`?v=219`）；1.9.37（被切掉的文字看不全：错误/路径/备注只有 hover 才能看全，而手机没有 hover。新增只读弹窗 `askRead()`（等宽 `pre.readbox`、复制全文、Esc 关闭、焦点回归）+ `clip()` 在词边界截断 + `longText()` 统一「带省略号还是带全文按钮」；三处接入（任务错误、审计路径、卡片备注两行 clamp）。同时把任务表/审计表在 ≤640px 改成标签+值堆叠（原先列被压成一个汉字、`全文`/`重试` 和路径都在屏幕外）。`test_console_profile` 143→154，`?v=218`）；1.9.36（时间戳只写几点：审计/任务/按 key 汇总共用 `clockTime()`，而审计的时间窗最长 7 天，昨天和今天读起来一样。新增 `whenText()` 按新旧降精度（今天带秒、昨天、月-日、跨年只留日期），tooltip 带完整时间戳 + 相对时间；删掉只认 KB 的 `kbLabel()`，导出改走 `fmtBytes()`（1400 KB → 1.3 MB）。`test_console_profile` 138→143，`?v=217`）；1.9.35（两处悄悄截断：任务列表 `.slice(0, 40)`、第 41 条起在界面上不存在；审计面板翻不到更早，且「导出 CSV」复用同一条查询被页大小截断。一个自研 `pagerBar()` 管两张表（共 N 条 · 第 x / y 页 + 20/40/100 + 上/下页 + 跳页，最小档 20 做门槛所以选 100 也不会把控件选没），后端 `/api/audit` 加 `offset` 与 `total`（`_audit_filter()` 让 tail 与 count 共用一条 WHERE），导出只带筛选、不带页；`tests/test_audit_page.py` 19 条进 CI，`test_console_profile` 126→138，`?v=216`）；1.9.34（`留空则清除` 原来清不掉：输入弹窗拿 `null` 同时表示「取消」与「空」，「备注」「标签」两处清空后点确定被当成取消。新增 `allowEmpty`（Enter/确定回 `""`，其余路径仍回 `null`），`test_console_profile` 122→126，`?v=215`）；1.9.33（卡片动作跟上 1.9.32 的规矩：`冻结`/`解冻`、`续 1h`、`销毁` 都走 `withBusy()`，`销毁` 的确认框挪进按住区间（原来开在 disable 之前，双击＝两个框 + 一条 404），`test_console_profile` 119→122，`?v=214`）；1.9.32（一个按钮同一时刻只干一件事：维护面板十颗按钮与快照表「删除」统一走 `withBusy()`，按住期间 `data-busy` 挡重复点击、`aria-busy` + progress 光标说明在干活、文案换成「清理中…」这类，`finally` 连原来的 disabled 状态一起还原，确认弹窗也在按住区间内（连点只弹一次框）；`test_console_profile` 115→119，`?v=213`）；1.9.31（慢的接口要说自己在读：八处异步加载统一 `beginLoad()` + loading 卡（实线边、灰字、旋转小环，`prefers-reduced-motion` 下停转），且只在容器为空时出现——刷新/修复后重读不再清空已有内容、不再闪白屏；`test_console_profile` 112→115，`?v=212`）；1.9.30（空态与报错统一：十五处内联 `hint` 空态收敛成 `emptyBox()` / `failedBox()`，容器本来就是 `div.stat-table`（最初误判成 `<table>`，方案作废）；提示条按时长分级 6 / 4.2 / 2.6 秒、长文案可滚动、补上 `.toast.warn` 琥珀；漂移修复那枚原生 `confirm()` 换成站内确认弹窗，`test_console_profile` 105→112，`?v=211`）；1.9.29（建沙箱的一两秒不再算漂移：`drift()` 的读也按「行 ∪ `_creating` 认领集」判断归属，正常创建不会再回成 1 个无主容器 + 2 个无主卷、也不会再触发漂移告警；认领撤掉后照常报，不藏真孤儿。`tests/test_drift_creating.py` 11 条进 CI）；1.9.28（一个容器抽风不该让自检瞎掉：`drift()` 的逐条 `get` 不再让单个 `ENGINE_ERRORS` 掀掉整份读，改计 `unread` 并让它同时出现在报告、摘要、`/metrics` 与控制台行；顺带把 `_seed_drift` 与 `drift()` 两份 15 键摘要字面量收敛成单一 `_drift_summary()`。`tests/test_drift_partial.py` 16 条进 CI，`test_console_profile` 103→105）；1.9.27（关掉自动巡检不该报警：`SANDBOX_DRIFT_CHECK=0` 时接口给 `check_seconds: null` 而不是 `0`——面板不再写「每 0 分钟自动扫一次」，也不再拿 5 分钟尺子把一份没人刷新的旧读数染成琥珀「巡检可能卡住了」，关闭时明说「自动巡检已关闭」；顺带补上 `docs/OPERATIONS.md` 里 `repaired` 的旧口径。`test_drift_freshness` 9→13、`test_console_profile` 101→103）；1.9.26（摘要带年龄：控制台行尾「· N 分钟前」、超过 2 个巡检周期转琥珀「巡检可能卡住了」，`age_seconds` 进 `/api/maintenance`、`/api/maintenance/drift` 与 `/metrics` 的 `sandbox_manager_drift_age_seconds`，无读数时不输出该指标、时钟超前取 0；新增 `tests/test_drift_freshness.py` 9 条进 CI）；1.9.25（启动那趟自检不再白跑：`startup()` 的结果写成首份摘要并标 `origin: "startup"`，重启后维护面板立刻有内容而不是「还没扫过」，删掉的记录连名字一起上报；`test_drift_detail` 31→41、`test_console_profile` 94→97）；1.9.24（`repaired` 不再等于「修好了」：三处清扫/核对把没干成的活记进 `repair_detail.skipped` 并给出 `repair_incomplete`，控制台改说「没修全 / 修了一半」；顺便修掉 1.9.23 遗留的「修复成功后主表仍显示漂移」，`test_drift_detail` 19→31、`test_console_profile` 90→94）；1.9.23（修复结果落到界面：控制台把 `repair_detail` 逐个念出来，自动修复后主表显示「刚修复：…」，`/api/maintenance` 摘要带 `repaired`/`repair_detail`）；1.9.22（修复要能说出删了什么：`drift(repair=True)` 三步共用一份存活快照，报告新增 `repair_detail` 逐个列出删掉的行 / 容器 / 卷，`tests/test_drift_detail.py` 18 条）；1.9.21（建沙箱不再可能被自动修复删掉：`create` 在建卷前认领 `_creating`、`finally` 释放，两个孤儿清扫只看「有行或正在建」，`tests/test_create_race.py` 把创建卡在窗口里验证）；1.9.20（巡检不再为「显然不该停」的沙箱付一次 exec：`_idle_sweep` 把空闲时长判断提到 SSH 探测之前，探测只留给已越过阈值的沙箱，`test_idle_busy` 48 条）；1.9.19（把「忙」说清楚：`busy_kind` + `busy_since` 两枚只给界面的字段，卡片满 30 秒补时长、悬停说明任务类型，`test_idle_busy` 19 条、`console_contract` 20 条、`console_profile` 83 条）；1.9.17（`busy` 进列表 + 灰色「执行中」芯片：把 1.9.16 的「巡检绕开忙碌沙箱」变成看得见的事，`?v=202`）；1.9.16（空闲巡检不再砍正在干活的容器：`exec` 盖到期时间、快照/恢复 `finally` 放行、`_idle_sweep` 跳过忙碌沙箱，`tests/test_idle_busy.py` 28 条）；1.9.15（锚点的假绿：`match` 不等于还在写，新增 `age`/`stale` 与琥珀 `锚点滞后`；1.9.14（审计锚点进控制台：新 `GET /api/audit/anchor` 不重算链，面板一行六态结论；1.9.13（端口代理限流表只增不减，加 1024 上限与两段式清扫；1.9.12（按沙箱记的内存表从不回收：`_cwd` 与健康结论删完还在、镜像拉取节流表按 ref 只增不减，`_teardown` 改成单一回收点 `_forget_sandbox` + 拉取表 64 条上限；1.9.11（审计本机锚点：链被整体重算也能看出，`sandboxctl.py audit` 退出码可脚本化；1.9.10 的审计 JSONL 滚动死路：滚动后句柄跟随 inode，`audit.jsonl` 消失且再不滚动；告警节流表无界增长；版本锚点测试子串误判；1.9.9 的 CLI `share`；1.9.8 的 FOOTPRINT 重测。往回：1.9.7（健康结论认状态：冻结/暂停的沙箱不再显示过期 chip；1.9.6（健康结论推到卡片：内存缓存 + 每分钟只 inspect 一台，列表白拿；控制台只对 unhealthy 出 chip，CLI list 同步；1.9.5（建议弹窗显示容器健康检查结论 + 契约测试扩到 /profile；1.9.4（控制台/接口字段契约测试接进 CI，只动测试不改运行时；1.9.3（`sandboxctl profile` 补 `now`/`suggested`/`delta` 三行；修掉控制台存活差值读错字段导致永远「持平」的假结论 + `fmtDelta` 拒绝 NaN；1.9.2 建议弹窗补差值行与「还差几次采样」；1.9.1 命令面板「按建议重建」，与卡片共用一条填充路径；1.9.0 卡片「建议」+ 一键带入新建框；1.8.9 资源画像后端；1.8.8 删沙箱失败路径；1.8.7 清理路径）。

---

## P0 紧急修复

当前没有未修的高危项。1.6.7 关掉了唯一一条高危：

| 项 | 说明 | 成本 | 状态 |
| --- | --- | --- | --- |
| 文件 API 符号链接越界 | 容器内 `ln -s /etc /workspace/out` 可读容器任意文件、可越界写。已加容器内 `realpath` 守卫 + 20 checks 单测 + e2e 用例 | S | 已修（1.6.7） |
| `prune` 会 untag 正在用的镜像 | 「过期运行时标签」只按时间排序，`sandbox-runtime:latest` 被新构建压在后面时会被删掉标签：老容器活着，**新沙箱建不出来**。1.8.7 起默认镜像 / 模板镜像 / 任意沙箱正在用的 ref 全部受保护，且不占 `KEEP_IMAGES` 配额 | S | 已修（1.8.7） |

**上线提醒**：`156.233.226.94:55221` 还停在 1.6.4，1.6.5→1.8.9 全部改动（含这条安全修复）
都只落在 main 上，没有真正跑到那台机器。判定上线唯一依据是 `GET /api/info` 的 `version`。
没上线之前，P0 这条在线上仍然是敞开的。

```bash
# 主机侧（路径按你的 stack 目录来）
cd /opt/stacks/sandbox-manager
docker compose pull && docker compose up -d
curl -s http://127.0.0.1:55221/api/info -H "X-API-Key: $KEY" | head -c 200
```

---

## P1 功能增强

| 项 | 用途 | 收益 | 成本 | 风险 |
| --- | --- | --- | --- | --- |
| P1-1 每把 key 的用量面板 | 按 key 聚合请求数、错误数、平均/最慢耗时、按天曲线 | 多人共用一套部署时，能回答「谁在烧资源」；配额谈判有据 | M | **已完成（1.6.8）**：`GET /api/usage` + 审计弹窗「按 key 汇总」页签。分位（p95）没做，见下方说明 |
| P1-2 分享链接单独撤销 | 一张 `shares` 表，一行一条链接，`revoked_at` 做撤销 | 泄漏时只废那一条，不用等 TTL，也不打断别人的链接 | S–M | 低：多一次查询；要处理「旧 token 无 jti」的兼容 | **已完成（1.7.0）**：`POST /share` 改为追加、`GET /shares`、`DELETE /shares/{id}`、`DELETE /share` 全撤；旧链接按 `legacy` 兼容 |
| P1-3 漂移告警落到具体沙箱 | 告警里带 `missing_ids` / `missing_names` / 无主容器名 / 无主卷名（各最多 5 条），摘要也存 10 条样本 | 半夜收到告警能直接知道是谁没了，不用再开控制台点一次自检 | S | 低 | **已完成（1.7.0）**：告警按「这一批受害者」去重，新受害者立刻再发一条 |
| P1-4 控制台文件浏览器 | 现有的只有「读一个文件 / 上传一个文件」 | 排障时不用记路径；能看目录树、点开小文件 | M | 中：目录列举已有 `list_dir`，主要是前端与分页；注意大目录 | **已完成（1.7.1）**：面包屑 + 过滤 + 客户端排序 + 行内下载/改名/删除 + 键盘导航；一次 `list=true` 只读一个目录，大目录不做虚拟滚动（上限 `FILTER` 内联即可） |
| P1-5 快照保留策略可视化 | 现有策略是配置项，看不到「什么时候会删我哪一份」 | 避免「以为还在，其实被轮转了」 | S | 低 | **已完成（1.7.2）**：`GET /api/maintenance/snapshots` + 维护弹窗表格（到期倒计时、已到期标红、只清到期、本地文件丢失/仅远端标注）；**1.7.4 补 `POST /api/maintenance/snapshots/repair`**（把「仅远端」的行拉回本地并校验摘要，不重启容器、不改库）；**1.7.5 补 `POST /api/maintenance/snapshots/digest`**（给 1.7.0 之前没有 sha256 的老快照补算摘要，只读归档、绝不覆盖已有摘要） |
| P1-7 删除沙箱一次成功 | `DELETE` 曾经在容器已删、卷被 409 拒时抛 500，记录活过自己的容器 | 不再有「改库才能清掉的僵尸行」；重试 `DELETE` 永远有效；残留卷走 `drift` 与 `sandbox_leftovers` 告警 | S | 低：只改失败分支，成功路径与响应码不变 | **已完成（1.8.8）**：`_teardown` 保证不抛并返回 leftover 名单，`delete` / `_reconcile` 共用；`tests/test_teardown.py` 29 checks 进 CI（同一套用例在 1.8.7 上红 10 条） |
| P1-6 CLI 补 `share` / `snapshot` 子命令 | `sandboxctl.py` 目前只覆盖 create/list/exec/files/label | 脚本化更完整，不依赖控制台 | S | 低 | **已完成（1.7.3 / 1.9.9）**：`snapshot list/create/restore/rm` + `prune` 在 1.7.3 补齐；`share` 当时只写了服务端接口，命令 1.9.9 才补上（mint / `--list` / `--revoke` / `--revoke-all`），`tests/test_cli.py` 53 → 74 条 |

P1-1 的落地说明（1.6.8）：`GET /api/usage` 一次 `GROUP BY key_id` 出总量、一次 `GROUP BY 天` 出曲线，
控制台在审计弹窗里加了「按 key 汇总」页签（快捷键 `y`），柱状图是纯 `div` 堆叠，没有引任何图表库。
**p95 没做**：SQLite 没有百分位聚合，要么把窗口内的 `ms` 全捞到内存排序，要么加一张预聚合表；
两者都在「AUDIT_LIMIT 行的小表」上不划算，等真有人拿它做 SLO 再加。

## P2 创新功能（先评估，不承诺）

| 项 | 用途 | 收益 | 成本 | 风险 / 前置条件 |
| --- | --- | --- | --- | --- |
| P2-1 沙箱「配方即代码」 | 把一次成功的手工搭建过程反过来固化成 `Dockerfile` / 启动脚本片段，下次一键复现 | 从「临时环境」变成「可复制环境」，是这个产品最自然的下一步 | L | 需要记录 exec 历史并做去噪（`install` 之后的重试、临时文件），否则产出的配方不可用；先做只读的「建议」而不是自动生成 |
| P2-2 沙箱间受控互通 | 现在每个沙箱一个 network，完全隔离；有时确实想让 A 访问 B 的 8080 | 补上「编排」场景，不用把两个服务塞进一个容器 | M | 风险高：要设计「谁可以连谁」的显式白名单，默认仍然断开。没有白名单就不做 |
| P2-3 资源画像与推荐 TTL | 根据历史 CPU/内存/存活时长，给新沙箱推荐 `cpus` / `memory` / TTL | 少开一半的机器不浪费；OOM 过的沙箱下次自动给够 | M | 需要采集 stats，当前只有 docker stats 的即时值；冷启动无数据要能优雅退化为默认值 | **已完成（1.8.9）**：`app/profile.py` 内存峰值表（上限 256 条 ≈ 50 KB，按最后观测淘汰）+ 纯函数 `recommend()`（内存峰值 ×1.5 取 docker 档、CPU 峰值 ×1.25 取 0.5/1/2/3/4 档、TTL 按观测窗口 ×1.5 取 15 分钟网格并夹在 `[900, MAX_TTL]`）+ `GET /api/sandboxes/{id}/profile` + `sandboxctl.py profile <id>`；采样只多花**每 interval 一次** `docker stats`（轮询一个最久没看的沙箱），不看控制台也会自己攒；`tests/test_profile.py` 51 checks 进 CI；**1.9.0** 把它接进控制台：卡片「建议」按钮 → 静态弹窗 `#ovProfile`（来源/置信度/样本窗口/CPU·内存·进程峰值/现在开着/建议开，`fmtWindow` 把 TTL 写成 `30m` 而不是倒计时），「按这个建一个」用 `ensureOption()` 把 `768m` 这类不在固定下拉里的值追加成「（建议）」选项再选中，只填表不提交；所有 DOM 都在点击时才拉一次 `/profile`，没人点就不发请求；**1.9.1** 把填充逻辑抽成 `applyRecommendation(item, rec)`，命令面板的「按建议重建 · <名字>」和弹窗按钮共用它（两处各写一份必然漂移，而且面板那条会偷懒跳过 `/profile` 自己算），面板那条同样先 `await fetchProfile(item)` 再填，分享模式不出现；**1.9.2** 补上「建议 vs 现配额」的三行差值（`parseMemory` 解析 `768m` 这类 docker 拼写做比较、`fmtDelta` 只说省/多/持平、TTL 一律换成分钟），并让接口带回 `min_samples`，样本不够时页面能说「还差 N 次」而不是笼统一句「样本不足」 |
| P2-4 审计链外部锚定 | 把哈希链的头定期写到只追加的外部位置（文件 / 对象存储） | 本机被改也能发现「从哪里开始不一致」 | M | 与自托管单机定位有张力：外部依赖要可关、要能离线 | **阶段一已完成（1.9.11）**：本机锚点 `audit.anchor`（一行 `(id, hash)`、每 30 秒原子替换、0600、`off` 可关）+ `audit_verify()` 的 `anchor` 结论（match/mismatch/behind/trimmed/missing/disabled）+ `sandboxctl.py audit [--strict]`，零外部依赖；`tests/test_audit_anchor.py` 27 条、CLI 契约 9 条。阶段二（可选）：把同一行锚点 POST 到用户自己的对象存储/另一台机器，仍是纯标准库，失败只记 `errors` 不影响请求 |
| P2-5 多节点 | 一台管理器管多台 docker 主机 | 突破单机上限 | L | 这是架构级改动（调度、镜像分发、网络、对账全部要重写），当前不做；真要做等于换一个产品 |
| P2-6 自研 docker 客户端 | 用标准库 unix socket 直接调 docker API，替掉 docker SDK + requests | 体积 −5 MB、RSS −6~10 MB，且不再受 SDK 版本约束 | L | 要重写 `app/sandbox.py` 里全部调用点（容器/exec/镜像/网络/卷/归档），每一条都要配对应用例；收益真实但不是当前瓶颈，见 `docs/FOOTPRINT.md` | **进行中（1.8.0 阶段一已完成）**：`app/dockerapi.py`（`http.client` + `AF_UNIX`，零依赖）+ `GET /api/maintenance/docker` + `sandboxctl.py docker`，`tests/test_dockerapi.py` 28 条（含真 UDS 服务端、帧解复用、404/500/超时/权限错误）。**1.8.1 阶段二第一刀**：`app/dockercompat.py` 只读门面（`containers.list/get` 与 images/volumes/networks/df/info/ping），`SANDBOX_DOCKER_CLIENT=api` 可切；未迁移的调用抛 501 而非返回 None；同一套 UDS 假引擎上 43 条契约测试。剩余：写路径迁移 → 两模式全绿 → 翻默认值 → 删 SDK。**1.8.2 阶段二第二刀**：exec 与文件归档迁完（`exec_create/exec_start/exec_inspect` + 帧流增量解复用、`put_archive/get_archive` 流式、put 用已知 Content-Length 绕开 chunked），契约测试 43 → 61 条；`except` 面统一到 `NOT_FOUND_ERRORS`/`ENGINE_ERRORS` 两族别名，两种客户端下错误都收敛成同一种 SandboxError。**1.8.3 阶段二第三刀**：容器生命周期与镜像迁完（`containers.create/run` 的 docker-py 参数 → `HostConfig` 显式翻译、`start/stop/kill/remove/wait/reload`、`volumes.*`、`networks.*`、`images.pull/remove`），契约测试 61 → 92 条。`images.pull` 的失败藏在进度流里、`wait` 会挂住 HTTP 请求，这两点都由用例钉住。**1.8.4 阶段二第四刀**：`snapshots.py` 与 `update.py` 不再 import `docker` —— 快照助手容器（`volumes_from` → `HostConfig.VolumesFrom`、`run(remove=True)` → `AutoRemove`）和更新检查（`GET /distribution/<ref>/json` 直接读 registry 摘要，约 1 KB 换掉一次 layer 下载）都走门面；`images.get` 现在返回带 `.attrs`（`RepoDigests`/`Id`）的对象，`get_registry_data().id` 就是摘要；两族异常别名收敛到 `dockercompat.ENGINE_ERRORS` / `NOT_FOUND_ERRORS`，`sandbox.py` 不再自己定义。契约测试 92 → 104 条。**1.8.5 阶段二第五刀（收尾）**：交互式终端也迁完了——`exec_create(stdin=True)` 补上 `AttachStdin`，`exec_attach()` 自己手写 HTTP 升级握手（`POST /exec/<id>/start` + `Connection: Upgrade` / `Upgrade: tcp`，读到 `101` 后直接接管 AF_UNIX socket），绕过 `http.client` 拿回裸流；`HijackedSocket` 先把和 101 头同一个包里的字节吐出来再往下读，底层句柄故意叫 `_raw` 而不是 `_sock`，这样 `terminal.py` 那句 `getattr(sock, "_sock", sock)` 不会把我们的缓冲层绕过去；`exec_resize(h/w)` 让 vim/htop 跟着窗口大小走。到这一步 `api` 档覆盖**全部**功能，契约测试 104 → 112 条。**1.8.6 收尾（已完成）**：`DOCKER_CLIENT` 默认翻成 `api`，`sandbox.py` / `dockercompat.py` / `tests/` 里再没有一个 `import docker`，`requirements.txt` 与 `requirements.lock` 删掉 `docker`+`requests`+`urllib3`+`charset-normalizer`；在一个**没装 docker** 的 venv 里跑绿全部用例（e2e 459 / 契约 125 / CLI 42 / job_resume 16 / path_guard 20），证明绿不是 SDK 兜的。翻默认值当轮抓到四个只在 `api` 档暴露的洞（端口反代的 `network.connect` 缺失、`networks.list(names=)` 501、三个 `list()` 返回裸 dict、`images.prune` 缺失），都配了契约用例；另修掉一个 1.8.3 就存在但被 `sdk` 档掩盖的 `log_config` 大小写键 bug（`max-size`/`max-file` 其实一直没传给 daemon）。交账：**SDK 那四坨 3.41 MiB、`import app.main` 的 RSS 40 → 35 MB**，方法与原始数据在 `docs/FOOTPRINT.md`。镜像实际大小已补测（1.9.8）：amd64 压缩后 71.16 MiB / arm64 71.35 MiB，读的是 GHCR manifest 的层大小；同一口径下 1.6.7→1.9.7 体积与 RSS 都没有反弹，见 `docs/FOOTPRINT.md` 文首「现状」 |
| P2-7 换掉 FastAPI | 用标准库 http.server 自研微框架，替掉 FastAPI + pydantic | 体积 −10 MB、RSS −15 MB 量级 | L | 360 条 e2e、全部端点签名、OpenAPI 全绑在 FastAPI 上；只有「必须跑在 128 MB 机器」时才值得。**先做 P2-6 验证自研路子是否撑得住，再考虑这个** |

---

## 每批次的固定动作（不写进 roadmap，但一直在做）

1. 先审计现有实现找隐藏缺陷，再动新功能。
2. 每个修复配一个**能失败的**用例；能进 e2e 的进 e2e，纯逻辑的进单测。
3. 文档四件套同步：`README.md`（怎么用）、`docs/API.md`（契约）、`docs/OPERATIONS.md`（出事怎么办）、
   本目录的 `AUDIT.md`（风险账本）与 `ROADMAP.md`（下一步）。
4. 真机验收：截图 + `page errors: none`，不接受「看起来没问题」。
