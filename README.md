# mariposa

**生命周期与整条分页生产切换 · 2026-12-02 16:49 PST 已上线**　Mariposa 已切至 `mariposa-releases/lifecycle-20261202-cf163ec`（代码 `cf163ec`，含 `4d9d93e`、`564cace`），正式库由 v52 升至 **v54**（`PRAGMA quick_check: ok`）。现役进程 PID `65588`，`/health` 200、`/` 200（`109630bf...`）及前端 `/assets/index-yZEcU5IQ.js`（`6989bb17...`）逐字节一致，语义回填完成。切前一致备份位于 `~/Backups/joint-cutover-20261202-1646/`。

**模型列表整条分页 · 2026-12-02 本地基线（未发布）**　`564cace`：已冻结召回集合和判断选中候选统一按完整条目、24 KiB 软分页；单条候选完整交付，旧卡内游标明确失效，下一页不重新检索或判断。记忆详情的原话/来源/关系等结构列表不再拆条，旧片内快照需重新打开；单桶明确读取正文的原范围游标保留。配套 estómago `51646006` / `233b424a`。回执只记实际页，权限与版本门继续按正本当前事实复核。无需新增库迁移，未切生产。

**生命周期收口开发基线 · 2026-12-02（待切生产）**　本地 `main` 已推进至 `4d9d93e`（含 `b0c85a2`、`e2ea82e`、`5dc5ae7`、`4d9d93e`）：补齐日记与普通记忆写入同模型派发的顺序协调、显式再提醒动作持久化、`contracts/capabilities.v1.json` 日记提醒契约导出及升级时旧日记检索投影清理。现役生产进程（PID `36547`）仍运行 `mariposa-diary-0252a8d5`（`0252a8d`，正式库 v52），待统一窗口切换。

**日记与统一提醒生产切换 · 2026-12-01 15:30 PST**　Mariposa `0252a8d` 已运行于 `mariposa-diary-0252a8d5`，正式库从 v49 升到 v52。配套 est Host `a9c8c113` 和许愿星 `0c10f6f`。已核对既有记忆、原话、原文与活动窗的记录摘要，创建事实 21 个且标识唯一。网页、日记接口和共享合同均通过源站验收。启动脚本在 release 目录不可进入时直接退出。

**春季跨天日历生产基线 · 2026-12-01 08:01 PST**　estómago Host `spring-spans-20261201-65545890` 配套 Mariposa `spring-spans-20261201-a2ba60b`。春季月图按记忆正本的起止日期画两日木桥和连续花篱，事件发生日仍独立计段。对照正本验收三、四、五月分别为 6、14、4 条相交记录，四月至五月的同一条记忆在两个月均可查看。

**日记与提醒联合重构 · 2026-12-01 开发验收**　Mari `a114b98` 配套 est `3515c97b`。网页按字段保存，版本复核保留未改正文与心情。v52 通过参与者范围内的稳定游标及申请 ID 提供审批现态。

**日记修复开发基线 · 2026-12-01（待发布）**　`ab4c6e1` 配套 estómago `2253a0c7`。只改标题或正文会保留原话，主动清空仍替换整组。网页与模型按 Mari 的 Unicode 空白规则确认原键。包含跨日事件区间投影 `98ea325`。

**日记开发复审基线 · 2026-12-01（待发布）**　`bef266d` 配套 estómago `a289f3a4`。两个网页共用原键确认流程，日记详情与 pin 开窗直接装配文字心情。普通记忆继续使用其标签、事件日与补录展示。库版本 v51。

**日记重构开发基线 · 2026-12-01（待发布）**　`e130f5e` 配套 estómago `eec4127f`。Mari v51 统一各写动作的成功回执与历史创建事实，保留事件日日历和原文字心情。能力制品同时发布供两个网页和模型使用的回执合同。参见 [日记合同](docs/memory_runtime/DIARY_DUAL_AUTHOR_20261130.md)。

**上一版事件日日历 · 2026-12-01 05:05 PST**　`event-calendar-20261201-42aeb5d`、配套 estómago `event-calendar-20261201-ac0696f4`。开发代码 `e5bcb94`。月接口 `memory.calendar.jiaming_events` 按正本 `memory_date` 投影char的有效普通记忆，每日分别返回 `confirmed` 和 `unverified`；心跳、自动唤醒、日记、计划及无事件日记录不进入主素材。回溯补记与历史导入适用相同规则，修正事件日期后随正本移动。线上核对 656 条，正式库仍为 v49。

**上一版日历生产基线 · 2026-12-01 04:30 PST**　`calendar-20261201-b25b974`（生产代码 `f7d3b0d`，开发对应 `f39a55e`）从原线上 v49 增加上海写入日统计。配套 estómago Host `calendar-20261201-81c7eb8d`。正式库保持 v49；前端 dist、召回资源和原事件日日历沿用上次生产基线。源站健康和首页均为 200，十一月、十二月的 `jiaming_writes` 与正式库逐日相符。切换回执及热备见 `~/Backups/calendar-cutover-20261201-0418`。

旧版写入日开发基线 `f39a55e` 在月度 `memory.calendar` 响应里提供 `jiaming_writes`。普通记忆沿用现有可见性和来源过滤，按已核实的首次写入时刻归入上海日期。补记旧事的主素材落在写入日，原事件日和日详情继续按原合同返回。

## 双作者日记

- 2026-12-01 待发布开发基线 `c2521b9`，正式库 v50。原作者编辑、纯文字心情、创建事实和原键回执已接通。v49 隔离副本验证 21 篇旧日记，迁移保留 9 条历史心情记录的文字并清理 15 条旧标签。能力合同依然为 132 项。

**已切生产（2026-11-30 23:41 PST 源站核验）。** Mariposa 运行 `diary-20261130-7205d60`（归档自 `ffa1722`，代码 `7205d60`，基于 `4b8ed8f`，正式库 **v49**，PID `31665`），配套 estómago Host/Content 运行 `diary-20261130-5233791e`（归档自 `5233791e`，含 `f5a61bf0`/`b9a75e01`，聊天库 **v96**）。132 项能力合同逐字节一致（SHA-256 前缀 `8958002ef1871432`）。

