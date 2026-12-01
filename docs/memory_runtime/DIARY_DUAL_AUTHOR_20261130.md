# 双作者日记与开窗 pin · 2026-12-01

本合同已于 2026-12-01 15:30 PST 切入生产。当前版本为 Mariposa v52 与 est 聊天库 v100。两仓开发与生产基线见各自 README。


### 日记写操作回执与历史创建事实

Mari 在同一写事务中持有正本、申请及原操作键。创建、编辑、pin、自删、申请、决定和撤回分别有输出合同。两个网页与 est 模型使用由 Mari 随能力合同导出的同一个回执校验器。申请首包与原键确认都从同一申请构造，返回当事人、申请 ID、目标日记、状态及正本当前是否已删除。持久幂等记录只保存指针。原键查不到记录仍是待确认。

两个网页使用同一份日记操作状态机。首次发送前按各自实际信封检查字节数，收到不完整回包时冻结原身份、原键与原请求。确认时先查回执，只有明确返回未知才可重送原请求，后续 413 只允许小回执核实。

v51 为仍在库且原作者可核实的旧通用日记补记创建事实，使用原 ID 与原创建时间。日记提醒始终取这条事实。因此删除正本后，原提醒仍能打开，正文入口如实返回已删除。此前无可信记录的历史删除不会据猜测补造。v50 的纯文字心情和原文解绑规则继续生效。

## 1. 产品规则

| 事项 | 现行规则 |
| --- | --- |
| 作者 | 宿主用户、char均可写；作者由认证身份确定，创建后不可改 |
| 写入日期 | Mari 取服务端实际写入时刻并按 Asia/Shanghai 派生日期；前端、模型不能传作者或日期 |
| 回忆昨天 | 可以在今天的正文里写昨天的事；不能设置为昨天写入，也不能从旧普通记忆改类成日记 |
| 正文、心情与话语 | 标题、正文、可选心情文字 `mood`（≤200 字符）、可选“我们的话”；话语独立于聊天原文 |
| 编辑 | 仅原作者可编辑自己的同一篇日记；以 expected_version 防覆盖，原作者和创建时刻保持，修改人/时刻独立审计；`mood` 传空串清空、缺席保留 |
| 历史 | 继续原位覆写，不新建正文历史，且更新时清理可能遗留的历史多版本行（`memory_versions` 只留当前版）；幂等回执只保存日记 ID、版本、pin 与删除结果指针，不藏旧正文 |
| 已读与未读 | 双向对称按阅读者记录（`diary_reads`）：写完与修改对操作者本人算已读，对另一方初始未读；编辑不把对方的已读翻回未读；用户网页与模型按各自身份隔离统计已读 |
| 删除 | 对称删除生命周期（专用 `memory.diary.delete*` 能力）：删自己写的日记直接物理删除（同事务清 `diary_pins`/`diary_reads`/`diary_moods`/子表与索引）；删对方写的日记须填 `reason` 发起申请，由原作者 `approve` 物理删除或 `reject`（必填 `rejection_reason`），发起方可 `withdraw`；通用 `memory.deletion.*` 与改类绕过继续拒绝日记 |
| 召回 | 全部日记及日记内话语不参加普通、words、语义、自动浮现及普通记忆心跳；旧索引和旧票据同样无效 |
| 主动翻阅 | 双方可用日记列表和详情直接阅读，不调用召回模型；模型侧默认先拿新未读标题与写入日（`author=jiaming` 或 `pinned=true` 给目录），选定后再取正文/心情/我们的话并自动标记已读 |
| 心跳隔离 | 日记不混入普通 `memory` 心跳；est 新增独立 `diary` 心跳源（从全部日记抽卡、64 KB 上限、抽卡绑定不标已读、发送后对char标已读） |
| 日历同步 | `memory.diary.calendar` 按上海 `written_date` 聚合月/日日记，包含心跳期间写入的日记，供日历页展示小图标与当日详情 |
| pin | 两人均可 pin 或取消任意作者的日记；全局最多 10 篇，其中宿主用户写的最多 5 篇；开窗携带完整数据（标题、写入日、心情、正文、我们的话） |
| char额度 | 不另设个人额度，仍受全局 10 篇约束；两人的日记总篇数没有新增个人上限 |
| 满额 | 明确返回额度错误；由操作者先取消指定条目，不自动顶替，不删除日记 |
| 生效窗口 | pin 集合在下一次开窗组装时读取；已经建立的窗口沿用原有冻结语义，不在聊天中途偷偷换包 |

日记本、首页卡片、日历与开窗统一使用由 created_at 派生的 written_date。v50 将旧日记的 memory_date 同步为同一上海自然日，并清理旧事件区间。

