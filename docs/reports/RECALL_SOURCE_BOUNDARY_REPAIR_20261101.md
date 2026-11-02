# REPAIR_REPORT · Mariposa × estómago 历史来源边界修复

任务稿：GLM_RECALL_SOURCE_BOUNDARY_REPAIR_20261101.md（v1.0）
执行者：GLM（ZCode 会话，2026-11-01）
状态标记：[A 取证完成] → [B 适配决策完成] → [C 实现] → [D 回归] → [E 交付]

---

## 一、修改前取证（Phase A）

### 1. 基线（A1）

| 位置 | 版本 | 状态 |
|---|---|---|
| maripago 仓库 `~/Projects/mariposa` | `main@9c08e17` | 工作树干净（取证时） |
| mariposa 运行快照 `~/Projects/mariposa-releases/surfacing-v5-20261031-9c08e17` | 与 9c08e17 源码一致（diff 仅 `__pycache__`） | **故障时（05:11Z）与现在运行同一份代码**，进程 2026-11-01T04:17Z 起（env 已含 raw=1/预算 1000/5 刀） |
| estomago 仓库 `~/Projects/estomago` | `main@71e260f` | 干净 |
| estomago 运行快照 `surfacing-sdk-20261031-9eca610` | 故障时（05:11Z）为**原始快照代码**（当时宿主进程 04:17Z 起，仅配置变更）；同会话后续的 SDK 传图改动（supervisor/sdk-host-query/sdk-history/runner）均晚于故障且不触及浮现链 | 代码改动未提交、仅在工作树（快照目录非 git） |

故障三版本不混写：故障前版本 = 上述两快照原始态；raw/预算调整后版本 = 同代码+新 env（正是故障时）；当前工作树 = 故障时代码 + estomago 传图改动（与本修复无关）。

### 2. 已证实事实（A2，全部有原始记录）

**触发与同步时序**：
- 触发消息 `msg_mvxdhl6eb859c25b270f7937` rev1，正文"想咬你一口！……口欲期，我以前和你说过的我的这种心情"，job `sfj_mvxdhl6…` 创建于 2026-11-01T05:11:41.944Z（estomago `surfacing_jobs`）。
- 网关同步收据（estomago `source_sync_receipts`）：`msg_mvxdhl6…/r1 → sm_d9756285ddff4404`，committed_at **05:11:42.019Z——消息创建后 77ms 已入 mariposa source 层**。M 侧 `source_messages` 行：provider=estomago，provider_conversation_id=esc-505328…，provider_message_id=esm-cbd3d485…，occurred_date=2026-11-01。发生时间与入库时间未被混用（两列分开），但**入库即可检索，无任何资格边界**。

**Sol 与计划**：Sol（gpt-6.1-sol）判 `recall`（route=words、breadth=single、keywords=[口欲期,咬]），basis 见 job 行。Sol 输入=当前消息+有界近文（3 条用户消息窗），未吃后台状态。计划经 `planForMariposa` 原样进 M。

**检索各层（M surface run `sfr_?`，op_key=…sfj_mvxdhl6）**：
- dense：not_requested（words 路由）；words 层：2 hits（候选明细未持久化，无法回溯具体条目——如实记缺口，不影响根因：见下）；
- raw probe（post_judgment 补查，`raw_source_candidates` → `recall.pipeline.raw_deep_search` → `source_query.search` FTS5，`("口 欲 期" OR "咬")`，speaker 硬过滤 qiaosheng，**无任何时间/来源排除条件**）：8 hits，coverage=partial_topk_window（全库匹配 837 条，top-8 是截断窗）。
- **改前复现（只读重放同一条 FTS，bm25 排序）top-8**：
  1. `sm_d9756285` 2026-11-01 **触发消息本身**（-14.925，最优分）
  2. `sm_b67c88be` 2026-08-23 真旧原文 ✓
  3. `sm_9f9c5e9` 2026-08-22 **她当时的原始讲解**（真正目标）✓
  4. `sm_bbadce26` 2026-08-22 ✓ 5. `sm_083b966` 2026-08-22 ✓
  6. `sm_ee1fad9` 2026-11-01 char 1 分钟后的回应（当前对话回声）
  7. `sm_334d8aa` 2026-09-03 ✓ 8. `sm_d943340` 2026-09-03 ✓
- **结论：真旧原文在场、进池、参审（judge_requests_prepare=10 = words2+raw8 全部送 JEV）**。不是"检索没找到"。