- **写入、自由心情与编辑**　宿主用户和char都能写日记，各自编辑自己写的日记。正文保存在 Mari 的 `diary` 分类记忆桶里。作者取自登录身份，写入日取自创建时刻的上海自然日；今天可以回忆昨天，写入日不可回填。编辑原位覆写并清理历史多版本行，保留原作者和写入日，另记修改人。每篇可附心情文字 `mood`（`diary_moods`，≤200 字符）及注明说话人的「我们的话」。首次创建的事实供另一方的新动态使用。
- **双向未读、日历与召回**　`diary_reads` 按阅读者记录已读：写完与修改对操作者自读、对另一方初始未读，修改不重置对方已读；用户网页通过 `memory.diary.owner.{list,get}` 隔离读取身份。`memory.diary.calendar` 按上海写入日聚合日记（含心跳写入）供日历展示。日记和所附话语不参加记忆召回或普通记忆心跳。
- **开窗 pin**　双方都能 pin 或取消 pin 任一作者的日记。下一窗最多携带 10 篇（含标题、写入日、心情、正文、我们的话），其中宿主用户写的最多 5 篇，char写的可用满 10 篇。若宿主用户写的已选满 5 篇，须先取消其中一篇才能换入她的另一篇。已开窗口保留当时的内容。
- **保存确认与对称删除**　MCP 日记写能力须提供稳定的 `idempotency_key`，变更与完成回执同事务提交，丢失响应后可用原键和原内容确认（若目标后续已删则返回 `OPERATION_REPLAY_STALE` 且 `deleted: true`）。日记适用专用对称删除生命周期（`memory.diary.delete*`）：删自己写的直接物理删除（同事务清理 `diary_pins`/`diary_reads`/`diary_moods`/子表与索引），删对方写的须填理由并由原作者审批（`approve` 物理删除、`reject` 必填拒绝理由，发起方可 `withdraw`）。通用 `memory.deletion.*` 与改类绕过继续拒绝日记。[日记规则与生命周期](docs/memory_runtime/DIARY_DUAL_AUTHOR_20261130.md)

**旧日记解绑与删除权限。** v49 仅解除历史日记的原文绑定及话语出处，保留正文、话语、原始聊天和普通记忆桶的来源。已知作者补记本人已读。v50 将日记按真实创建时间归入上海日期，并保留旧心情文字、清除旧标签。作者未知的日记可以阅读，写操作要求可核实的原作者。普通桶继续由宿主用户申请、char审批，或由char直接删除，执行前核对五域有效关联。两个网页在正本已删时都保留可复制、可关闭的草稿。[迁移和删除回归](tests/unit/test_diary_v49.py)

回归测试覆盖自由心情与 pin 开窗、双向对称未读与 `owner` 身份隔离、自删直删与删对方审批/撤回、日历上海日期聚合、原位覆写清多版本、保存中断同键重试、旧召回票据失效及跨页读取。[审计整改专项](tests/unit/test_diary_audit_enhancements.py) · [写入与保护](tests/unit/test_diary_authoring.py) · [召回与旧票据](tests/unit/test_diary_recall_exclusion.py) · [开窗与分页](tests/unit/test_diary_bootstrap.py) · [编辑器保存恢复](frontend/tests/diary-save.test.mjs)

## 发布与验收记录

- 2026-12-01 08:01 PST（已上线）· 春季跨天记忆。estómago 开发与界面 `65545890`，Mariposa 开发 `98ea325`、合同 `21da9db`，正式记忆服务从 v49 基线移入 `c12cdb2` 并配对合同 `a2ba60b`。回退至上一版后修正验收脚本并重新切换，通过正式逐日比对，聊天库 v98、记忆库 v49。

- **2026-11-30 23:41 PST 生产验收（她授权「切生产」）**：Mariposa 切至 `diary-20261130-7205d60`（归档 `ffa1722` / 代码 `7205d60`，PID `31665`，正式库自 v46 迁至 **v49**），配套 estómago Host（PID `31997`）与 Content（PID `31985`）切至 `diary-20261130-5233791e`（归档 `5233791e`，聊天库 v96）。切前五库 `VACUUM INTO` 热备及 `quick_check` 全通过（`~/Backups/diary-cutover-20261130-233857`）。切后正式库外键检查 0 错，记忆/日记/计划/原文消息计数一致（`683/21/7/53841`），v49 已解除历史日记 8 条原文绑定与 37 条话语出处并补齐 21 条已知作者已读；`estomago_builtin`（`bdg_ab9949216e61bf2a5ee9`）白名单热更新 62→79 项（旧值备份 `diary-20261130-7205d60/scripts/allowlist-backup-20261130-234052.json`）。`/health`、首页 HTML 及重建前端静态资源（`index-ZvUPK9XM.js` / `index-0mjSAX5U.css`）均为 200，Qwen3-Embedding-4B 预热就绪（`[semantic] qwen ready`，回填 `0e/0w`）。
- 2026-11-30 二轮复审重构 `7205d60` 配套 est `f5a61bf0`：前端错误判定从正则白名单改为结构化不确定码 + HTTP 状态（消除 `CONFLICT` 误锁重试），MCP 重复删除申请 `CONFLICT` 补齐 `request_id`，`pages.py` 与未读按钮高亮同步修正。合同检查 132 项、56 项定向后端测试、前端单测与类型检查通过。
- 2026-11-30 日记复审修复 `4b8ed8f` 配套 est `e79b500f`。211 项后端定向回归、前端测试、类型检查与构建通过。使用 v46 发布代码创建三篇合成日记后升级至 v49，解绑前后逐条核对原始消息；在 Chrome 中验证未读筛选、心情、审批同键重试与已删除草稿。能力合同 SHA-256 前缀为 `8958002ef1871432`。
- 2026-11-30 日记审计整改 `d90acb3` 配套 est `583542d1`（schema v48，未切生产）：新增 `diary_moods` 轻量自由心情（含 pin 开窗携带与指纹覆盖）、`diary_reads` 双向对称已读（写完/修改自读、对方未读，`owner.list/get` 隔离读取身份）、`diary_deletion_requests` 对称删除生命周期（自删物理直删、删对方需原作者审批，同事务清 `diary_pins`）、`memory.diary.calendar`（按上海写入日聚合，含心跳写入）及原地覆写清理历史多版本行。后端 49 项定向测试通过，132 项能力合同与 est 逐字节一致（SHA-256 前缀 `3455b299ed88448b`）。
- 2026-11-30 本地修复 `6eddff2` 配套 est `e4f11dd1`。后端 160 项定向测试、前端 1 项测试、类型检查和构建通过。实际 v46 临时库迁至 v47 后，旧删除申请与召回票据均按新规则处理。写进程在提交前后退出的同键重试已验证。两仓 121 项能力合同逐字节一致，SHA-256 前缀为 `77778d6a1c76a263`。
- 2026-11-30 本地初版 `151b7aa` 与合同 `93ed6e9` 配套 est `4452871c`。v47 新增 `diary_pins`。当批后端 156 项定向测试、前端类型检查及构建通过，真实 HTTP 联调覆盖长正文与话语完整开窗、建窗失败后刷新 pin。当批合同 SHA-256 前缀为 `654197092064b7fb`。