## 2. 正本与边界

- `memories` / `memory_versions` / 独占分类 `diary` 继续保存唯一正文正本。
- `memory_our_words` 继续保存日记中的话语；专用日记编辑接口支持按 word_id 编辑整组。
  话语沿用稳定 ID、说话人、文字和顺序。旧 source_ref 随迁移解除。
- 正式库迁移 **47** 新增 `diary_pins(memory_id, pinned_at, pinned_by)`。
  已在 10 月 13 日物理退役的通用 memories.pinned 不复活，没有历史标记自动迁入新 pin 集合。
- 正式库迁移 **48** 新增三张日记专用表：
  - `diary_moods(memory_id, mood, updated_at, updated_by)`：轻量自由心情（与普通记忆单作者 `memory_moods` 解耦，读侧兼容旧 `memory_moods` 回退）。
  - `diary_reads(memory_id, reader, read_at)`：双向对称已读表（按 `qiaosheng` / `jiaming` 各自记录）。
  - `diary_deletion_requests(request_id, memory_id, requester, approver, reason, status, created_at, decided_at, rejection_reason)`：删对方日记的审批状态正本。
- `deletion/service.py` 的 `_SUB_TABLES` 同步覆盖 `diary_pins`、`diary_reads`、`diary_moods`，保证日记物理删除不留孤儿行。
- 迁移 **49** 为原作者明确的历史日记补作者自读，保留已有阅读时间。仅对旧日记清理事件原文区间、绑定成员、绑定与话语的 `source_ref`。保留话语 ID、说话人、文字、原始聊天消息和普通记忆桶的绑定。est 的自动来源任务也会跳过日记。
- v50 追加清理可能残存的日记绑定和旧心情标签，保留原心情文字。通用的日记创建、编辑、心情、来源绑定和话语改绑入口已收窄。
- 作者待核实的日记仍可翻阅。编辑、自删和批准删除需要可核实的原作者。普通记忆桶沿用 v2 权限和五域关联检查。
- est 负责已登录用户的页面、模型工具、薄映射、独立日记心跳源和既有窗口快照消费；不保存第二份可编辑日记。
- 对 pin 的操作不改变日记正文 updated_at；bootstrap 指纹直接覆盖 `diary_pins`、`diary_moods`、日记版本和话语状态。

## 3. 公开能力与身份

| Mari 能力 | 请求要点 |
| --- | --- |
| `memory.diary.list` | `author` / `pinned` / `unread_only` 可选，按写入时刻倒序分页；references_only 仅投影稳定的创建事实；宿主 HTTP 返回 `pin_summary` 和当前阅读者的 `unread` |
| `memory.diary.get` | `memory_id`、`mark_read`（可选，默认 `true`）；返回完整正文、自由心情、原作者、写入日、版本、话语、pin 与已读状态 |
| `memory.diary.calendar` | `period`（YYYY-MM 或 YYYY-MM-DD，上海时区）聚合日记条目，含心跳写入；仅宿主 HTTP 可用，MCP 屏蔽 |
| `memory.diary.create` | `original_title` / `text`，`mood` / `our_words` 可选；无作者与日期字段；写完自动对作者标已读 |
| `memory.diary.update` | `memory_id` / `expected_version`；标题、正文、`mood`、`our_words` 按需修改，缺席保留；修改对操作者标已读且不重置对方已读 |
| `memory.diary.pin` | `memory_id` / `pinned`；`true` 选入、`false` 取消 |
| `memory.diary.delete` | `memory_id`、`reason`（删对方必填）；自删物理直删，删对方建审批申请 |
| `memory.diary.delete.list` | `status` / `memory_id` / `role`（`all`/`approver`/`requester`）；查询删除审批列表 |
| `memory.diary.delete.decide` | `request_id`、`decision`（`approve`/`reject`）、`rejection_reason`（拒绝必填）；仅原作者可审批 |
| `memory.diary.delete.withdraw` | `request_id`；发起方撤回 `pending` 申请 |
| `memory.diary.owner.{list,get,create,update,pin,delete,delete.list,delete.decide,delete.withdraw}` | 仅 est 用户页面的可信宿主映射（读写均以 `qiaosheng` 身份执行，保证已读态与删除审批身份不与模型串用）；MCP 发现与执行均拒绝 |

“我们的话”每条使用 speaker（qiaosheng / jiaming）和 text，编辑已有条目带 word_id。更新时省略 `our_words` 会保留原话，显式提交 `[]` 会清空。网页取得带稳定 ID 的完整话语后，才可提交整组修改。
日记的原作者与话语中的说话人是两个不同字段，不能混用。

