# 双作者日记与开窗 pin · 2026-11-30

本页由 `CURRENT.md` 引用，记录宿主用户本次授权的日记规则及跨仓落点。
本批是源码与隔离验收交付；实际生产版本、正式库迁移和服务重启需按
项目 AGENTS 的切生产授权流程另行执行，不能把本页当作已上线证明。

## 1. 产品规则

| 事项 | 现行规则 |
| --- | --- |
| 作者 | 宿主用户、char均可写；作者由认证身份确定，创建后不可改 |
| 写入日期 | Mari 取服务端实际写入时刻并按 Asia/Shanghai 派生日期；前端、模型不能传作者或日期 |
| 回忆昨天 | 可以在今天的正文里写昨天的事；不能设置为昨天写入，也不能从旧普通记忆改类成日记 |
| 正文与话语 | 标题、正文、可选“我们的话”；不要求给日记绑定聊天原文 |
| 编辑 | 双方沿用既有编辑权限；以 expected_version 防覆盖，原作者和创建时刻保持，修改人/时刻独立审计 |
| 历史 | 继续原位编辑，不新建正文历史；幂等回执只保存日记 ID、版本及 pin 状态，不藏旧正文 |
| 删除 | 无删除入口；通用直删、删除申请、旧申请批准以及改类绕过都在领域层拒绝 |
| 召回 | 全部日记及日记内话语不参加普通、words、语义、自动浮现；旧索引和旧票据同样无效 |
| 主动翻阅 | 双方可用日记列表和详情直接阅读；这不调用召回模型 |
| pin | 两人均可 pin 或取消任意作者的日记；全局最多 10 篇，其中宿主用户写的最多 5 篇 |
| char额度 | 不另设个人额度，仍受全局 10 篇约束；两人的日记总篇数没有新增个人上限 |
| 满额 | 明确返回额度错误；由操作者先取消指定条目，不自动顶替，不删除日记 |
| 生效窗口 | pin 集合在下一次开窗组装时读取；已经建立的窗口沿用原有冻结语义，不在聊天中途偷偷换包 |

历史记录不猜作者、不改写创建时刻。旧 diary 桶上的 memory_date 可能是旧事件日期，
日记本、首页卡片与开窗统一显示由 created_at 派生的 written_date。通用列表保留历史 memory_date 供原有消费者使用。

## 2. 正本与边界

- `memories` / `memory_versions` / 独占分类 `diary` 继续保存唯一正文正本。
- `memory_our_words` 继续保存日记中的话语；专用日记编辑接口支持按 word_id 编辑整组。
  同一话语未变时保留已有来源；内容或说话人变化时清除旧 source_ref，不能拿旧出处证明新文字。
- 正式库迁移 **47** 只新增 `diary_pins(memory_id, pinned_at, pinned_by)`。
  已在 10 月 13 日物理退役的通用 memories.pinned 不复活，没有历史标记自动迁入新 pin 集合。
- est 负责已登录用户的页面、模型工具、薄映射和既有窗口快照消费；不保存第二份可编辑日记。
- 对 pin 的操作不改变日记正文 updated_at；bootstrap 指纹直接覆盖 pin 表、日记版本和话语状态。

## 3. 公开能力与身份

| Mari 能力 | 请求要点 |
| --- | --- |
| memory.diary.list | author / pinned 可选，按写入时刻倒序分页；返回 pin_summary |
| memory.diary.get | memory_id；返回完整正文、原作者、写入日、版本、话语、pin 状态 |
| memory.diary.create | original_title / text，our_words 可选；无作者与日期字段 |
| memory.diary.update | memory_id / expected_version；标题、正文、our_words 按需修改，缺席保留 |
| memory.diary.pin | memory_id / pinned；true 选入、false 取消 |
| memory.diary.owner.create/update/pin | 仅 est 用户页面的可信宿主映射；MCP 发现与执行都拒绝 |

“我们的话”每条使用 speaker（qiaosheng / jiaming）和 text；编辑已有条目带 word_id。
日记的原作者与话语中的说话人是两个不同字段，不能混用。

est 继续使用已有 estomago_builtin 服务绑定。owner 专属能力要求：

1. est 先通过用户认证及写请求 Origin 校验。
2. 请求不能携带 actor / author / created_at / memory_date。
3. Mari 在幂等重放之前检查可信 entry_source 与非空能力白名单的显式授权。
4. handler 固定以 qiaosheng 写入，审计同时保留原服务主体与 binding_id。