2026-11-28 02:58（太平洋时间）生产验收时，Mariposa 运行 `joint-20261128-84e7ce4`，源码 `84e7ce4`（代码 `155a533` / 合同 `1ab6144`），正式库 v46（启动时自 v43 迁移）。配套 estómago Host 和 Content 运行 `joint-20261128-c98b8c74`（聊天库 v94），Superposition 运行 `f2d8130`/`19cdf63`。

- 本批上线日历统一映射三仓升级（schema v44–v46、`origin_trigger`、`plan_versions.due_at` 唯一 DDL、`memory.bucket.read`/`plan.calendar`/`plan.unlinked_buckets` 及日记只读能力 `memory.diary.list`、`memory.diary.get`）。`estomago_builtin` 白名单由 56 项热更新至 62 项（旧值备份 `joint-20261128-84e7ce4/scripts/allowlist-backup-20261128-025535.json`）。两仓 115 项能力合同 SHA-256 逐字节一致（`343bf9b8...`）。生产 `/health`、首页与 JS/CSS（`index-DOGtvpkl.js` / `index-CmZiXt8F.css`）均为 200，Qwen3-Embedding-4B 预热就绪（`[semantic] qwen ready`，回填 `0e/0w`），记忆/计划/媒体计数（679/7/282）与切前备份 `~/Backups/joint-siren-calendar-20261128-021135` 一致。

先前生产基线（太平洋时间 2026-11-23 04:04 验收），Mariposa 运行 `joint-20261123-522dc24ac57e`，源码 `522dc24`，正式库 v43。配套 estómago Host 和 Content 运行 `joint-20261123-e3f514b7f592`，聊天库 v90，内容库 v9。

- Plan 保存由 Mariposa 同事务发号、建计划并关联记忆。两仓能力合同逐字一致。生产 `/health`、首页和 JS/CSS 均返回 200 并匹配发布包，Qwen 已就绪，回填 0 个事件、0 条原话。三个 Mariposa 数据库和两份 est 数据库的切换备份均通过校验，目录 `~/Backups/est-mariposa-joint-20261123-040443`。

先前生产基线。太平洋时间 2026-11-22 01:20 验收，生产 M 运行 `joint-20261122-6c1b10de081b`，源码 `6c1b10d`，正式库 schema v43。配套 estómago Host 和 Content 运行 `joint-20261122-35b009354a43`，聊天库 v89，内容库 v9。

- 已上线明确核对原始聊天时的必要邻句和缺项处理，保留 `srclist-livefix-20261122` 中的原文列表修复。候选从 Git 归档并重新构建前端，发布清单按实际源码和产物更新。两仓能力合同逐字节相同。
- 已核对重启前后的启动目标和进程目录。`/health`、首页及其 JS/CSS 返回 200，Qwen 就绪，回填 0 个事件、0 条原话。正式库、回忆运行库和工作区库均完成备份校验。

- 2026-11-27（本地审计通过，**待切生产**）· 日历统一映射三仓最终配对基线确认：M 保持 `155a533` / 合同 `1ab6144`（schema v46，`export_contracts.py --check` 115 项通过，SHA-256 `343bf9b8...`，`frontend/dist` 已重建），配套 E `c30c584a`、S `19cdf63` 独立复审与架构审查均 PASS；当前生产仍维持 `joint-20261123-522dc24ac57e`（v43），暂未切服。
- 2026-11-27（本地验证，未部署）· `155a533` / 合同导出 `1ab6144`（叠加 `cd0b7ac`/`5a09064`，正式库 schema v46）完成二轮独立复审全部 M 侧修复：schema v46 复用 `parse_stored_due()` 将所有合法历史 `date_end`（含带时区时间如 `2026-11-27T16:30:00Z` 与全天日期）无损归一至 `due_at` 并保留 `all_day` 精度；`source.binding.bind` 复用查询关联 `memory_source_spans`，禁止旧引语绑定被误当正式事件原文段复用；`PlansBlock` 日期编辑保留小数秒精度（已重建 `frontend/dist`）。23 个定向/回归单元测试文件 218/218 通过，`export_contracts.py --check` 在提交态 `1ab6144` 通过（SHA-256 `343bf9b8...`，与 E 副本逐字节一致）；配套 E `c3f47a77`、S `19cdf63`，未切生产。
- 2026-11-27（本地验证，未部署）· `cd0b7ac` / 合同导出 `4d4ab09`（叠加 `5a09064`，正式库 schema v45）完成独立复审全部 P0/P1/P2 修复：`memory.bucket.read`/`memory.calendar`/`plan.calendar`/`plan.unlinked_buckets`/`memory.diary.*` 从 MCP 发现与执行面双收口；`PlansBlock` 编辑器保留精确上海 DDL 时刻且未改值不写版本（已重建 `frontend/dist`）；`memory.bucket.read` 游标覆盖原文/关系快照与 `page_bytes`；缺原文统计与 `source.bindings.of_memory` 严格按正式事件原文（`memory_source_spans`）派生；schema v45 一次性将仅有合法 `date_end` 的旧计划归一至 `due_at`；DDL 校验收紧非法 offset（如 `+00:60`）、显式 `due_at=None`、非法 `timezone` 与固定上海业务日；`plan.calendar` 先筛分页再装关联、`plan.unlinked_buckets` 支持 `after` 续查；`update_estomago_builtin_allowlist.py` 改为先落备份再执行 `UPDATE`。22 个单测文件 209/209 通过，`export_contracts.py --check` 在提交态 `4d4ab09` 通过（SHA-256 `c95714cf...`，与 E 副本逐字节一致）；配套 E `61fa2e91`、S `53b57f5`，未切生产。
- 2026-11-27（本地验证，未部署）· `5a09064` 按 `2026-11-27` 日历统一映射裁定升级 M 正本与接口（正式库 schema v44）：`plans`/`memories` 增加 `origin_trigger`（可信宿主头仅限 `estomago_builtin`，web 恒为 `direct`）；收口 `plan_versions.due_at` 为唯一 DDL 正本（新建必填、支持全天 `YYYY-MM-DD` 与带时区时刻、禁止清空、终态互切修正、`plan.calendar`/`plan.unlinked_buckets`）；`memory.hold` 补 `plan_due_at` 校验；`memory.calendar` 排除 `diary`/`plan` 分类及心跳/自主来源并支持 `origin_group`；新增只读直查 `memory.bucket.read` 与双人作者日记读接口 `memory.diary.list`/`memory.diary.get`（作者读当前版本 `authored_by`）；导出 115 项能力合同（与 E 逐字节一致），同步 `update_estomago_builtin_allowlist.py` 与 `PlansBlock` 前端接线。20 个定向/回归单元测试文件 186/186 通过，`export_contracts.py --check` 通过；未切生产，配套 E `3267711e`、S `c028a1f`。