est 继续使用已有 estomago_builtin 服务绑定。owner 专属能力要求：

1. est 先通过用户认证及写请求 Origin 校验。
2. 请求不能携带 actor / author / created_at / memory_date。
3. Mari 在幂等重放之前检查可信 entry_source 与非空能力白名单的显式授权。
4. handler 固定以 qiaosheng 身份读写，审计同时保留原服务主体与 binding_id。

MCP 的日记写工具（`create`/`update`/`pin`/`delete`/`delete.decide`/`delete.withdraw`）都要求传 `idempotency_key`，与旧客户端的传输键指向同一次操作。HTTP 继续接受原有信封或请求头中的键。
模型只调用普通日记能力，身份保持 jiaming。服务绑定不能通过 MCP 调用 owner 能力或 `memory.diary.calendar`。
导出能力合同 `contracts/capabilities.v1.json` 共 **132 项**能力（与 est 逐字节一致）；正式发布时沿用 `scripts/update_estomago_builtin_allowlist.py` 同步白名单，`issue_estomago_hold_token.py` 已从该脚本导入同一份白名单，不新增凭据正本。

MCP 与 est 模型工具都分两步翻阅。默认列表只给未读目录的标识、标题、作者、上海写入日及分页游标。查char自己写的或已 pin 的日记默认给完整目录。MCP 可传 `unread_only=false` 查历史。详情返回版本、正文、可选心情及话语并记char已读。宿主可以用 `mark_read=false` 做交付前校验。新版列表游标携带 `created_at` 和 `memory_id`，翻页期间上一页末篇被删也能继续。

## 4. est 映射

- `GET /api/v1/calendar/diary`：映射到 `memory.diary.owner.list`，支持 `author`、`pinned`、`unread_only` 与游标分页。
- `GET /api/v1/calendar/diary/:id`：映射到 `memory.diary.owner.get`（支持 `mark_read=false`）。
- `POST /api/v1/calendar/diary`：用户写日记（`owner.create`）。
- `PATCH /api/v1/calendar/diary/:id`：用户编辑自己写的日记（`owner.update`）。
- `POST /api/v1/calendar/diary/:id/pin`：用户选入或取消（`owner.pin`）。
- `DELETE /api/v1/calendar/diary/:id`（兼容 `POST /api/v1/calendar/diary/:id/delete`）：用户删自己日记直删、删对方日记发起申请（`owner.delete`）。
- `GET /api/v1/calendar/diary/delete-requests`、`POST /api/v1/calendar/diary/delete-requests/:requestId/{decide,withdraw}`：查询、审批与撤回删除申请（`owner.delete.{list,decide,withdraw}`）。
- 写请求带稳定 Idempotency-Key。两端按实际 JSON 信封的 UTF-8 字节数预检，并在页面内保留待确认原稿和原键。
- 小回执通过 HTTP `?diary_receipt=1` 查询原能力的原键，est 映射到 `POST /api/v1/calendar/diary/operation`。查询复核原权限，只读取原有幂等表。缺失或进行中的回执仍是待确认。已回滚的业务拒绝在原键下落终态。
  两端编辑器在结果未知时保留已提交内容和原键。确认请求被限流时，继续以原键确认。
  首次提交收到 413 时可缩短草稿再保存。确认期间，Mari 对该键的事务回滚证明
  （错误详情的 `diary_operation_status=not_committed`）允许重新编辑。
  已完成但正本后来变化（含后续已物理删除）的回执返回 `OPERATION_REPLAY_STALE`；未删除时按 memory_id 读回现有日记对照，已删除时返回 `deleted: true`。两个编辑器允许复制和关闭该草稿。删除申请、审批与撤回重放返回申请的当前状态和正本是否仍在。
- 模型工具是 `diary_read` / `diary_write` / `diary_pin` / `diary_delete`，沿用 est 的常驻与按需目录；
  同一轮可经 tool_catalog / tool_define 加载，沿用既有工具生命期。`diary_write`（含 `our_words[].text`）与 `diary_delete`（`reason`/`rejection_reason`）受 `PROSE_FIELDS` 字面汉字守卫保护，拦截 `\uXXXX` 转义防形近字。
- 业务 schema 从 Mari 导出的 `contracts/capabilities.v1.json` 同步，est 不维护另一份日期或作者规则。

## 5. 召回与开窗