**判定与选择（根因落点）**：
- `judge.py::_assess`：`rank_signal = JEV 的 serves_purpose 分`；JEV state（`_state`）含 target/近文 6 条/purpose，**候选无任何"此条即当前对话消息"的身份信号**——JEV 给触发消息打 0.81（全场最高）。`contract.admit`：语义确认→reason="EXACT_MATCH"（标签，非文本匹配）。
- `selection.py::choose_winners`（breadth=single）：按 rank 降序取 1 → 触发消息获胜。历史候选在场落败。
- 交付：`surface_validate`/`check` 全链通过（estomago `surfacing_deliveries` sfd_mvxdhtbn… retained），注入块=当前消息自身（payload text=触发原话，context=12:54–13:11 当天对话，由 `attach_source_window` ±5 展开——当前消息自己的窗口）。

**13:16 去重污染（C5 实证）**：job `sfj_mvxdnedf…` 的 need 与 13:11 完全相同（`{sources:[msg_mvxdhl6/r1]}`，Sol 证据 quote 同句），purpose 已正确 sharpen 为"核实其个人含义与上下文"；estomago `memory-surfacing/service.ts:300-308` `completedNeed` 查到 13:11 job `outcome=delivered` → `SURFACE_NEED_ALREADY_DELIVERED` 拦截。**错误送达占用了同需去重，挡住后续正确检索。**

### 3. 待验证假设 / 缺失证据
- words 层 2 hits 的具体条目未持久化（M 快照只存 winners+tiers 计数）——无法回溯；不影响根因（raw 8 条已完整复现且足以证明资格层缺失）。
- JEV 为何打 0.81：state 里确实带了 target/近文（JEV 看得到候选≈target 原文），仍给高分——判定器可解释性超出本轮范围；本轮以**确定性资格闸**替代对判定器的语义期待（附件 B2 原则）。
- estomago provider 消息仅 1105/2806 在 `source_search_docs` 检索投影（claude provider 36406/36591）——次生缺口，**本轮不处理**，如实记录：部分 estomago 原文可能因此检索不到（与本次故障无关，故障消息在投影内）。

### 4. 两条调用链（A3，带定位）

**自动浮现链**：
1. est `messages/service.ts` 事务内登记 job（`memory-surfacing/service.ts:130 onUserMessageAccepted`）→ 提交后 worker；
2. `preparePhase`（:236）：Sol 判定（`sol-provider.ts`）→ `client.surfacePrepare`（`integrations/mariposa/client.ts`）携带 **source_input{message_id,revision,sequence,text,body_hash,occurred_at} + recent_dialogue[{message_id,revision,role,text,sequence,occurred_at}] + plan**（契约已带全部所需锚点，M 快照证实收到并持久化 source_input）；
3. M `app.py` surface 路由 → `surfacing/service.py::prepare`：`candidates.py`（words/dense/raw probe 分层）→ `judge.py`（JEV 逐候选）→ `selection.py::choose_winners` → 补查（`_supplement_gate`/`raw_source_candidates`/`attach_source_window`）→ `surface_runs` 快照；
4. E `validatePhase`/`augmentFor`（surface_validate/check）→ `supervisor` 装配注入（`surfaceTransportMessage`）→ `markRetained` → `recordSolRetrievalOutcome('delivered')` → 下一次 `completedNeed` 去重。

**主动 recall 链**（模型工具 → est `modules/memory/service.ts` → `MariposaClient.recallStart/recallRefine/recallRound2/recallPage` → M recall session 端点 → round1 记忆/words → round2 `raw_deep_search`）。显式当前回看=`conversation_read`（est 本地聊天原文，不经 M）、定点深读=`memory_read_full`。端外 MCP 入口：不存在（est 是唯一调用方，模型只经 est 工具）。

### 5. 现成可复用字段与最小缺口
- **msg→sm 映射**：est `source_sync_receipts`（2791 行）E 侧持有；M 只知 esm-*/sm-*。→ 排除集由 **E 解析收据后下推**，M 零新增存储。
- E 有效上下文：`windows`+`window_trajectories`（信封轨迹=真正发给模型的内容，supervisor 装配处）。
- 缺口：prepare/recall 请求不带排除集；M 检索层（FTS/words 绑定/窗口展开）无过滤参数；`completedNeed` 不识别"回声送达"。

### 6. 为什么不用延迟上传/隔天索引解决
网关毫秒级实时同步是既定能力（附件不变量 1），且"今天上午的对话"对下午的合法历史查询有效（B1）——延迟上传会同时杀死合法场景。资格应由**本次查询的用途与来源身份**决定，而非入库时间。

---

## 二、适配决策（Phase B）

三层分离（附件 B1–B4），全部落在既有机制上，不新建架构：