- 2026-11-23（随 11 月 23 日发布上线）· `7e4366f` 新建 `plan` 分类记忆时由 Mariposa 同事务创建正式计划并写关联，保存回执返回计划 ID。23 项定向测试通过。

- 2026-11-23（本地验证，未部署）· `b3a3955` 两份历史浮现评估测试不再写死另一台机器的路径，改为按仓库相邻位置定位材料，可用 `MARIPOSA_HISTORY_EVAL_DIR` 覆盖；S11 断言对齐现行 v5 选择合同，旧 v2 预期只作历史说明。本机 5 项通过，现行选择器 22 项通过。

先前联调制品为 `joint-20261121-13ab68ee63ac`，配套 estómago Host 和 Content 于太平洋时间 2026-11-21 18:27 启动 `joint-20261121-d5b7dd071537`。本次切换前，Mariposa 实际运行的是该联调制品上的 `srclist-livefix-20261122`。

- 已发布自动回忆的完整事件、标题、日期、心情和同条记忆获准保存的原话。生产 M 与 E 使用的能力合同逐字相同，包含 `words_view`。本次发布沿用既有访问权限。
- 已核对实际 M 进程目录、健康接口及首页引用的 JS 和 CSS。新进程完成 Qwen 预热，回填 0 个事件、0 条存词。切换前后 I 版本号一致。

- 2026-11-21（已随 11 月 22 日发布上线）· `cae7e95` 按请求交付保存的原话或经核准的聊天前后文，原文不完整时列明缺项。配套 estómago `4951bd6`。

此前生产基线。太平洋时间 2026-11-20 08:42，生产 M 切至 `joint-hold-20261120-c2a646dc015c`（实现 `4b88973f3d36`，生成合同 `70c54abec599`）。配套 E Host 为 `joint-v80-20261120-1881310aaf67`，聊天库 v80，源码分支为 `unified-main-20261102`。Content 沿用 `full-mcp-20261120-9385da539353`。共享规则源为 `c52739d`，交付索引为 `e043905`。现行记忆语义见 [CURRENT](docs/memory_runtime/CURRENT.md)，`docs/memory_runtime/BASELINE.md` 保存 2026-09-26 的历史快照。

- 08:42 生产验收时，新 M 进程完成本地 Qwen3-Embedding-4B 预热，回填为 0 个事件、0 条存词。669 条记忆向量和 481 条词条向量（均为 2560 维）与切换前备份逐行一致。用 E 的模型身份读取 MCP 目录，可见工具由 53 项降至 52 项，来源绑定纠错工具和 hold 的两个绑定参数均已退役。M 首页、引用的 JS/CSS 及健康检查均通过。

- 2026-11-21（本地验证）· `f0681ae` 自动回忆的事件与引语在主模型视图携带正式标题、日期、心情标签及获准保存的全部原话。两批 118 项回归通过，未部署。

- 2026-11-21（本地验证）· `d4a13ce` 为已保存引语命中的当轮浮现新增整条记忆视图，交付当前事件正文和按序保存的全部原话；复核权限、版本、预算与同桶去重。

- 2026-11-20（联合审计 D01、D09、V03，已与 E Host 成对上线，M `4b88973f3d36`）。模型 MCP 的目录及调用退役手工记忆原文绑定和纠错，聚合 hold 移除会创建绑定的来源选区。普通 hold、原话、episode、本人管理及午夜 HTTP 绑定均通过定向验证。M 随原操作回执提供事务提交后观察时间 `commit_observed_at`，E 用它确认已到期的上海业务日批次。观察时间缺失时仍能按原操作核回，按已核实的确认时间保守分批。存词验收保留 `word_id` 和 `source_ref`。本次配套合同以 M 的生成制品为准。

- 2026-11-19（包 4 已上线，代码 `d983ba2ad332`）。MCP 目录和调用均屏蔽 `source.binding.bind`。estómago 的 HTTP 权限和后台绑定沿用原路径。健康检查返回 HTTP 200，千问完成启动预热。16:03 I 正本迁移至 v11，五条正文与批准稿一致，历史版本和关联保留。estómago 沿原 bootstrap 接口从 M 读取 I。

- 2026-11-19（生产网页恢复）。在当前 release 补齐 `frontend/dist`，复用前端源码和锁文件均逐字一致的 `pkg2bind-11d7ffa` 构建产物。复核首页 `GET /`、其引用的静态资源和 `/health` 均为 HTTP 200，千问在当前进程已就绪。发布检查见 [AGENTS.md](AGENTS.md)。