MCP 的三个日记写工具都要求传 `idempotency_key`，与旧客户端的传输键指向同一次操作。HTTP 继续接受原有信封或请求头中的键。
模型只调用普通日记能力，身份保持 jiaming。服务绑定不能通过 MCP 调用 owner 能力。
正式发布时沿用 `scripts/update_estomago_builtin_allowlist.py` 同步能力；
`issue_estomago_hold_token.py` 已从该脚本导入同一份白名单，不新增凭据正本。

## 4. est 映射

- `GET /api/v1/calendar/diary`、`GET /api/v1/calendar/diary/:id`：现有阅读链扩展 pin 过滤。
- `POST /api/v1/calendar/diary`：用户写日记。
- `PATCH /api/v1/calendar/diary/:id`：用户修订。
- `POST /api/v1/calendar/diary/:id/pin`：用户选入或取消。
- 写请求带稳定 Idempotency-Key；超时保留草稿并以原键、原内容重试，不能换键再建一篇。
  两端编辑器在结果未知时保留已提交内容和原键。确认请求被限流时，继续以原键确认。
  首次提交收到 413 时可缩短草稿再保存。确认期间，Mari 对该键的事务回滚证明
  （错误详情的 `diary_operation_status=not_committed`）允许重新编辑。
  已完成但正本后来变化的回执可按 memory_id 读回现有日记，保留草稿对照，后续修改仍写回同一篇。
- 模型工具是 `diary_read` / `diary_write` / `diary_pin`，放在现有按需工具目录；
  同一轮可经 tool_catalog / tool_define 加载，沿用既有工具生命期。
- 业务 schema 从 Mari 导出的 `contracts/capabilities.v1.json` 同步，est 不维护另一份日期或作者规则。

## 5. 召回与开窗

召回资格统一在候选池评分及 Top-K 前排除 diary；写入、更新及重建不为日记生成文本/向量索引。
旧索引存在也不会使日记复活。旧召回回执及 detail_ref 在读取时复核，直接日记阅读保持可用。
est 的心跳每日记忆候选与已抽条目复核同样排除日记，不能借抽卡自动取回未 pin 的日记。

所有 profile 的近三日 memory_days 首包、计数和续页排除 diary。
只有 estomago profile 增加 `diaries` 段，读取 active 且已选入 diary_pins 的日记：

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

日记列表续页使用 section=diaries 和 diaries_offset；正文与话语复用 section=memory_item。
首包和所有续页共用快照与 24 KiB 信封限制。单篇长日记按实际字节分页，不新增长度截断规则。
话语续页按原话条目索引与条内 Unicode 码点偏移拼接，同一说话人的分组数不能代替条目数。
est 在现有开窗期限内续取并最终复核快照；取得不全会显式标缺口，不把半篇冒充完整。
pin、正文或话语变化会使旧快照失效；同一已冻结窗口不会因稍后的编辑悄悄换内容。
尚未成功建窗的 pending 缓存不属于已冻结窗口；重试建窗会重新读取当前 pin 集合。

## 6. 生命周期和并发

- 新日记、话语和审计同事务写入；创建失败不留下半篇。
- 编辑的版本校验、话语增删与排序、正文更新、审计都在同一事务。
- pin 以 BEGIN IMMEDIATE 串行计数和写入；按原作者统计 5 篇额度，不按点击 pin 的人统计。
- 带键的日记写入在同一个正式库事务中完成查重、正文或 pin 变更、审计与身份指针回执。
  事务中断时全部回滚。已提交的操作可按原键读回，版本或 pin 已改变时返回 OPERATION_REPLAY_STALE。
  旧版已有的 completed 回执继续生效，缺少结果证据的旧 running 记录保留待核实。
- 不增加后台补写、异步重试队列或新的模型调用。失败沿用既有有界请求与错误反馈。

## 7. 验收入口

Mari 专项：`test_diary_authoring.py`、`test_diary_recall_exclusion.py`、`test_diary_bootstrap.py`；
回归包含原有 bootstrap、words recall、memory detail、日历作者、分类及删除链。
est 使用真实日记前端 DOM 回归、工具目录与分页测试，以及
`tests/integration/calendar-cross-repo.test.ts` 的独立 E/M/S HTTP 联调。

所有验证使用临时数据与受控供应商，不访问真实聊天或付费模型。具体本批结果与提交号记录在两仓 README。