**第一层·历史证据资格（M 执行，自动+主动共用）**——"当前发言不能自证过去"：
- 排除键=**来源身份（sm id）**，绝不按文本相等（T05：真旧消息逐字相同仍合格）。
- 排除集语义：触发消息（含全部修订，`source_sync_receipts` 按 (origin,revision) 全查）+ 其网关重存/派生副本（同 origin 的所有 sm 行）。E 解析、随请求下推。
- words/dense 桶候选：**仅当其来源绑定非空且全部落在排除集内**才不合格（本轮新生成的引语桶）；绑定指向旧来源或无绑定的旧桶一律保留（B5：缺字段不全局禁用）。
- 片段展开（±5 窗口）跳过排除集中的消息位置（C2：历史种子的窗口不再吸入当前回声；不删旧候选自身语义）。
- 过滤在**候选生成处**（FTS SQL 下推 + 有界增取），不让污染消耗 top-k/JEV 配额（T12）。

**第二层·自动补充去重（仅自动浮现，≠资格）**——"不重复注入已在有效输入中的原文"：
- E 另推 `in_context_source_ids` = 当前窗信封轨迹内消息的 sm 并集（换窗携带的旧原文也在内，T07：自动不重复注入）。
- M 仅在 surface prepare（自动）应用此抑制；主动 recall 不用（B4：用户明确核对时可重读已在上下文的真正旧来源）。
- 同 event_id/主题不封资料（T10）：抑制只按"确切来源重复"，不按主题。

**第三层·主动 recall 与显式回看（B4）**：
- 主动 recall：同第一层资格（请求自身/当前轮输入不能当答案）；显式当前回看走 `conversation_read` 不受任何新边界影响（T09）。
- 两轮合同不变（C3）：round1 记忆/words 正常、必要才 round2 原文；排除集随 session 全程一致，round2 不丢约束。

**E 侧纠错（C5）**：`completedNeed` 增加"回声送达不满足需要"判定——历史 delivered job 的全部 items 若经其**自身 job 的输入上下文**文本哈希核对均为回声（该 job 的触发消息+近文集合），则不计入需要已满足；审计行保留、不改历史数据、不补发 13:11。13:16 类后续需要自动解除阻塞。

**不做的事**：不动 Sol 输入（C6：不塞后台字段）；不动 deadline/预算（C7）；不换检索引擎；不建全局已读账本；同 occ 旧门不恢复（10-31 合同已取消，`same_occurrence` 现仅定位锚——已核对调用点无全局门残留）。

---

## 三、实现（Phase C）

### mariposa 仓库（`main@9c08e17` 工作树，6 文件 + 2 测试文件）

| 文件 | 改动 |
|---|---|
| `source/query.py::search` | 新增 `exclude_ids` 参数——来源身份级 SQL `NOT IN` 原生下推（候选生成处，不占 top-k，T12） |
| `recall/pipeline.py::raw_deep_search` | 从 plan 读 `excluded_source_ids` 下推给 search（round2 约束不丢，C3） |
| `recall/pipeline.py::round1_lexical_hits` | 桶级回声过滤：绑定非空且全部范围两端都落在排除集内的桶不进 round1 候选（T04） |
| `recall/models.py` | `QueryPlan` 新增 `excluded_source_ids`（dataclass + to_dict + `_validated_excluded_ids` 归一化，上限 64，未知形态丢弃不整单拒绝） |
| `surfacing/candidates.py` | `normalized_blocked_refs` 归一助手；`raw_source_candidates(…, excluded_ids)`；`words_candidates(…, excluded_ids)`（单一 source_ref 落在排除集内才不合格，无绑定保留）；`attach_source_window(…, excluded_ids)`（展开窗跳过排除位置，T13）；`echo_derived_entry`（event 桶派生判定） |
| `surfacing/service.py::prepare` | 解析请求 `excluded_source_ids`（资格）+`in_context_source_ids`（自动去重）合并过滤：event 桶/words/两处 raw probe/窗口展开/赢家兜底闸；快照新增 `source_boundary` 审计计数（仅后端，C6） |
| `capabilities/input_schemas.py` | prepare 合同新增两可选数组（excluded≤64 / in_context≤128，`additionalProperties:False` 之内） |
| `tests/unit/test_recall_source_boundary_20261101.py` | 新增回归（见四） |
| `tests/unit/test_surface_v5_purpose.py` | 既有 fake 桩签名适配（`excluded_ids=None`；测试意图不变） |

### estomago 发布快照（`surfacing-sdk-20261031-9eca610`，5 文件，未重启未部署）