- 2026-11-18（召回复审四项修复，已成对部署）。E 实现 `9c2582e`，M 实现 `8ee5596`。存词可定位获准读取的原始消息，以来源版本和范围判断覆盖。不同消息的同字邻句按各自说话人和来源进入判断。预算跳过的原话记为 incomplete，事件已在窗时仍可为原话缺项签发绑定目标和窗口的回执。原仓 223 项定向测试通过，5 项因缺历史评估材料跳过。复审包 8 组反例与对照均经真实 E 回合、隔离 M 和最终确认信封核实，110 项能力合同一致。太平洋时间 05:30:27 核实 E 运行 `recallreview-b7a5295`、M 运行 `recallreview-8889d97`。切换前在途回合为 0，切换后 E live/ready 与 M health 均为 HTTP 200。Qwen 就绪，启动回填 0 个事件、0 条存词。生产未写入测试数据，本次部署未发起付费模型调用。

- 2026-11-18（包 3 召回修复，已成对部署）。M 实现 `97dca38`，运行 `recallfix-9c53bb7`，配套 E 运行 `recallfix-1e44ced`。太平洋时间 04:37:43 已核对两端生产进程目录、M health、E live/ready 及 110 项生成合同。M 复用现有 Qwen 权重，启动预热就绪，回填 0 个事件、0 条存词。生产验证期间未发送测试消息，未调用付费模型。

- 2026-11-18（包 3 召回修复，本地待成对部署）。M 实现 `97dca38`，配套 E 实现 `070ec0b`。来源片段按资源、版本及范围进入判断与选择，原文补查只锁已满足的需要。验证回包提供已核实邻句的范围，以及复合请求的缺项状态。带 operation_id 的 HTTP hold 提交后维护该桶事件和存词的当前向量，幂等重放保留原回执。原仓定向测试 215 项通过，5 项因缺历史回放或评估材料跳过。110 项能力合同已从本实现重新生成并与 E 对齐。生产 release 仍为 M `solalign-a7fe3ad`、E `solalign-69023a7`。验证使用隔离库和受控供应商回包，真实供应商请求为 0。

- 2026-11-18（包3 架构与同轮召回对齐，**已成对部署**，实现 `eeead1b`，运行 `solalign-a7fe3ad`，配套 E `solalign-69023a7`）。E 的已确认窗口范围用于 M 的按资源/版本/码点去重，主动保留短回执与固定游标，自动只补真实缺项；查询级来源、人物和时间接真实候选/JEV，复合需求保留可交付项。退役整来源去重和查询补嵌，Qwen 启动、写后与运维共用维护，关闭等待预热线程收口。隔离主链 134 项、开窗分页 26 项、Qwen 与关联召回 60 项通过；本机合成文本 Qwen 2560 维通过。本次切换 M health 200，现有 Qwen 权重就绪，回填 0e/0w。沿用生产库与白名单，无手工迁移。切换未触发真实模型调用。

- 2026-11-17（包3 SOL_R31·Sol 用途合同 v6 + 唯一 Qwen + BGE 退役，**已部署** `solr31-2752fea`（合同重生成 2752fea），配套 E `solr31-88e1cb2` 同批成对上线——她授权重启，21:34 执行；生产迁移 650/650 事件+481/481 words 全 Qwen、purge 599 行 BGE 向量、生产 BGE 权重已删；health 200、`[semantic] qwen ready`+回填 0e/0w）：prepare 计划合同升级——queries 增 `need_kind/need`、`time_hint/speaker` 下沉查询级（计划级退役）、新增可选 `covered_context`（E 下传本窗已读最小投影进 JEV state.already_in_context 与缓存身份）；跨字段校验 route↔need_kind/mixed 两类（SCHEMA_VIOLATION）。检索按查询用途路由；R04 原文补查锁定已满足赢家（locked_refs，不做全池来源赛马）。JEV 模板 v6_r31（用途级满足/已读增量/互补/短句背景/连续情绪边界；purpose-v2-r31 进合同指纹换缓存键）。**Qwen3-Embedding-4B 成唯一文字语义模型**：BGE 分支/fastembed+onnxruntime 依赖/仓内权重全退役（无回退无双栈）；qwen_embed 单实例 RLock+status/warmup 真实向量校验；lifespan 后台预热+回填；hold/update_text 提交后 after_write 增量接线；查询路径零隐式补嵌（REINDEX_BUDGET=0，缺失以 pending 哨兵如实暴露）。新增 `scripts/migrate_qwen_embeddings.py`（幂等迁移+--purge-bge）——隔离副本演练：**650/650 事件+481/481 words 全覆盖（新嵌 626+457），purge 清 599 行 BGE 向量**；D07 真实语义区分 0.76 vs 0.21。定向测试 385+ 全绿（11 个测试文件迁移到查询级字段/Qwen fake 世界；新增 test_surface_r31_need_and_lock 9 例）。生产未动：env 仍 local_bge_zh、DB 未迁移——发布时须成对切 qwen3e4b+迁移+重启（见 E 仓 docs/reports/SOL_RECALL_R31_20261116/DEPLOYMENT_STATUS.md）。

- 2026-11-18（北京时间，已部署）M 实现 `ad8713b`、合同 `82b8eb4`，配套 E 实现 `f6ed464`。M 将一次来源判断的全部段及回执放在同一事务中提交，并向 E 日历提供按事件发生日统计的有效桶和缺原文数。现有 builtin 白名单增加只读 `memory.calendar`，共 56 项。上线时 M 健康检查和 E 就绪检查均返回 200。生产 11 月月格逐日对账一致，11 月 17 日共 3 个桶，其中 2 个缺原文。E 上线记录为 `c18d316`。