召回资格统一在候选池评分及 Top-K 前排除 diary；写入、更新及重建不为日记生成文本/向量索引。
旧索引存在也不会使日记复活。旧召回回执及 detail_ref 在读取时复核，直接日记阅读保持可用。
est 的普通 `memory` 心跳候选与已抽条目复核继续排除日记，不能借普通记忆抽卡自动取回日记；心跳按实际提供方交付凭据标读，预算不足、渲染和发送前复核均保留未读。已交付而 Mari 暂不可用时，est 通过持久待办恢复标读。日记心跳由独立的 `diary` 心跳源（`mariposa:diary:<id>`，64 KB 上限，与 `memory` 心跳隔离）单独提供。

所有 profile 的近三日 memory_days 首包、计数和续页排除 diary。
只有 estomago profile 增加 `diaries` 段，读取 active 且已选入 diary_pins 的日记，每项携带完整标题、写入日、自由心情 `mood`、正文与 `our_words`：

```json
{
  "diaries": {
    "items": [],
    "count": 0,
    "total": 0,
    "limit": 10,
    "qiaosheng_limit": 5,
    "next_cursor": null
  }
}
```

日记列表续页使用 `section=diaries` 和 `diaries_offset`。正文、话语及超长的旧版心情共用 `section=memory_item`。新写入的心情上限为 200 个 Unicode 字符。
首包和所有续页共用快照与 24 KiB 信封限制。单篇长日记按实际字节分页，不新增长度截断规则。
话语续页按原话条目索引与条内 Unicode 码点偏移拼接，同一说话人的分组数不能代替条目数。
est 在现有开窗期限内续取并最终复核快照；取得不全会显式标缺口，不把半篇冒充完整。
pin、自由心情、正文或话语变化会使旧快照失效；同一已冻结窗口不会因稍后的编辑悄悄换内容。
尚未成功建窗的 pending 缓存不属于已冻结窗口；重试建窗会重新读取当前 pin 集合。

## 6. 生命周期和并发

- 新日记、心情文字、作者自读、话语和创建事实同事务写入。est 现有新动态采集器按首次创建登记另一方的提醒。普通编辑保持提醒状态。
- 编辑的版本校验、自由心情更新、话语增删与排序、正文原位更新（同步清历史多版本行）、操作者自读、审计都在同一事务；不重置对方已读态。
- pin 以 BEGIN IMMEDIATE 串行计数和写入；按原作者统计 5 篇额度，不按点击 pin 的人统计。
- 删除：自删与审批通过的 `approve` 在单事务内物理删除主行及 `diary_pins`/`diary_reads`/`diary_moods`/全部子表并记录审计；删对方建申请与撤回/拒绝同样同事务提交。
- 带键的日记写入在同一个正式库事务中完成查重、正文/pin/删除变更、审计与身份指针回执。
  事务中断时全部回滚。已提交的操作可按原键读回，版本、pin 变化或目标日记后续已物理删除时返回 `OPERATION_REPLAY_STALE`（删除态附 `deleted: true`）。
  旧版已有的 completed 回执继续生效，缺少结果证据的旧 running 记录保留待核实。
- 正文写入沿用有界请求和原键确认。仅对已有提供方交付凭据的心跳日记，est 复用现有 outbox 与维护周期向 Mari 补记已读。

## 7. 验收入口

Mari 的迁移、删除和模型合同回归见 `tests/unit/test_diary_v49.py`。其他专项包括 `test_diary_audit_enhancements.py`、`test_diary_authoring.py`、`test_diary_recall_exclusion.py`、`test_diary_bootstrap.py`、`test_schema_single_source.py`、`test_calendar_unified_20261127.py`；
回归包含原有 bootstrap、words recall、memory detail、日历作者、分类及删除链。
est 使用真实日记前端 DOM 回归（`calendar-audit-remediation.test.ts`）、字面汉字守卫（`tool-literal-han.test.ts`）、心跳隔离（`heartbeat-diary-exclusion.test.ts`）、日历注册（`exec-v1-wp6-calendar.test.ts`）、工具目录与分页测试，以及
`tests/integration/calendar-cross-repo.test.ts` 的独立 E/M/S HTTP 联调。

所有验证使用临时数据与受控供应商，不访问真实聊天或付费模型。具体本批结果与提交号记录在两仓 README。

## 编辑草稿与审批查询

网页按原稿与当前输入的差异生成更新参数。只改标题时保留正本正文的缩进和换行。版本冲突后，未动字段采用刚读取的版本，已修改字段保留在草稿中供对照。

`memory.diary.delete.list` 及其 owner 映射可用 `request_id` 精确查询参与者的申请。列表返回 `next_cursor`，含不可变的 `created_at` 与 `request_id`，每页最多 200 条。终态申请保留在原查询中，`deleted` 表示当前日记正本是否已删除。v52 为这一排序增加索引。