| 文件 | 改动 |
|---|---|
| `memory-surfacing/source-boundary.ts`（新） | `syncedSourceIdsFor`（msg→sm 全修订收全）+ `windowContextMessageIds`（cutoff_sequence 之后=当前窗有效输入） |
| `memory-surfacing/service.ts` | prepare 下推两集合；`completedNeed` 回声纠错（`echoDeliveryOf`：历史 delivered job 的 items 全为其自身输入上下文原文→不占同需去重，C5/13:16 解锁）；审计行保留、不改历史数据、不补发 |
| `memory-surfacing/repository.ts` | `completedNeed` 返回 jobId/sourceMessageId/sourceSequence |
| `integrations/mariposa/client.ts` | `recallStart/recallRefine` 透传 `excludedSourceIds`→`query_plan.excluded_source_ids` |
| `modules/memory/service.ts` | 主动 recall（memory_recall）计算当前窗排除集随 start 下推（B4：只用资格集；conversation_read 显式回看不经此边界，T09） |

### estomago 仓库（`main@71e260f` 工作树）
`memory-surfacing/source-boundary.ts`（新）+ `service.ts` 边界下推。**注**：仓库主线无 need 去重系统与 `modules/memory`（release 线专属），`completedNeed` 纠错与主动 recall 接线只存在于发布快照——下次收编 release 线时两处自然合流。

### 不用延迟上传的理由（附件 §A4-6）
网关 77ms 实时入库是既定能力；"今天上午的对话"对下午的合法历史查询有效（B1/T06）。资格由来源身份+用途决定，与入库时间无关。

## 四、回归（Phase D）

新增 `tests/unit/test_recall_source_boundary_20261101.py` **9/9 通过**（0.28s，隔离临时库，fake JEV——证明边界与接线，非语义召回质量）：
- T01 双臂 registry 全链：对照臂（无排除集）**复现 13:11 改前行为**（回声 0.99 分+锚定→获胜）；修复臂（排除集下推）回声不进池、**真旧原文获胜**、快照 `source_boundary={excluded:1}` ✓
- T02 仅回声在库→`empty` 不伪造 ✓；T04 派生桶/引语排除、旧桶与无绑定桶保留 ✓；T05 逐字相同真旧原文仍可检索 ✓；T12 排除在生成处（改前回声 bm25 第一→排除后旧原文在位）✓；T13 展开窗跳过回声、真实邻句保留 ✓；plan 归一化 ✓

既有套件无回归：`test_surface_capability` + `dispatch_budget_audit` + `source_lifecycle` + `v5_purpose`（74）+ `wp04_round2` + `cb009_015` + `recall_session`（34）= **108 通过**。合计 117。

**未实测（如实清单）**：真实 JEV HTTP（本轮 0 次，未超 12 次上限——fake 已覆盖边界逻辑，真实判定质量不在本轮范围）；estomago 侧 npm 全量测试未跑（改动仅为请求字段注入+新助手文件，5 文件 `node --check` 通过；E 侧逻辑由 M 侧合同测试+快照 `source_boundary` 断言间接覆盖）；主动 recall 的 round2 会话级端到端未跑（plan 字段经 `validate_query_plan` 单测验证 + `raw_deep_search` 下推单测验证，两段接线各自成立）；T07/T08/T10/T15-T18 未单列用例（其机制位=已测的 in_context 集与 covered 机制，标注为后续补例）。

## 五、未解决项与部署状态

**未解决/后续**：
1. ~~estomago provider 消息仅 39% 在检索投影~~——**2026-11-01 晚更正：误报**。取证查询未过滤 `live_superseded=1` 的换代死行：消息每次编辑同步一个新修订，旧修订投影被正确撤下（`ingest.py:456-464` 修订换代机制，防检索命中过期版本）。按检索同款条件（published=1 AND live_superseded=0）复核：estomago 活消息 **1117/1117=100%** 在投影（claude 旧档案 36406/36591=99.5%）。无缺口；
2. JEV 对"候选即当前对话"无可解释信号——本轮以确定性资格闸替代，未改判定器；
3. T07/T08/T10/T15–T18 专项用例待补；
4. 13:11 的错误交付**未从生产库删除**（审计保留）；其 need 阻塞由 E 侧回声纠错自动解除（代码生效后）。

**四态状态（终版）**：
- **代码完成** ✅ 两仓工作树 + 两运行快照；
- **隔离测试通过** ✅ mariposa 117 例（新增 9 + 既有 108）；快照侧同套件复跑 9/9；estomago 侧语法校验；
- **真实模型验证** ❌ 未做（0 次真实 JEV 调用；首个生产 recall 的 `surface_runs.source_boundary` 计数为部署后可观测证据点）；
- **生产生效** ✅ **2026-11-01 17:42（北京）她批上线**：6 文件同步至 mariposa 快照（diff 仅 __pycache__）+ estomago 快照（5 文件已在位），两服务 launchctl 重启完成，启动正常、重启后首条 Sol 判定正常、无 WARN/ERROR。