- 2026-11-10（RR4 配套·完整排除+撤销粒度，未部署）：**W2e** `memory.surfacing.prepare` 合同 `excluded_source_ids` 去 maxItems=64、`_validated_excluded_ids` 不截断、`source.search` exclude 分块 NOT IN（500/块 AND，逻辑=全集）——封存集 >64 仍完整排除且无关记忆正常浮现（新验收 test_exclusion_full_set_beyond_64，70 排除+保留项双断言）；**W4** `_archived_marks_for` 改两步——live 行按本页消息取、撤销事实按 archive_id 跨消息查（json_extract，分块）——撤销按存档粒度对全部成员生效，翻页不再改变标记（test_revoke_fact_is_archive_scoped_across_pages：撤销行只落 m2，只含 m1 的分页同样无标记，与总览一致）。合同重生成 108 项（E 副本同步）。配套 E RR4 批。
- 2026-11-10（生产 FTS 重建执行，**仅数据、未部署代码**，她授权"第一个先做"）：`reindex_search_docs` 对生产库重建文本投影——旧 ingest 换代删除的 **4214 条旧版消息 FTS 行**补回（38722→42936，与带正文消息数一致；缺口清零）。隔离副本预演先行（普通检索 5 词逐条一致、旧版仅固定集可见），生产执行前 VACUUM INTO 备份 `~/Backups/20261110-pre-fts-reindex/mariposa.sqlite3`（182MB），执行后普通检索 3 词逐条一致、固定集样本命中、M health 200 无重启。旧版查询代码（album-master-8d13f65）本就过滤 live_superseded——新增行对生产行为无影响，供部署后的存档固定版检索消费。另核实：生产 conversation_archives 0 行、7 条 observation 均为 oído 语音观察——存档投影存量回填为空操作，未写无人使用的回填脚本。
- 2026-11-10（三轮整改 F2/F3 配套上线，`45f8a06`+合同`b1752b0`，**已部署** `album-rr-b1752b0`，她授权自检后切生产）：**F2 固定版本检索**——`source.search` 的 include_ids 显式固定集内已发布历史修订可见（普通查询仍只看当前版 live_superseded=0）；`source_fts/source_search_docs` 不再随修订换代删除（未发布失败批清理规则不变；合同 include_ids 描述同步+重生成 108 项，E 副本同步）。**F3 读面统一**——存档总览与消息标记统一**撤销终态**折叠（撤销后迟到创建不复活；先按 archive_id 归并全部 observation 再分页，不再预截 400 行）；get_conversation/get_message 新增后端派生 `archived_marks`（不经 20 行展示截面），前端改读派生标记不再按到达顺序折叠。新增 test_source_pinned_revisions + test_source_archives_overview 扩展（7 项全过）；source 相关批次 93+70+24 passed；上线自检全量 1549 过/13 存量（改动前提交复现）。部署：start.sh 改向+kickstart，release 含新 dist（index-Ubhwjrue.js 已核对），health 200。配套 E `album-rr-236bee3` 同批。
- 2026-11-09（复审二轮 RR3/RR5 配套，`af60c87`+合同`901cdee`，未部署）：存档撤销投影 latest-wins（E 删档推 conversation_archived_revoked，总览与"已存档"标记同口径撤下）；合同重生成 source_commit=8d13f65（108 项，E 副本同步）。
- 2026-11-09（相册整改 R5/R6 配套，`8d13f65`，未部署）：R6 双标记（原文消息"已存档"独立标记，E observation 投影数据源）+无截图存档总览（source.archives.list 按 archive_id 归并+原文页存档区跳转，V2 schema/合同同步）；**R1 修复（df509bf 引入）**：get_conversation 的 attachments_meta 读取在 db 连接关闭后执行——一调用即崩，已移进连接存活期（503 重启后原文页依赖此修复）；conftest 补清 source_message_attachments_meta（隔离缺口）。测试批次全绿（含新增 test_source_archives_overview 全链）。配套 E `20e2917`。
- 2026-11-06（四仓复审三批，已部署——G4 批 `unified-20261107-7c16a8e`，现随 `af0ed5b` 在线）：RM01（`f1f6908`）I 写链身份载荷唯一实现收进领域（create/revise/restore `*_payload_from_request`，content strip 只在此发生）——业务写入与 transport 崩溃恢复共用同一份，真实 SIGKILL+60 秒 stale 门后同请求恢复原成功（不再 409 误报）；MT-05 同批暂存启动收尾（lifespan 出口回收失主字节，重启即回收不等 TTL）。RM02（`7c16a8e`）合同重生成（I 三写 schema 含 operation_id，export --check 过）并同步 E 副本。

- 2026-11-08（PLAN_NOT_FOUND 契约小修，`af0ed5b`，**已部署** `~/Projects/mariposa-releases/plan-not-found-af0ed5b`，2026-11-08 林石见裁定）：memory.hold 的 plan_ids 绑定失败从裸 NOT_FOUND 独立成码 PLAN_NOT_FOUND 并带 detail.invalid_ids（全部无效 id）；不自动建 plan、不静默丢弃、同事务整回滚。单测四场景（真实/伪造/无 plan_ids/混绑回滚）9/9；unit 全量 1542 passed（13 失败经 stash 对照证实为存量）。生产实测：伪造 plan id → HTTP 404 `{code:PLAN_NOT_FOUND, invalid_ids:[...]}`、零落库。配套 E `c9ec10c`（plan-not-found-c9ec10c）同批部署——E 侧 transport 透传 error.detail + 薄转译 `{error_code,invalid_ids,fix}`。

- 2026-11-04（已部署 `db3669f`，发布目录 `~/Projects/mariposa-releases/memory-autonomy-20261104-db3669f`）：P1 `223e087` 修公开 trace 深度与计划链接读取；P2 `0d684d0` 修正式原文证据、JEV 缓存身份、最终交付回执与详情读取（runtime 19）；P4 `c52739d` 扩展既有共享合同导出及可操作结果，生成制品 `db3669f`。两仓隔离 HTTP 与针对性验证通过；16 个正式记忆相关表与发布前恢复点一致，未做真实模型试验。配套 E `8bbb246` 已发布；完整证据在本轮 E 的 `docs/reports/MEMORY_AUTONOMOUS_TOOLS_20261104.md`。

- 2026-10-27（**已部署并重启**，代码 `7d0e002`，发布目录 `~/Projects/mariposa-releases/voice-backend-20261027`）：幂等附件补同步及精确消息读取附属信息已上线；正式库迁移到 v42，health 为 200。原归档 worker 保持角色/stream 范围不变，仅在 `source.ingest`、`source.ingest.status` 之外增加 `source.attachments.sync`；沿用原令牌。隔离写后读和四仓联合验证通过，本次上线只核对健康/版本/权限，未触发真实 JEV。回退资料：`~/Backups/pre-voice-backend-20261027-160943`。

- 2026-10-23（隔离审计，代码 `aaf4cfe`，**她批已切生产**：发布目录 `surfacing-audit-20261023`，runtime 迁移 17（surface_judge_ledger 扩展）离线验证后于生产生效、账本零行无损；pytest 221 复跑全绿）：同轮总期限/修订绑定、逐 HTTP JEV 次数与金额预占、上海日界、当前许可复核及原文错误语义；221 项定向测试通过，4 事件真实组件 HTTP 与 2 次真实 JEV 样本另列。[合同、费用依据与边界](docs/reports/SURFACING_AUDIT_20261023.md)。

