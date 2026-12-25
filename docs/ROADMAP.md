# 路线图

优先级只有三档，成本按「一个人、本地改、跑通 e2e」估：

- **P0**：现在就在伤人或随时会伤人，做完之前不谈新功能。
- **P1**：明显提升日常使用，风险可控。
- **P2**：创新 / 探索，收益不确定，先想清楚再动手。

成本口径：**S** ≤ 半天，**M** 1–2 天，**L** 3 天以上（含文档与用例）。

最后更新：1.12.0（快照备注 `PATCH /api/snapshots/{id}` 只动 label/note 两列、老库自动补列；按日备份幂等 + 下载最近一份；单表 CSV 旁路导出走白名单并按列名裁掉 hash/secret/token。测试 517 → 534，`?v=278`。50 条候选第 5、7 条落地，第 8 条被 1.11.0 的 `恢复` 覆盖）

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


---

## 功能候选 50 条（2026-12-25 立项）

口径：只加**能验的**功能，不加「看起来很强」的装饰。成本沿用上面的 S / M / L。
批次是排期承诺，不是画饼：每批进 main 前都要有单测 + 探针 + 三张截图（1440 主场景 / 结果态 / 320）。

| # | 功能 | 现状 | 成本 | 批次 |
| --- | --- | --- | --- | --- |
| 1 | 三个强调色（青 / 蓝 / 紫） | 1.10.0 已做：只换 `--cyan` 与渐变终点 `--violet`，语义色不动，首帧前落盘 | S | 1.10.0 |
| 2 | 列表密度（标准 / 紧凑） | 1.10.0 已做：只收 gap 与内距，字号不动 | S | 1.10.0 |
| 3 | `GET /api/selfcheck` 四项自检 | 1.10.0 已做：库 / 盘 / docker / 快照校验和，各项计时、只标记不抛 | M | 1.10.0 |
| 4 | 自检面板渲染 | 1.10.0 已做：维护面板底部一行，失败项标红写原因 | S | 1.10.0 |
| 5 | 销毁要输沙箱名 | 1.10.0 已做：打错只给黄 toast，不删任何东西 | S | 1.10.0 |
| 6 | 回收站「最近删除」列表 + 单台恢复 | 1.11.0 已做：`trash` 表留整行 + 快照，`恢复` 建新沙箱（新 id / 新私钥），`彻底删除` 带走快照；默认 `SNAPSHOT_ON_DELETE=false` 时按钮灰掉写原因 | M | 1.11.0 |
| 7 | 快照手动打标签与备注 | 快照只有时间戳，找不回「上周那版」 | S | 1.11.x |
| 8 | 一键「重建同名沙箱」 | 1.11.0 的回收站 `恢复` 已经默认沿用原名建新沙箱（新 id / 新私钥），这条不再单做 | M | 已由 1.11.0 覆盖 |
| 9 | 备份按日轮转（保留 N 份 + 下载最近一份） | `maintenance/backup` 有，缺轮转与下载入口 | S | 1.11.x |
| 10 | 数据库旁路导出（单表出文件） | 备份是整包，取一张表要解压翻目录 | S | 1.11.x |
| 11 | 恢复演练：导入到临时库比对行数 | `verify` 只校验现值，没演练过「这份备份能不能用」 | M | 1.11.x |
| 12 | 保存的视图（筛选 + 排序存成一条） | 现在只有 sessionStorage 记忆，换台机器就没了 | M | 1.12.x |
| 13 | 沙箱分组 / 文件夹 | 标签是平的，二十台以上就开始扫不动 | M | 1.12.x |
| 14 | 卡片手动排序（顺序存库） | 只能按 ID / 到期排 | M | 1.12.x |
| 15 | 列表列显示开关（表头勾选） | 列宽列显固定 | S | 1.12.x |
| 16 | 卡片内直接改备注 / 标签 | 现在要点开弹窗 | S | 1.12.x |
| 17 | 卡片「最近活动」时间线 | 建 / 停 / 快照 / 还原 / 续期的数据审计里有，界面没串成一条 | M | 1.12.x |
| 18 | 全局搜索覆盖审计与任务 | 命令面板只搜沙箱 | S | 1.12.x |
| 19 | 到期日历（按天格子看到期分布） | 只有「最久剩余 1h 06m」一个数 | M | 1.12.x |
| 20 | 告警规则编辑器（阈值 / 静默时段 / 单台静默） | webhook 通道与 alert 字段已有，规则写死在代码里 | M | 1.13.x |
| 21 | 自检补两项：审计链完整性、证书剩余有效期 | 1.10.0 只四项，这两项最容易悄悄坏 | S | 1.13.x |
| 22 | 磁盘清理建议（谁占的、删了能省多少） | `prune` 只按时间删标签，不给账 | M | 1.13.x |
| 23 | 每台沙箱的资源用量采样 | 指标只有主机级 | L | 1.13.x |
| 24 | 建沙箱前端口占用预检 | 现在撞了端口要等创建失败才知道 | S | 1.13.x |
| 25 | compose 模板库（保存 / 复用 / 参数化） | compose 单次可用，不能存 | M | 1.13.x |
| 26 | 任务队列看板（并发度、排队、失败一键重试） | `jobs` 只有列表 + 单条 retry | M | 1.13.x |
| 27 | 定时任务（每天 prune / 备份 / 巡检结果推送） | 只有内置的几个定时器，不可配 | M | 1.13.x |
| 28 | 审计时间轴回放（按秒看一段窗口） | 只有表格，事故复盘得自己拼时间 | L | 1.13.x |
| 29 | 快捷键帮助补齐新键 | `?` 页有，但外观 / 密度没进去 | S | 1.14.x |
| 30 | 外观配置导入导出（主题 + 强调色 + 密度 一份 JSON） | 各自散在 localStorage | S | 1.14.x |
| 31 | PWA manifest + 图标（手机加到桌面） | 无 | S | 1.14.x |
| 32 | 浅色模式对比度复核（WCAG AA） | 浅色是深色的镜像，个别灰偏淡 | S | 1.14.x |
| 33 | 空状态 / 失败态文案统一复核 | 各页都有，措辞不齐 | S | 1.14.x |
| 34 | 移动端卡片次要操作收进「更多」 | 320 下按钮占两行 | M | 1.14.x |
| 35 | 批量条支持「全选当前筛选结果」 | 只能选可见页 | S | 1.14.x |
| 36 | 复制统一（ID / 密钥 / 命令，一键 + toast） | 部分有 | S | 1.14.x |
| 37 | 时间显示统一（相对时间 + 悬停看绝对） | 部分只给绝对时间 | S | 1.14.x |
| 38 | 数字格式化统一（容量 / 百分比 / 时长） | `human_bytes` 后端有，前端没全用上 | S | 1.14.x |
| 39 | 表单即时校验（端口 / 名字 / 容量建时就报） | 现在提交后才报 | S | 1.14.x |
| 40 | 危险操作统一二次确认 | 销毁已改，清空 / 回滚 / 覆盖还有一键的 | S | 1.14.x |
| 41 | 只读分享页加「数据延迟」提示与手动刷新 | 分享页是静态快照 | S | 1.14.x |
| 42 | 中英双语（文案抽表） | 纯中文 | L | 1.14.x |
| 43 | 图标统一为自绘线性 SVG | 现在混了字符图标 | M | 1.14.x |
| 44 | 页面标题随视图变化（document.title） | 固定 | S | 1.14.x |
| 45 | 首屏断网兜底页（给「重连」按钮） | `failedBox` 有，但首屏白屏这一段没兜住 | S | 1.14.x |
| 46 | 首屏骨架屏 | 现在只有 loading 文案 | S | 1.14.x |
| 47 | 卡片视图导出 PDF（自绘，不引库） | 无 | M | 1.14.x |
| 48 | 命令面板加「最近使用」与模糊权重 | `palette` 现在是前缀匹配 | S | 1.14.x |
| 49 | 沙箱命名规范校验 + 建议名 | 无 | S | 1.14.x |
| 50 | 有新版本时顶栏提示并给升级命令 | `/api/update` 有，界面不提示 | S | 1.14.x |

**为什么先做这 5 条**：1.10.0 挑的是「零后端风险、当场能看见、炸了也不毁数据」的一档——强调色和密度只动 CSS 变量，
自检是只读的，销毁输名字是把一个不可逆动作变成可逆的。回收站（6）本来最该先做，但它要动 `delete` 的生命周期，
留到 1.11.x 单独一版，免得和外观改动搅在一个 PR 里。
