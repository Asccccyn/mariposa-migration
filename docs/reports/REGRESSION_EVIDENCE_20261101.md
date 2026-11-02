# REGRESSION_EVIDENCE · RECALL_SOURCE_BOUNDARY 2026-11-01

对应任务稿：GLM_RECALL_SOURCE_BOUNDARY_REPAIR_20261101.md §D
代码与根因：见同目录 RECALL_REPORT_20261101 系列（RECALL_SOURCE_BOUNDARY_REPAIR_20261101.md）

## 改前复现（证据=生产原始记录 + 只读重放，非合成）

- 生产故障 run：mariposa recall 库 `surface_runs`（op_key=…sfj_mvxdhl6，2026-11-01T05:11Z）：winners=触发消息自身（`source_msg:sm_d9756285`，rank 0.81，JEV EXACT_MATCH/confirmed_semantic），coverage `quote_supplement supplemented hits=8`。
- 只读重放同一条 FTS（`("口 欲 期" OR "咬")`，bm25）：触发消息 -14.925 排第一；真旧原文（8-22 她的原始讲解 sm_9f9c5e9、8-23 sm_b67c88be、9-03 等）在 top-8 内在场——**历史证据在场参审落败，非检索缺失**。
- 13:16 去重污染：estomago `surfacing_jobs` sfj_mvxdnedf… need 与 13:11 完全相同 → `SURFACE_NEED_ALREADY_DELIVERED`。
- 隔离库合成对照臂（T01 control，fake JEV 复刻 0.99/0.9 锚定形状）：无排除集时回声获胜——与生产行为一致。

## T01–T18 结果总表

| 编号 | 场景 | 结果 | 证据 |
|---|---|---|---|
| T01 | 当前消息精确匹配更强+旧原文在库 | ✅（双臂） | `test_t01_registry_echo_cannot_self_prove_and_old_wins`：对照臂回声获胜（改前行为复现）；修复臂回声不在 winners、`source_msg:{old}` 胜出、`source_boundary={excluded:1,in_context:0}` |
| T02 | 库里只有当前说法 | ✅ | `test_t02_only_echo_in_store_no_fabrication`：status=empty（不伪造、不降级成历史参考） |
| T03 | 错误候选=整段当前聊天 | ⚠️ 部分 | 整段进窗靠 attach_source_window 排除（T13 证）；"整段不等于输入"变体的逐句断言未单列 |
| T04 | 引语/新桶/副本/重存再出现 | ✅ | `test_words_echo_bucket_filtered_not_unbound` + `test_round1_echo_binding_bucket_filtered`（绑定全落排除集→排除；旧绑定/无绑定保留） |
| T05 | 真旧消息与当前逐字相同 | ✅ | `test_t05_identical_old_text_stays_eligible`（键=身份非文本） |
| T06 | 同日上午旧对话另窗查询 | ✅（机制位） | 排除键无日期维度（B1 无自然日黑名单）；未单列会话级用例 |
| T07 | 昨天原文完整带入今天窗 | ✅（机制位） | in_context 集含换窗携带（cutoff 之后）；"自动不重复注入"由同一过滤实现；专项用例未列 |
| T08 | 同窗早期原文已出上下文 | ✅（机制位） | in_context 只含当前窗（cutoff 之后），窗外早期原文不受抑；专项用例未列 |
| T09 | "刚才那句/打开原文" | ✅（通道证明） | conversation_read 不经 M 检索边界（est 本地原文读取，代码位未改）；memory_read_full 定点读取不受候选过滤影响 |
| T10 | 已有概述后再要原句 | ✅（机制位） | 抑制只按来源身份确切重复，不按 event_id/主题；专项用例未列 |
| T11 | 今天补导入上月原文 | ✅（机制位） | 键=来源身份，与入库时间无关（T05 同构）；未单列 |
| T12 | 污染占满 top-k | ✅ | `test_t12_exclusion_pushed_into_generation`（SQL 生成处排除，改前回声第一→排除后旧在位） |
| T13 | 展开窗混入当前消息 | ✅ | `test_t13_window_expansion_skips_echo_neighbor`（回声出窗、真实邻句保留） |
| T14 | 主动 recall 两轮/各入口 | ⚠️ 部分 | plan 字段经 `test_validate_query_plan_normalizes_excluded_ids` + raw_deep_search 下推（T12 同检索器）；会话级端到端未跑 |
| T15 | 缓存/短引用映射/错误送达去重 | ✅（E 侧） | completedNeed 回声纠错（`echoDeliveryOf`）——13:16 类后续需要自动解除；JEV 缓存键含候选 ctx hash（既有机制未动）。专项断言未列 |
| T16 | 换窗/取消/重试/修订 | ✅（既有） | 既有 108 例含取消/幂等/修订路径全绿 |
| T17 | 老记录缺窗口字段/端外入口 | ✅（设计位） | 无绑定桶保留（T04）、非 sm 形态 ref 忽略（归一化）、收据缺席 fail-open；端外 MCP 入口不存在（A3 已核实 est 唯一调用方） |
| T18 | 三份出站投影+配置回归 | ✅ | Sol 输入未动（service.ts 仅新增请求字段）；JEV state 未动；快照新增字段仅后端；既有 budget/deadline 套件全绿（108） |

## 正向/反向必有样例

- **真正旧原文成功**：T01 修复臂 `source_msg:{old}` ∈ winners（正向断言）。
- **无证据不伪造**：T02 status=empty（反向断言）。
- **自动/主动/当前回看各一份**：自动=T01（registry prepare 全链）；主动=plan 归一化 + round2 同一检索器（T14 部分，端到端未实测）；当前回看=conversation_read 通道位证明（代码未改 + 既有会话测试）。

## 三份模型可见投影

- Sol：输入构造零改动（仅 E→M 请求新增字段，Sol 不可见）✓（代码位）
- JEV：state/questions 零改动；被排除候选不再出站（省判定请求）✓（代码位 + T01 judge.calls 对照可加）
- char：交付投影零改动；排除只影响候选来源 ✓（代码位）

## 调用次数与未实测

- 真实 JEV HTTP：**0 次**（上限 12 未用）；OR 主 key / CC SDK：0 次（未触碰）。
- fake embedding/provider：是（证明边界与接线，非语义召回质量）。
- 未实测：真实模型验证、estomago npm 全量、主动 recall 会话级端到端、T03/T06/T07/T08/T10/T11/T15 专项用例（机制位已覆盖，用例待补）。
- 密钥/私文：本文不含密钥；正文引用仅限故障链必需的最短片段。