- 2026-10-21（已部署）：三级记忆读取，首层保留一个 memory_ref，普通详情不带来源纠错元数据；关系/原文可直接读取，沿用同桶原文链路。代码 E `9a81173` / M `5c8a816`，数据与缓存指纹不变。[验收、兼容与回滚](docs/reports/THREE_TIER_MEMORY_PRODUCTION_20261021.md)。

- 2026-10-21（已部署并核验）：模型输出白名单、MCP 默认单份 JSON、按需工具和发生日期修复；固定版本在 Projects 发布目录运行。历史/缓存指纹一致，零 OR 验证请求。[部署、路径故障恢复与回滚](docs/reports/MODEL_OUTPUT_PRODUCTION_20261021.md)。

- 2026-10-21（代码 `7dca70b`，82 项专项测试通过，未部署）：MCP 默认只返回一份完整 JSON；结构化 single / 旧 dual 显式协商，保留召回引用与状态操作链。[合同与兼容说明](docs/contracts/model-output-whitelist.md)。

- 2026-10-21（代码 `a014216` + 缓存兼容 `4541656` 已验证，未部署）：模型结果字段白名单；保留操作引用、并发版本与业务正文，修复发生日期被置信度置空。[输出合同与边界](docs/contracts/model-output-whitelist.md)。

- 2026-10-21（代码 `5981508` 已验证，待部署）：新窗按需工具定义，旧窗持久冻结；记忆模型视图去除内部元数据。[实现与验证](docs/reports/DEFERRED_TOOLS_MODEL_VIEW_20261021.md)。

- 2026-10-21（代码 `6267df3` 已验证，待部署）：JEV v4语义输入去重，注入仅date/text，后台引用支持同桶全量；OR通道准入限制保留。[实现、验证与状态纠正](docs/reports/JEV_SEMANTIC_PROJECTION_20261021.md)。

- 2026-10-21（已开启并核验）：JEV自动浮现，代码 `af2dbbe`；窗口/轨迹与JEV缓存哈希保持不变，零OR验证请求。[生产入口与回滚](docs/reports/JEV_SURFACING_ACTIVATION_20261021.md)。

- 2026-10-21（工作树，未部署）：JEV 缺 chunk 结束块的完整响应严格恢复，零补发、缓存规则不变。[原因与验证](docs/reports/JEV_INCOMPLETE_READ_20261021.md)。

- 2026-10-21（工作树，未部署）：JEV 同轮浮现校准、15秒总预算及编辑重发新修订任务；缓存前缀不变。[验证说明](docs/reports/JEV_SURFACING_CALIBRATION_20261021.md)。

宿主用户与char的记忆与原文应用。

## 2026-10-19 · EST_MARIPOSA_AUTO_SURFACING_V1（自动浮现四能力，默认关）

- 新增 `backend/mariposa/surfacing/`（prepare/validate/check 编排+严格选择+两阶段 TypeSafe judge 适配+运行库 store）与 `retrieval/candidate_service.py`（候选生成从 recall/service 等价提取，主动 recall 反向 import——单一候选生成接缝）；`memory/detail.py` 按桶全量详情（八段/五域/码点分页/无 view_receipt）。
- 运行库迁移 16（surface 五表）；registry 四新面 `memory.surfacing.prepare/validate/check`+`memory.detail.read`（运行时幂等隔离，契约导出已重生成 122 能力）；config `SURFACE_*` 段（`MARIPOSA_SURFACE_ENABLED` 默认关；cost cap null=有付费即 blocked）。
- 测试：新增 unit 43+integration 4 全绿；全量 unit 1283 绿/2 失败=她在途批遗留（words 惰性重建/读流上限，与本批无关已复验）。报告：estómago 仓 `docs/reports/EST_MARIPOSA_AUTO_SURFACING_V1/`。开发和测试使用独立数据根、合成数据，
不读写旧 Ombre 生产数据；当前正式数据状态不能由历史开发说明推断。

## 2026-10-31 · 自动浮现根因修复（隔离工作树，未提交、未部署）

当前修复复用来源精确读/会话reader和既有detail快照分页，退掉source-only独立SQL/offset路径；按有效修订与整次续读版本校验，来源游标可前后续页且正文整体计入字节预算。运行库新增迁移18，仅使detail snapshot的memory_id可为空，保留旧快照行。

Surface复用现有RRF融合；同轮相同用途/近文/证据已有语义判断时不重复JEV，确定性准备仍保留一次必要用途判断。补查故障/容量不足不记正常空结果，同源更完整证据可新审。JEV正文按既有event/word/source许可分别核验，合法word-only引语不强迫新增source授权；原文日期线索按其唯一原话时间解释，无法定位保留软线索。政策版本6使旧作业/缓存失效，未改变生产配置或实际调用外部模型。

验证与剩余运行边界见本任务修复记录；真实Qwen效果、线上JEV/主模型与部署均未执行，不能以离线通过替代。

## 快速开始（开发）

```bash
# 初始化依赖（首次）
python -m venv .venv
.venv/bin/pip install -r requirements.lock
# 种子 + 启动（127.0.0.1:18780；Windows 时代 .ps1 脚本已随 Mac 迁移退役删除）
PYTHONPATH=backend MARIPOSA_ROOT=<数据根> MARIPOSA_ALLOW_CREATE=1 .venv/bin/python -m mariposa.devseed
PYTHONPATH=backend MARIPOSA_ROOT=<数据根> .venv/bin/python -m uvicorn mariposa.app:app --port 18780
```

正式前端位于 `frontend/`：`cd frontend && pnpm install && pnpm build`。
网页登录使用已配置的身份密码；开发 token 位于开发数据根的
`runtime/dev_tokens.json`（不入 git），供隔离 API 测试使用。

## 测试

- 遵守 AGENTS.md 硬约束（2026-09-22 内存事故后）：pytest 分批、
  指定文件/用例、`-q -x`、前台显式超时（60/120s），禁缓存/字节码
  写入仓库；预期内存 >2GB 或 >20 分钟先确认再跑
- 2026-10-31 基线（`29b7637`，工作区全净）：**unit 1504 绿 / 0 失败 /
  6 跳过（~71s）**——surface v5 用途合同批（Sol plan 消费/按用途选择/
  原文补查/审计修复）后的新全绿基线；后续以 0 失败为对照，任何新增
  失败即回归。venv：`.venv/bin/python -m pytest tests/unit -q`。
- 2026-10-18 夜批基线：unit 1240 绿 / 2 失败（words 惰性重建移除与
  读流上限预检属原文分页在途批的既有失败，与本批无关）——本批=
  我们的话只剩原文（删 expression_kind 全链+迁移 39）+ memory.update
  就地改（版本计数器仍递进，票据防串改依赖）+ 话语新增/修改并入
  （说话人随出处、逐字核验连续片段）。该批 **已部署**（2026-10-19：
  estómago 先重启→迁移 39+mariposa 重启，451 记忆/86 话语完好；commit
  8c8f131 已 push，含她在途心情修订/原文分页同树批）

```bash
# 前台、单文件、120 秒硬超时；无字节码或 pytest 缓存写入仓库
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python - <<'PYTEST'
import os, subprocess, tempfile
with tempfile.TemporaryDirectory(prefix="mariposa-test-") as root:
    env = dict(os.environ, MARIPOSA_ROOT=root, MARIPOSA_ALLOW_CREATE="1",
               MARIPOSA_SEMANTIC_PROVIDER="", MARIPOSA_CODEX_LIVE_ENABLED="0")
    subprocess.run([".venv/bin/python", "-m", "pytest", "-q", "-x",
                    "-p", "no:cacheprovider", "--basetemp", root + "/pytest",
                    "tests/unit/test_retired_capabilities_negative.py"],
                   env=env, check=True, timeout=120)
PYTEST
```

## 浏览器回归

现行 React 前端的四条隔离流程在 `tests/e2e/library.smoke.cjs`，覆盖登录、
无日期分页、编辑读回、合法心情补标签、回忆修订与撤销留、原文搜索续页、
角色按钮、删除申请/撤回/批准和末页删除。测试只使用自动创建的合成数据根。

已有前端依赖、Playwright 与 Chromium 后运行：

```bash
.venv/bin/python -B scripts/run_browser_checks.py
```

若 Playwright 不在 Node 模块搜索路径，用 `MARIPOSA_PLAYWRIGHT_MODULE` 指定
其模块目录；若浏览器未随 Playwright 安装，用 `MARIPOSA_CHROMIUM_EXECUTABLE`
指定独立 Chrome/Chromium 可执行文件。脚本使用新的无头浏览器上下文，不使用
个人浏览器配置。默认只监听 `127.0.0.1:18881`，端口已占用时失败，不接管旧进程；
测试限时，服务器与浏览器进程结束后清理；源码和构建使用临时副本，
不会刷新当前 checkout 的 `frontend/dist`，不会重启正在运行的服务。

## 独立纪念日退役与开窗验证

2026-10-15：用户已明确退役本仓独立纪念日子系统。旧读取/输出/续页
与 est 消费均删除；升级迁移仅封存可能存在的旧行，不销毁历史。
重要日期正本复用 Superposition。记忆的 `anniversary` 分类及永久 WIDE、
长心情分页均保留。

在 est 仓运行 `python3 scripts/verify-mariposa-bootstrap.py --mariposa-repo <本仓路径>`，
用临时合成库与真实 HTTP 验证完整心情、局部失败隔离、原快照复核、失效重建、
系统告警、取消和旧段退役。普通心情失败不连带丢弃已复核的 I 与计划；
合同细节见 `docs/memory_runtime/CURRENT.md`。
旧 66 发生项联调报告只属退役前历史，不参与现行验收。未部署生产。

## 架构速览

- `backend/mariposa/` — FastAPI 后端
  - `identity/` 主体与绑定（token -> principal，服务端解析，参数不能自报）
  - `capabilities/registry.py` 统一能力注册表：HTTP / MCP / CC 共用同一 handler
  - `memory/` 保存正式记忆桶、版本与双作者日记。遗忘和恢复业务于 v1.7 退役。
  - `relations/` 五域关系（memory/I/source/plan/word）+ 纠错历史与
    领域原子写；`deletion/` 删除申请两条路径（宿主用户申请/char直删）
  - `recall/` 召回运行时（Session/预算/Round2/Raw 深搜）；
    `bootstrap/` 开窗装配；`source/` 原文层（导入/绑定/区间）
  - `retrieval/` 可检索投影 + FTS5（中文预分词）+ 查询安全编译
- `runtime/formal/mariposa.sqlite3` 正式库；
  `runtime/recall/recall.sqlite3` 召回运行库；
  `runtime/workspace/workspace.sqlite3` 辅助库（仅存 recall 运行
  相关辅助表与库身份元数据，Workspace Tasks/Lease 业务已退役）
- 普通记忆的删除按 v2.0 执行。宿主用户可申请删除（每桶累计 5 次，每日 10 次），由char审批。char也可调用 `memory.deletion.direct` 直接删除。实际删除前统一检查五域关系。日记适用独立的对称删除生命周期（自删直删、删对方需原作者审批；通用删除接口仍拒绝日记）。[双作者日记](#双作者日记)

## 边界

- 旧 Ombre（`D:\Ombre-Brain-*`）只读、不共写、不复制私人内容到本仓库
- 语义检索：provider 未配置时显式 `degraded: semantic_unavailable`，不伪造向量
- 历史独立模块 `Diary` 已退役。现行双作者日记由正式记忆域的 `memory.diary.*` 提供。
- 其他退役业务包括 letters、Home、Self、Calendar、Reminder、Moments、Quotes、Review、Candidate、Proposal、Workspace Tasks、Legacy Raw 和 Memory archive。现行能力合同由 `scripts/export_contracts.py` 从 Registry 生成。[能力合同](contracts/capabilities.v1.json)

## estómago v1.2 随机记忆本地基线

`estomago_builtin` 绑定已具备 HTTP 只读 `memory.list` 的源码规则，MCP 仍隔离该能力。绑定签发、HTTP 分页与 MCP 隔离的 3 项定向验收通过。这一批提交记录本地实现。生产绑定由其自己的发布流程维护。
