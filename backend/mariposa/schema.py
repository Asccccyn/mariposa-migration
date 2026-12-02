"""正式库与工作区库的 DDL 与 migration。

迁移链独立编号；结构即《01 工程执行文档》§5 最低数据模型的第一版落地，
状态字段按 §5.3 拆分（visibility / compression_state / date_confidence 各自独立）。
"""
from __future__ import annotations

from . import config, db

FORMAL_MIGRATIONS: list[tuple[int, str]] = [
    (1, """
CREATE TABLE principals(
  principal_id TEXT PRIMARY KEY,
  display_name TEXT NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('human','agent','system'))
);

CREATE TABLE client_bindings(
  binding_id TEXT PRIMARY KEY,
  token_hash TEXT NOT NULL UNIQUE,
  principal_id TEXT NOT NULL REFERENCES principals(principal_id),
  entry_source TEXT NOT NULL,
  revoked INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);

CREATE TABLE memories(
  memory_id TEXT PRIMARY KEY,
  current_version_no INTEGER NOT NULL,
  memory_date TEXT,
  date_confidence TEXT NOT NULL DEFAULT 'unknown'
    CHECK(date_confidence IN ('exact','inferred','unknown')),
  visibility TEXT NOT NULL DEFAULT 'active'
    CHECK(visibility IN ('active','hidden')),
  compression_state TEXT NOT NULL DEFAULT 'full'
    CHECK(compression_state IN ('full','forgotten_summary')),
  pinned INTEGER NOT NULL DEFAULT 0,
  protected INTEGER NOT NULL DEFAULT 0,
  anchor INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX idx_memories_date ON memories(memory_date);
CREATE INDEX idx_memories_state ON memories(visibility, compression_state);

-- 2026-10-05 桶编号持久计数（号段永不复用：桶删除不影响发号；
-- 若从存活行取 MAX，删除后的下一只会回卷复用旧号）
CREATE TABLE bucket_id_counters(
  category TEXT PRIMARY KEY,
  next INTEGER NOT NULL CHECK(next > 0)
);

CREATE TABLE memory_versions(
  memory_id TEXT NOT NULL REFERENCES memories(memory_id),
  version_no INTEGER NOT NULL,
  representation TEXT NOT NULL CHECK(representation IN ('full','forgotten_summary')),
  hold_text TEXT,
  compressed_summary TEXT,
  authored_by TEXT NOT NULL,
  confirmed_by TEXT,
  origin_kind TEXT NOT NULL
    CHECK(origin_kind IN ('initial_hold','forget_approval','restore')),
  payload_hash TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY(memory_id, version_no)
);

CREATE TABLE retrieval_documents(
  memory_id TEXT PRIMARY KEY REFERENCES memories(memory_id),
  memory_version_no INTEGER NOT NULL,
  projection_kind TEXT NOT NULL
    CHECK(projection_kind IN ('full','forgotten_summary')),
  search_text TEXT NOT NULL,
  search_text_hash TEXT NOT NULL,
  projection_revision TEXT NOT NULL,
  policy_version TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX idx_retrieval_version ON retrieval_documents(memory_id, memory_version_no);

CREATE VIRTUAL TABLE search_fts USING fts5(memory_id UNINDEXED, search_text);

CREATE TABLE idempotency_records(
  principal_id TEXT NOT NULL,
  capability TEXT NOT NULL,
  idempotency_key TEXT NOT NULL,
  payload_hash TEXT NOT NULL,
  status TEXT NOT NULL,
  result_ref TEXT,
  created_at TEXT NOT NULL,
  PRIMARY KEY(principal_id, capability, idempotency_key)
);

CREATE TABLE audit_events(
  event_id TEXT PRIMARY KEY,
  event_type TEXT NOT NULL,
  occurred_at TEXT NOT NULL,
  actor_principal TEXT NOT NULL,
  initiated_by TEXT,
  executor_kind TEXT,
  entry_source TEXT,
  resource_id TEXT,
  resource_version INTEGER,
  payload TEXT,
  correlation_id TEXT
);

CREATE TABLE events_outbox(
  event_id TEXT PRIMARY KEY,
  event_type TEXT NOT NULL,
  created_at TEXT NOT NULL,
  payload TEXT NOT NULL,
  processed INTEGER NOT NULL DEFAULT 0
);
"""),
    (2, """




CREATE TABLE handoffs(
  id TEXT PRIMARY KEY,
  author TEXT NOT NULL,
  content TEXT NOT NULL,
  entry_source TEXT,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL
);

CREATE TABLE plans(
  id TEXT PRIMARY KEY,
  current_version_no INTEGER NOT NULL,
  state TEXT NOT NULL CHECK(state IN
    ('planned','active','waiting','blocked','done','cancelled')),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX idx_plans_state ON plans(state);

CREATE TABLE plan_versions(
  plan_id TEXT NOT NULL REFERENCES plans(id),
  version_no INTEGER NOT NULL,
  title TEXT NOT NULL,
  content TEXT,
  state TEXT NOT NULL,
  starts_at TEXT,
  due_at TEXT,
  date_start TEXT,
  date_end TEXT,
  timezone TEXT,
  all_day INTEGER NOT NULL DEFAULT 0,
  weight TEXT,
  payload_hash TEXT NOT NULL,
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY(plan_id, version_no)
);

CREATE TABLE plan_memory_links(
  plan_id TEXT NOT NULL REFERENCES plans(id),
  memory_id TEXT NOT NULL REFERENCES memories(memory_id),
  PRIMARY KEY(plan_id, memory_id)
);

CREATE TABLE activity_events(
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL CHECK(kind IN
    ('user_message','ui_activity','agent_or_system_activity')),
  principal TEXT NOT NULL,
  occurred_at TEXT NOT NULL,
  detail TEXT
);
CREATE INDEX idx_activity_kind_time ON activity_events(kind, occurred_at);
"""),
    (3, """
CREATE TABLE letters(
  id TEXT PRIMARY KEY,
  current_version_no INTEGER NOT NULL,
  author TEXT NOT NULL,
  letter_date TEXT,
  lock_type TEXT NOT NULL DEFAULT 'none' CHECK(lock_type IN ('none','timed','locked')),
  unlock_date TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE letter_versions(
  letter_id TEXT NOT NULL REFERENCES letters(id),
  version_no INTEGER NOT NULL,
  content TEXT NOT NULL,
  edited_by TEXT NOT NULL,
  payload_hash TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY(letter_id, version_no)
);

CREATE TABLE deletion_requests(
  id TEXT PRIMARY KEY,
  resource_id TEXT NOT NULL,
  resource_kind TEXT NOT NULL CHECK(resource_kind IN ('memory','letter')),
  action TEXT NOT NULL CHECK(action IN ('archive','delete')),
  human_reason TEXT NOT NULL,
  ai_reason TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL CHECK(status IN
    ('pending','approved','rejected','withdrawn','superseded')),
  submitted_by TEXT NOT NULL,
  submitted_at TEXT NOT NULL,
  local_date TEXT NOT NULL,
  decided_at TEXT,
  decided_by TEXT
);
CREATE INDEX idx_deletion_resource ON deletion_requests(resource_id);
CREATE INDEX idx_deletion_status ON deletion_requests(status, local_date);
"""),
    (4, """






CREATE TABLE memory_tags(
  memory_id TEXT NOT NULL REFERENCES memories(memory_id),
  namespace TEXT NOT NULL,
  tag TEXT NOT NULL,
  whose TEXT NOT NULL CHECK(whose IN ('jiaming','qiaosheng')),
  confidence TEXT NOT NULL DEFAULT 'human',
  created_by TEXT NOT NULL,
  PRIMARY KEY(memory_id, namespace, tag, whose)
);
CREATE INDEX idx_memory_tags ON memory_tags(namespace, tag, whose);

CREATE TABLE bootstrap_snapshots(
  snapshot_id TEXT PRIMARY KEY,
  state_hash TEXT NOT NULL,
  profile TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);
"""),
    (5, """
CREATE TABLE memory_relations(
  from_memory TEXT NOT NULL REFERENCES memories(memory_id),
  to_memory TEXT NOT NULL REFERENCES memories(memory_id),
  relation_type TEXT NOT NULL,
  custom_label TEXT,
  reverse_label TEXT,
  confidence TEXT NOT NULL DEFAULT 'human',
  active INTEGER NOT NULL DEFAULT 1,
  version INTEGER NOT NULL DEFAULT 1,
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY(from_memory, to_memory, relation_type)
);




CREATE TABLE media_objects(
  content_hash TEXT PRIMARY KEY,
  mime TEXT NOT NULL,
  size INTEGER NOT NULL,
  storage_key TEXT NOT NULL UNIQUE,
  owned_by TEXT NOT NULL,
  created_at TEXT NOT NULL
);



"""),
    (6, """
ALTER TABLE memories ADD COLUMN source_state TEXT NOT NULL DEFAULT 'raw_pending'
  CHECK(source_state IN ('raw_pending','bound','conflict'));
"""),
    (7, """

"""),
    (8, """


CREATE TABLE import_jobs(
  id TEXT PRIMARY KEY,
  source_channel TEXT NOT NULL,
  external_id TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'prepared'
    CHECK(status IN ('prepared','completed','failed')),
  message_count INTEGER NOT NULL DEFAULT 0,
  parser_version TEXT NOT NULL DEFAULT 'raw_json_v1',
  error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
"""),
    (9, """
-- （letters archived 列随 v2.0 零残留清理移除：letters 表已随
--  migration 24 退役，无部署库需要此升级步骤）
"""),
    (10, """
CREATE TABLE memory_reengagements(
  memory_id TEXT NOT NULL REFERENCES memories(memory_id),
  evidence_kind TEXT NOT NULL,
  evidence_ref TEXT,
  occurred_at TEXT NOT NULL,
  recorded_at TEXT NOT NULL,
  recorded_by TEXT NOT NULL,
  PRIMARY KEY(memory_id, occurred_at, evidence_kind)
);
CREATE INDEX idx_reengage ON memory_reengagements(memory_id, occurred_at);

CREATE TABLE migration_id_map(
  legacy_id TEXT NOT NULL,
  source_type TEXT NOT NULL,
  new_id TEXT NOT NULL,
  payload_hash TEXT NOT NULL,
  migrated_at TEXT NOT NULL,
  PRIMARY KEY(legacy_id, source_type)
);
"""),
    (11, """
-- ===== v2 分层模型（spec_v2 §5）=====

CREATE TABLE memory_categories(
  memory_id TEXT NOT NULL REFERENCES memories(memory_id),
  category TEXT NOT NULL CHECK(category IN
    ('daily','milestone','sad','sweet','date','plan','sex','anniversary',
     'reloplay','diary')),
  added_by TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY(memory_id, category)
);
CREATE INDEX idx_categories_category ON memory_categories(category);

CREATE TABLE memory_moods(
  memory_id TEXT PRIMARY KEY REFERENCES memories(memory_id),
  mood_text TEXT,
  author TEXT NOT NULL CHECK(author IN ('jiaming')),
  captured_session TEXT,
  captured_at TEXT NOT NULL,
  evidence_state TEXT NOT NULL CHECK(evidence_state IN
    ('contemporaneous','window_verified','absent'))
);

CREATE TABLE memory_mood_tags(
  memory_id TEXT NOT NULL REFERENCES memories(memory_id),
  tag TEXT NOT NULL,
  PRIMARY KEY(memory_id, tag)
);
CREATE INDEX idx_mood_tags_tag ON memory_mood_tags(tag);

CREATE TABLE memory_our_words(
  word_id TEXT PRIMARY KEY,
  memory_id TEXT NOT NULL REFERENCES memories(memory_id),
  ordinal INTEGER NOT NULL,
  speaker TEXT NOT NULL CHECK(speaker IN ('jiaming','qiaosheng')),
  text TEXT NOT NULL,
  expression_kind TEXT NOT NULL DEFAULT 'unspecified'
    CHECK(expression_kind IN ('verbatim','paraphrase','unspecified')),
  source_ref TEXT,
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL,
  UNIQUE(memory_id, ordinal)
);

CREATE TABLE memory_view_receipts(
  receipt_id TEXT PRIMARY KEY,
  principal_id TEXT NOT NULL,
  binding_id TEXT NOT NULL,
  memory_id TEXT NOT NULL REFERENCES memories(memory_id),
  representation_version INTEGER NOT NULL,
  confirm_key TEXT NOT NULL,
  issued_at TEXT NOT NULL,
  confirmed_at TEXT,
  UNIQUE(principal_id, confirm_key)
);
CREATE INDEX idx_view_receipts_memory ON memory_view_receipts(memory_id, principal_id);

CREATE TABLE memory_recollections(
  recollection_id TEXT PRIMARY KEY,
  memory_id TEXT NOT NULL REFERENCES memories(memory_id),
  author TEXT NOT NULL CHECK(author IN ('jiaming','qiaosheng')),
  text TEXT NOT NULL,
  view_receipt TEXT,
  supersedes TEXT,
  version INTEGER NOT NULL DEFAULT 1,
  written_at TEXT NOT NULL
);
CREATE INDEX idx_recollections_memory ON memory_recollections(memory_id, written_at);

CREATE TABLE i_documents(
  doc_id TEXT PRIMARY KEY,
  current_version_no INTEGER NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE i_versions(
  doc_id TEXT NOT NULL REFERENCES i_documents(doc_id),
  version_no INTEGER NOT NULL,
  content TEXT NOT NULL,
  authored_by TEXT NOT NULL,
  payload_hash TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY(doc_id, version_no)
);

CREATE TABLE i_suggestions(
  suggestion_id TEXT PRIMARY KEY,
  suggested_by TEXT NOT NULL CHECK(suggested_by IN ('qiaosheng')),
  content TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open'
    CHECK(status IN ('open','accepted','dismissed')),
  created_at TEXT NOT NULL
);

ALTER TABLE memories ADD COLUMN held_at TEXT;
ALTER TABLE memories ADD COLUMN held_at_confidence TEXT NOT NULL DEFAULT 'unknown';
ALTER TABLE memories ADD COLUMN creation_mode TEXT NOT NULL DEFAULT 'legacy_unknown'
  CHECK(creation_mode IN ('contemporaneous','retrospective','legacy_unknown'));
ALTER TABLE memories ADD COLUMN representation_state INTEGER NOT NULL DEFAULT 1;

ALTER TABLE memory_versions ADD COLUMN original_title TEXT;
ALTER TABLE memory_versions ADD COLUMN event_text TEXT;
ALTER TABLE memory_versions ADD COLUMN schema_version INTEGER NOT NULL DEFAULT 1;

ALTER TABLE plans ADD COLUMN completed_at TEXT;
ALTER TABLE plans ADD COLUMN abandoned_at TEXT;
ALTER TABLE plans ADD COLUMN terminal_date TEXT;
ALTER TABLE plans ADD COLUMN due_date TEXT;
ALTER TABLE plans ADD COLUMN policy_timezone TEXT;
ALTER TABLE plans ADD COLUMN terminal_revision INTEGER NOT NULL DEFAULT 0;

CREATE TABLE anniversary_definitions(
  definition_id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  rule TEXT NOT NULL DEFAULT 'yearly',
  rule_version TEXT NOT NULL DEFAULT 'anniversary_rule_v1',
  memory_id TEXT,
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL
);

CREATE TABLE anniversary_occurrences(
  occurrence_id TEXT PRIMARY KEY,
  definition_id TEXT NOT NULL REFERENCES anniversary_definitions(definition_id),
  occurrence_date TEXT NOT NULL,
  UNIQUE(definition_id, occurrence_date)
);
CREATE INDEX idx_anniv_occ_date ON anniversary_occurrences(occurrence_date);
"""),
    (12, """
ALTER TABLE memories ADD COLUMN occurred_start TEXT;
ALTER TABLE memories ADD COLUMN occurred_end TEXT;
ALTER TABLE bootstrap_snapshots ADD COLUMN business_date TEXT;
ALTER TABLE retrieval_documents ADD COLUMN whitelist_body TEXT;
"""),
    (13, """
CREATE TABLE mariposa_db_meta(
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

-- words 派生索引（v1.4 §7.3/§10.3）：可重建的检索辅助表，不是正式正文。
-- 绑定 word 正文版本与所属 memory 当前表示；遗忘/restore/话语变更/撤权
-- 由读取时校验兜底（words.retrieval 读取前重查当前表示），派生行过期
-- 即失效，不承担正式语义。
CREATE TABLE words_search_docs(
  word_id TEXT PRIMARY KEY,
  memory_id TEXT NOT NULL,
  memory_version_no INTEGER NOT NULL,
  memory_compression_state TEXT NOT NULL,
  text_norm TEXT NOT NULL,
  text_hash TEXT NOT NULL,
  projection_version TEXT NOT NULL,
  built_at TEXT NOT NULL
);
CREATE VIRTUAL TABLE words_fts USING fts5(word_id UNINDEXED, text_norm);
"""),
    (14, """
-- ===== Source Layer（原文层，2026-09-27）=====
-- 与 v1 raw_*（合成/导出导入）相互独立；原文层保存 provider 原始导出的
-- 标准化副本，母本在 Raw Archive（runtime/source/raw/，不进库、不进 git）。
-- 正文 text 只存 human/assistant 的用户可见文本；thinking/tool 只留标志
-- 与 content_json 证据，不混入正文（实施规格 §5）。

CREATE TABLE source_import_batches(
  batch_id TEXT PRIMARY KEY,
  provider TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('running','completed','failed')),
  original_filename TEXT NOT NULL,
  original_bytes INTEGER NOT NULL,
  sha256 TEXT NOT NULL,
  raw_path TEXT NOT NULL,
  parser_version TEXT NOT NULL,
  import_started_at TEXT NOT NULL,
  import_finished_at TEXT,
  error TEXT,
  stats TEXT NOT NULL DEFAULT '{}',
  imported_by TEXT NOT NULL,
  UNIQUE(provider, sha256)
);

CREATE TABLE source_conversations(
  id TEXT PRIMARY KEY,
  provider TEXT NOT NULL,
  provider_conversation_id TEXT NOT NULL,
  title TEXT,
  created_at TEXT,
  updated_at TEXT,
  message_count INTEGER NOT NULL DEFAULT 0,
  first_message_at TEXT,
  last_message_at TEXT,
  first_import_batch_id TEXT NOT NULL,
  last_import_batch_id TEXT NOT NULL,
  UNIQUE(provider, provider_conversation_id)
);
CREATE INDEX idx_source_conv_time ON source_conversations(updated_at);

CREATE TABLE source_messages(
  id TEXT PRIMARY KEY,
  conversation_id TEXT NOT NULL REFERENCES source_conversations(id),
  provider TEXT NOT NULL,
  provider_conversation_id TEXT NOT NULL,
  provider_message_id TEXT NOT NULL,
  id_synthetic INTEGER NOT NULL DEFAULT 0,
  parent_provider_message_id TEXT,
  raw_sender TEXT,
  normalized_sender TEXT NOT NULL
    CHECK(normalized_sender IN ('human','assistant','system','tool','unknown')),
  speaker TEXT CHECK(speaker IN ('qiaosheng','jiaming') OR speaker IS NULL),
  created_at TEXT,
  updated_at TEXT,
  occurred_date TEXT,
  text TEXT NOT NULL DEFAULT '',
  content_json TEXT,
  attachments TEXT NOT NULL DEFAULT '[]',
  has_thinking INTEGER NOT NULL DEFAULT 0,
  has_tool_content INTEGER NOT NULL DEFAULT 0,
  sequence INTEGER NOT NULL,
  import_batch_id TEXT NOT NULL,
  UNIQUE(provider, provider_message_id)
);
CREATE INDEX idx_source_msg_conv_seq ON source_messages(conversation_id, sequence);
CREATE INDEX idx_source_msg_date ON source_messages(occurred_date);
CREATE INDEX idx_source_msg_sender ON source_messages(normalized_sender);
CREATE INDEX idx_source_msg_created ON source_messages(created_at);

-- 原文检索投影（可重建，不是正本）：仅 human/assistant 的 text 进入。
CREATE TABLE source_search_docs(
  message_id TEXT PRIMARY KEY REFERENCES source_messages(id),
  provider_message_id TEXT NOT NULL,
  text_norm TEXT NOT NULL,
  text_hash TEXT NOT NULL,
  projection_version TEXT NOT NULL,
  built_at TEXT NOT NULL
);
CREATE VIRTUAL TABLE source_fts USING fts5(message_id UNINDEXED, text_norm);

-- Semantic Source Binding：一条 Memory 可绑多个 source range（多行）。
-- 默认 message boundary；句内片段才用 char offset（可空）。
CREATE TABLE memory_source_bindings(
  binding_id TEXT PRIMARY KEY,
  memory_id TEXT NOT NULL REFERENCES memories(memory_id),
  conversation_id TEXT NOT NULL REFERENCES source_conversations(id),
  start_message_id TEXT NOT NULL REFERENCES source_messages(id),
  end_message_id TEXT NOT NULL REFERENCES source_messages(id),
  start_char_offset INTEGER,
  end_char_offset INTEGER,
  bind_confidence TEXT NOT NULL DEFAULT 'exact'
    CHECK(bind_confidence IN ('exact','high','low','revoked')),
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX idx_msb_memory ON memory_source_bindings(memory_id, bind_confidence);
CREATE INDEX idx_msb_conv ON memory_source_bindings(conversation_id);
"""),
    (15, """
-- ===== Source Layer 定点补修（2026-09-27 v1.1 复核；SL-05/07/10）=====

-- 发布门禁：只有批次完整校验通过后才置 1；失败批次的新增消息默认不可见
ALTER TABLE source_messages ADD COLUMN published INTEGER NOT NULL DEFAULT 0;

-- 消息规范化内容身份：同 UUID 跨导出内容变化的判定依据
ALTER TABLE source_messages ADD COLUMN content_hash TEXT;

-- 会话快照：一次导入对一个会话的一次观察（元数据不再永久停留首见）
CREATE TABLE source_conversation_snapshots(
  snapshot_id TEXT PRIMARY KEY,
  conversation_id TEXT NOT NULL REFERENCES source_conversations(id),
  batch_id TEXT NOT NULL REFERENCES source_import_batches(batch_id),
  title TEXT,
  observed_created_at TEXT,
  observed_updated_at TEXT,
  message_count INTEGER NOT NULL DEFAULT 0,
  sequence_conflicts INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  UNIQUE(conversation_id, batch_id)
);
CREATE INDEX idx_scs_conv ON source_conversation_snapshots(conversation_id);

-- 快照成员：sequence 只在快照内解释，不混用多次导出的数组序（SL-07）
CREATE TABLE source_snapshot_members(
  snapshot_id TEXT NOT NULL REFERENCES source_conversation_snapshots(snapshot_id),
  provider_message_id TEXT NOT NULL,
  sequence INTEGER NOT NULL,
  content_hash TEXT NOT NULL,
  PRIMARY KEY(snapshot_id, provider_message_id)
);
CREATE INDEX idx_ssm_seq ON source_snapshot_members(snapshot_id, sequence);

-- 不可变消息版本：同 UUID 不同内容各留一份，永不覆盖/丢弃（SL-07）
CREATE TABLE source_message_versions(
  version_id TEXT PRIMARY KEY,
  provider TEXT NOT NULL,
  provider_message_id TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  observed_batch_id TEXT NOT NULL,
  observed_at TEXT NOT NULL,
  UNIQUE(provider, provider_message_id, content_hash)
);
CREATE INDEX idx_smv_msg ON source_message_versions(provider, provider_message_id);

-- 绑定固定证据版本：记录绑定时的正文 hash，读取时校验防漂移（SL-05）
ALTER TABLE memory_source_bindings ADD COLUMN start_content_hash TEXT;
ALTER TABLE memory_source_bindings ADD COLUMN end_content_hash TEXT;
"""),
    (16, """
-- ===== v1.7（2026-09-28）：删除遗忘/压缩/审查链；九分类；明开回温 =====
-- 新 fresh 库不会创建这些结构（历史 migration DDL 已摘除）；本迁移
-- 只对旧库执行 DROP。历史数据保全走一次性离线迁移（scripts/migrations/
-- offline_v15/，另行授权执行），不在在线链路复活任何摘要实现。

DROP TABLE IF EXISTS forgetting_due_queue;
DROP TABLE IF EXISTS memory_summary_versions;
DROP TABLE IF EXISTS memory_retention;
DROP TABLE IF EXISTS rejection_suppression;
DROP TABLE IF EXISTS review_delegations;

-- 明开回温事实列（v1.7 §5.4：确认时刻，取 max 防倒退）
ALTER TABLE memories ADD COLUMN last_explicit_open_at TEXT;
"""),
    (17, """
-- ===== v1.7 P2：作者「留」（keep_wide）——回忆写入时显式选择，谁留谁撤 =====
-- 理由就是回忆本身，不另设 reason 字段；keep 指向选择时的回忆版本，
-- 回忆后续修订不改指向。两位作者独立标记 OR 生效。
CREATE TABLE memory_keeps(
  mark_id TEXT PRIMARY KEY,
  memory_id TEXT NOT NULL REFERENCES memories(memory_id),
  owner TEXT NOT NULL CHECK(owner IN ('qiaosheng','jiaming')),
  recollection_id TEXT NOT NULL,
  recollection_version INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  revoked_at TEXT
);
CREATE INDEX idx_keeps_memory ON memory_keeps(memory_id, owner);
"""),
    (18, """
-- ===== v1.7 P3：分字段投影（§3.1：event/title/words 独立派生索引）=====
-- 阶段过滤（WIDE 6 / MID 5 / CORE 4）按 field_kind 精确去留；
-- mood_text/回忆/keep 理由永不入索引（字段来源隔离，不是全局拉黑）。
CREATE TABLE field_search_docs(
  memory_id TEXT NOT NULL REFERENCES memories(memory_id),
  field_kind TEXT NOT NULL CHECK(field_kind IN
    ('original_title', 'event_text', 'our_words')),
  text_norm TEXT NOT NULL,
  text_hash TEXT NOT NULL,
  projection_version TEXT NOT NULL,
  built_at TEXT NOT NULL,
  PRIMARY KEY(memory_id, field_kind)
);
CREATE VIRTUAL TABLE field_fts USING fts5(
  memory_id UNINDEXED, field_kind UNINDEXED, text_norm);
"""),
    (19, """
-- ===== v1.7 A08：九分类 CHECK 增量迁移（旧库升级路径）=====
-- migration 11 的 DDL 只影响 fresh 库；已有安装需重建 memory_categories
-- 以启用 reloplay。数据逐行保留。
CREATE TABLE memory_categories_new(
  memory_id TEXT NOT NULL REFERENCES memories(memory_id),
  category TEXT NOT NULL CHECK(category IN
    ('daily','milestone','sad','sweet','date','plan','sex','anniversary',
     'reloplay')),
  added_by TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY(memory_id, category)
);
INSERT INTO memory_categories_new SELECT * FROM memory_categories;
DROP TABLE memory_categories;
ALTER TABLE memory_categories_new RENAME TO memory_categories;
CREATE INDEX idx_categories_category ON memory_categories(category);
"""),
    (20, """
-- ===== v1.7 A13：旧 Source 数据补偿回填 =====
-- migration 15 之前完成的 Source 批次没有 published 列语义；升级后
-- 其消息被误置不可见。凡属 completed 批次的消息回填 published=1。
-- content_hash 留 NULL，由下一次同文件导入的接管路径回填正式身份。
UPDATE source_messages SET published=1
 WHERE published=0 AND import_batch_id IN (
   SELECT batch_id FROM source_import_batches WHERE status='completed');
"""),
    (21, """
-- ===== v1.7 F9：死表清理（遗忘提案流孤儿结构）=====
DROP TABLE IF EXISTS proposal_resolutions;
DROP TABLE IF EXISTS proposal_envelopes;
DROP TABLE IF EXISTS workspace_audit;
"""),
    (22, """
-- ===== I 条目级版本历史：当前态唯一生效，旧版仅显式查阅 =====
CREATE TABLE i_items(
  item_id TEXT PRIMARY KEY,
  position INTEGER NOT NULL,
  current_revision INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE i_item_revisions(
  item_id TEXT NOT NULL REFERENCES i_items(item_id),
  revision INTEGER NOT NULL,
  content TEXT NOT NULL,
  authored_by TEXT NOT NULL,
  change_type TEXT NOT NULL CHECK(change_type IN ('create','revise','restore')),
  based_on_revision INTEGER,
  restored_from_revision INTEGER,
  informed_by_revision INTEGER,
  change_reason TEXT,
  payload_hash TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY(item_id, revision)
);

CREATE TABLE i_revision_memory_relations(
  item_id TEXT NOT NULL,
  revision INTEGER NOT NULL,
  memory_id TEXT NOT NULL REFERENCES memories(memory_id),
  relation_type TEXT NOT NULL CHECK(relation_type IN
    ('changed_because_of','clarified_by','informed_by','related')),
  created_at TEXT NOT NULL,
  PRIMARY KEY(item_id, revision, memory_id, relation_type),
  FOREIGN KEY(item_id, revision) REFERENCES i_item_revisions(item_id, revision)
);
CREATE INDEX idx_i_revision_memory
  ON i_revision_memory_relations(memory_id, item_id, revision);

-- 已经存在的正式 I 正本安全迁成一个 i_main 条目；不碰旧 Self/Home。
INSERT INTO i_items(item_id, position, current_revision, created_at, updated_at)
SELECT 'i_main', 0, d.current_version_no,
       COALESCE((SELECT MIN(v.created_at) FROM i_versions v
                 WHERE v.doc_id=d.doc_id), d.updated_at),
       d.updated_at
  FROM i_documents d
 WHERE d.doc_id='i_main' AND d.current_version_no > 0;

INSERT INTO i_item_revisions(
  item_id, revision, content, authored_by, change_type, based_on_revision,
  restored_from_revision, informed_by_revision, change_reason,
  payload_hash, created_at)
SELECT 'i_main', v.version_no, v.content, v.authored_by,
       CASE WHEN v.version_no=1 THEN 'create' ELSE 'revise' END,
       CASE WHEN v.version_no=1 THEN NULL ELSE v.version_no-1 END,
       NULL, NULL, NULL, v.payload_hash, v.created_at
  FROM i_versions v
 WHERE v.doc_id='i_main';
"""),
    (23, """
-- ===== P1-03：Source 导入租约 fencing token =====
-- 每次认领/接管生成新 token；所有对批次的写入（会话级解析事务、
-- 发布事务、失败清场、metadata 定稿）必须持有当前 token，过期
-- worker 的任何写入（含失败清场）都被拒绝，不能破坏接管方的
-- 成功证据。
ALTER TABLE source_import_batches ADD COLUMN lease_token TEXT;
"""),
    (24, """
-- ===== 信件拆分（2026-10-01）：letters 移出 mariposa（独立项目另行开发）=====
-- 旧库中的信件行随表移除；如将来独立信件项目需要旧数据，从备份迁移。
DROP TABLE IF EXISTS letter_versions;
DROP TABLE IF EXISTS letters;
"""),
    (25, """
-- ===== 旧模块退役（2026-10-01，legacy-removal D02-D13）=====
-- 生产库取证：下列表 row_count 全部为 0（2026-10-01 只读 COUNT），
-- 按 §7 规则安全 DROP；fresh 库已不再创建（基础 DDL 同批移除）。
DROP TABLE IF EXISTS moment_reactions;
DROP TABLE IF EXISTS moment_comments;
DROP TABLE IF EXISTS moment_versions;
DROP TABLE IF EXISTS moments;
DROP TABLE IF EXISTS stickers;
DROP TABLE IF EXISTS quote_versions;
DROP TABLE IF EXISTS quotes;
DROP TABLE IF EXISTS memory_meanings;
DROP TABLE IF EXISTS diary_versions;
DROP TABLE IF EXISTS diary_entries;
DROP TABLE IF EXISTS self_versions;
DROP TABLE IF EXISTS self_entries;
DROP TABLE IF EXISTS home_versions;
DROP TABLE IF EXISTS home;
DROP TABLE IF EXISTS reminders;
DROP TABLE IF EXISTS memory_raw_refs;
DROP TABLE IF EXISTS provisional_sources;
DROP TABLE IF EXISTS raw_messages;
DROP TABLE IF EXISTS raw_conversations;
-- 旧审批体系残留（当前 schema 无 CREATE，部署库可能存在）
DROP TABLE IF EXISTS proposal_envelopes;
DROP TABLE IF EXISTS proposal_resolutions;
DROP TABLE IF EXISTS review_delegations;
DROP TABLE IF EXISTS rejection_suppression;
"""),
(26, """
-- ===== Relation/Deletion 语义收口（2026-10-01，规格 v2.0）=====
-- 表重建涉及被 FK 引用的母表：事务内延迟 FK 校验至提交点
PRAGMA defer_foreign_keys=ON;
-- ① 关系实例身份 + 软删/无效字段退役（历史迁 relation_corrections）
CREATE TABLE relation_corrections(
  correction_id TEXT PRIMARY KEY,
  domain TEXT NOT NULL CHECK(domain IN
    ('memory_relation','i_revision_relation','source_binding',
     'plan_link','word_source')),
  original_instance_id TEXT NOT NULL,
  endpoint_a TEXT NOT NULL,
  endpoint_b TEXT,
  original_meta TEXT,
  original_created_by TEXT,
  original_created_at TEXT,
  corrected_by TEXT NOT NULL,
  corrected_at TEXT NOT NULL,
  reason_code TEXT NOT NULL DEFAULT 'binding_error',
  note TEXT,
  replacement_instance_id TEXT
);

CREATE TABLE memory_relations_v2(
  relation_id TEXT PRIMARY KEY,
  from_memory TEXT NOT NULL REFERENCES memories(memory_id),
  to_memory TEXT NOT NULL REFERENCES memories(memory_id),
  relation_type TEXT NOT NULL,
  custom_label TEXT,
  reverse_label TEXT,
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL,
  UNIQUE(from_memory, to_memory, relation_type)
);
INSERT INTO memory_relations_v2(relation_id, from_memory, to_memory,
  relation_type, custom_label, reverse_label, created_by, created_at)
SELECT 'rel_' || lower(hex(randomblob(12))), from_memory, to_memory,
  relation_type, custom_label, reverse_label, created_by, created_at
  FROM memory_relations WHERE active=1;
INSERT INTO relation_corrections(correction_id, domain,
  original_instance_id, endpoint_a, endpoint_b, original_meta,
  original_created_by, original_created_at, corrected_by, corrected_at,
  reason_code, note)
SELECT 'corr_' || lower(hex(randomblob(12))), 'memory_relation',
  'legacy:' || from_memory || '>' || to_memory || ':' || relation_type,
  from_memory, to_memory,
  json_object('relation_type', relation_type, 'legacy_soft_delete', 1),
  created_by, created_at, 'legacy_migration', datetime('now'),
  'binding_error', 'legacy 未记录纠错人（迁移保留未知）'
  FROM memory_relations WHERE active=0;
DROP TABLE memory_relations;
ALTER TABLE memory_relations_v2 RENAME TO memory_relations;

-- ② I 修订关系：实例身份 + related→related_to（表重建换 CHECK）
CREATE TABLE i_revision_memory_relations_v2(
  relation_id TEXT PRIMARY KEY,
  item_id TEXT NOT NULL,
  revision INTEGER NOT NULL,
  memory_id TEXT NOT NULL REFERENCES memories(memory_id),
  relation_type TEXT NOT NULL CHECK(relation_type IN
    ('changed_because_of','clarified_by','informed_by','related_to')),
  created_at TEXT NOT NULL,
  UNIQUE(item_id, revision, memory_id, relation_type),
  FOREIGN KEY(item_id, revision) REFERENCES i_item_revisions(item_id, revision)
);
INSERT INTO i_revision_memory_relations_v2(relation_id, item_id, revision,
  memory_id, relation_type, created_at)
SELECT 'irr_' || lower(hex(randomblob(12))), item_id, revision, memory_id,
  CASE WHEN relation_type='related' THEN 'related_to' ELSE relation_type END,
  created_at FROM i_revision_memory_relations;
DROP TABLE i_revision_memory_relations;
ALTER TABLE i_revision_memory_relations_v2
  RENAME TO i_revision_memory_relations;
CREATE INDEX idx_i_revision_memory
  ON i_revision_memory_relations(memory_id, item_id, revision);

-- ③ plan 链接：实例身份
CREATE TABLE plan_memory_links_v2(
  link_id TEXT PRIMARY KEY,
  plan_id TEXT NOT NULL REFERENCES plans(id),
  memory_id TEXT NOT NULL REFERENCES memories(memory_id),
  UNIQUE(plan_id, memory_id)
);
INSERT INTO plan_memory_links_v2(link_id, plan_id, memory_id)
SELECT 'pml_' || lower(hex(randomblob(12))), plan_id, memory_id
  FROM plan_memory_links;
DROP TABLE plan_memory_links;
ALTER TABLE plan_memory_links_v2 RENAME TO plan_memory_links;

-- ④ Source 绑定：revoked 行迁纠错历史，CHECK 收口
CREATE TABLE memory_source_bindings_v2(
  binding_id TEXT PRIMARY KEY,
  memory_id TEXT NOT NULL REFERENCES memories(memory_id),
  conversation_id TEXT NOT NULL REFERENCES source_conversations(id),
  start_message_id TEXT NOT NULL REFERENCES source_messages(id),
  end_message_id TEXT NOT NULL REFERENCES source_messages(id),
  start_char_offset INTEGER,
  end_char_offset INTEGER,
  bind_confidence TEXT NOT NULL DEFAULT 'exact'
    CHECK(bind_confidence IN ('exact','high','low')),
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL,
  start_content_hash TEXT,
  end_content_hash TEXT
);
INSERT INTO memory_source_bindings_v2 SELECT * FROM memory_source_bindings
  WHERE bind_confidence <> 'revoked';
INSERT INTO relation_corrections(correction_id, domain,
  original_instance_id, endpoint_a, endpoint_b, original_meta,
  original_created_by, original_created_at, corrected_by, corrected_at,
  reason_code, note)
SELECT 'corr_' || lower(hex(randomblob(12))), 'source_binding',
  binding_id, memory_id, conversation_id,
  json_object('start_message_id', start_message_id,
              'end_message_id', end_message_id,
              'legacy_revoked', 1),
  created_by, created_at, 'legacy_migration', datetime('now'),
  'binding_error', 'legacy 未记录纠错人（迁移保留未知）'
  FROM memory_source_bindings WHERE bind_confidence='revoked';
DROP TABLE memory_source_bindings;
ALTER TABLE memory_source_bindings_v2 RENAME TO memory_source_bindings;
CREATE INDEX idx_msb_memory ON memory_source_bindings(memory_id, bind_confidence);
CREATE INDEX idx_msb_conv ON memory_source_bindings(conversation_id);

-- ⑤ 删除申请表：Memory-only 重定义
CREATE TABLE deletion_requests_v2(
  request_id TEXT PRIMARY KEY,
  memory_id TEXT NOT NULL,
  human_reason TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending'
    CHECK(status IN ('pending','approved','rejected','withdrawn','superseded')),
  rejection_reason TEXT,
  submitted_by TEXT NOT NULL,
  submitted_local_date TEXT NOT NULL,
  decided_at TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX idx_deletion_resource_v2 ON deletion_requests_v2(memory_id);
CREATE INDEX idx_deletion_status_v2
  ON deletion_requests_v2(status, submitted_local_date);
-- CB-004（2026-10-02 审计 P1）：升级不得无条件清空现存申请历史。
-- memory/delete 申请与现行表语义一致，逐列映射保留（人类理由、拒绝
-- 理由=旧 ai_reason、配额依据 local_date、created_at=submitted_at）；
-- 退役产品记录（letter、memory/archive）分离保留到 legacy 专表——
-- 历史可考、不进现行表、不计现行配额。
INSERT INTO deletion_requests_v2(request_id, memory_id, human_reason,
  status, rejection_reason, submitted_by, submitted_local_date,
  decided_at, created_at)
SELECT id, resource_id, human_reason, status,
  CASE WHEN status='rejected' THEN NULLIF(ai_reason, '') ELSE NULL END,
  submitted_by, local_date, decided_at, submitted_at
FROM deletion_requests
WHERE resource_kind='memory' AND action='delete';
CREATE TABLE deletion_requests_legacy AS
SELECT * FROM deletion_requests
WHERE NOT (resource_kind='memory' AND action='delete');
DROP TABLE deletion_requests;
ALTER TABLE deletion_requests_v2 RENAME TO deletion_requests;

-- ⑥ visibility：CHECK 只含 active/hidden——无部署库（原 0925 空根
--    已删除），fresh 建库即净，无兼容包袱
"""),
    (27, """

-- CB-007（2026-10-02 审计 P1）：word 来源绑定换代计数。word_id 标识
-- 话语而非每次来源关系实例——仅按 source_ref 做 CAS 无法识别
-- A→(撤销)→A 的换代，延迟旧请求会删掉新绑定。版本随每次来源纠错
-- 递增并进入 CAS 与纠错历史（source_ref 仅为端点）。
ALTER TABLE memory_our_words
  ADD COLUMN source_binding_version INTEGER NOT NULL DEFAULT 0;
"""),
    (28, """

-- F01（2026-10-03 审计 P1）：查看票据绑定内容版本。此前票据只存
-- representation_version（内容修订不递增它），追加侧却拿它与
-- current_version_no 直接比较——两个维度混用导致"更新后重开仍被拒"
-- 与"旧未确认票据可确认新内容"一对反向漏洞。迁移前签发的旧票据
-- 没有内容绑定（NULL），confirm/append 一律 fail-closed 要求重开。
ALTER TABLE memory_view_receipts
  ADD COLUMN content_version INTEGER;
    """),
    (29, """
-- OAuth 动态授权（2026-10-05 宿主用户裁定：连接后输密码换临时
-- token，两个密码各映射一个身份——网页登录密码→qiaosheng、
-- MCP 密码→jiaming；替代静态长驻 token 的发放方式）
CREATE TABLE principal_credentials(
  principal_id TEXT PRIMARY KEY REFERENCES principals(principal_id),
  password_hash TEXT NOT NULL,      -- PBKDF2-SHA256(salt, password) hex
  salt TEXT NOT NULL,
  iterations INTEGER NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE oauth_clients(
  client_id TEXT PRIMARY KEY,
  client_name TEXT,
  redirect_uris TEXT NOT NULL,      -- JSON 数组（动态注册时声明）
  created_at TEXT NOT NULL
);
CREATE TABLE oauth_codes(
  code TEXT PRIMARY KEY,
  client_id TEXT NOT NULL,
  principal_id TEXT NOT NULL,       -- 登录页密码命中的身份（签发依据）
  redirect_uri TEXT NOT NULL,
  code_challenge TEXT,
  scopes TEXT NOT NULL,
  resource TEXT,
  expires_at REAL NOT NULL,         -- epoch 秒；TTL 5 分钟
  consumed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE oauth_refresh_tokens(
  refresh_hash TEXT PRIMARY KEY,    -- SHA256(refresh_token)
  client_id TEXT NOT NULL,
  principal_id TEXT NOT NULL,
  scopes TEXT NOT NULL,
  expires_at REAL NOT NULL,
  rotated_from TEXT                 -- 轮换链（旧 hash，审计可追）
);
CREATE INDEX idx_oauth_codes_expiry ON oauth_codes(expires_at);
-- 既有静态 token 不受影响（expires_at NULL = 永久）；OAuth 发的
-- access token 带过期，authenticate 侧 fail-closed 校验
ALTER TABLE client_bindings ADD COLUMN expires_at REAL;
"""),
    (30, """
-- ===== estómago 生命周期 WP1：在线原文 live ingest（2026-10-05）=====
-- 契约：docs/specs/MARIPOSA_LIFECYCLE_v1.0（联合装订，estómago 侧
-- client.ts/archive-sync.ts 为对端实现）。live_delta 是有限追加事务，
-- 不是整房间快照；每条修订=新的不可变 source_messages 行（不覆盖）。

-- 受限服务凭据：binding 级 capability 白名单（JSON 数组；NULL=不限）。
-- 在 registry.invoke 分发前强制——tools/list 与 HTTP 同源过滤，不能
-- 只藏工具列表而 HTTP 仍可调（方案 §8）
ALTER TABLE client_bindings ADD COLUMN capabilities_allowlist TEXT;

-- 批次区分导出快照与在线增量（既有行回填 export_snapshot）
ALTER TABLE source_import_batches ADD COLUMN kind TEXT NOT NULL
  DEFAULT 'export_snapshot' CHECK(kind IN ('export_snapshot','live_delta'));

-- stream 授权：一个受限凭据 ↔ 一条 stream（origin 实例/房间/说话人/
-- scope 服务端钉死；客户端参数只定位不授权）
CREATE TABLE source_stream_grants(
  grant_id TEXT PRIMARY KEY,
  stream_id TEXT NOT NULL UNIQUE,
  origin_instance TEXT NOT NULL,
  origin_conversation_id TEXT NOT NULL,
  allowed_senders TEXT NOT NULL,   -- JSON 数组 ['user','assistant'] 子集
  owner_scope TEXT NOT NULL,
  binding_id TEXT NOT NULL REFERENCES client_bindings(binding_id),
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL,
  revoked_at TEXT
);

-- 在线修订谱系：(stream, origin 消息, revision) 唯一 → 不可变 Source 行
CREATE TABLE source_live_revisions(
  stream_id TEXT NOT NULL,
  origin_message_id TEXT NOT NULL,
  revision INTEGER NOT NULL CHECK(revision >= 1),
  source_conversation_id TEXT NOT NULL REFERENCES source_conversations(id),
  source_message_id TEXT NOT NULL REFERENCES source_messages(id),
  origin_conversation_id TEXT NOT NULL,
  conversation_sequence INTEGER NOT NULL,
  previous_revision INTEGER,
  predecessor_message_id TEXT,
  predecessor_revision INTEGER,
  sender TEXT NOT NULL CHECK(sender IN ('user','assistant')),
  published_kind TEXT NOT NULL,
  occurred_at TEXT, received_at TEXT, published_at TEXT,
  content_hash TEXT NOT NULL,
  operation_id TEXT NOT NULL,
  ingested_at TEXT NOT NULL,
  PRIMARY KEY(stream_id, origin_message_id, revision)
);
CREATE INDEX idx_slr_conv ON source_live_revisions(source_conversation_id);
CREATE INDEX idx_slr_op ON source_live_revisions(operation_id);

-- 在线修订换代标记：新修订落库时旧行置 1——默认投影（会话分页/检索
-- 投影）只显最新有效修订；旧行保留供证据读取（按 id 仍可取）
ALTER TABLE source_messages ADD COLUMN live_superseded INTEGER NOT NULL
  DEFAULT 0;
"""),
    (31, """
-- ===== estómago 生命周期 WP2：hold 领域回执 + 钉住成员的来源绑定 =====
-- memory.hold 增量：operation_id（宿主自动化路径必带）+ source_selections
-- （有序、版本固定的片段）。绑定不再只钉首尾 hash——中间每条消息的
-- 修订与次序都进 manifest（旧首尾字段保留兼容，值=首/末成员）

CREATE TABLE memory_source_binding_members(
  binding_id TEXT NOT NULL REFERENCES memory_source_bindings(binding_id),
  ordinal INTEGER NOT NULL,
  source_message_id TEXT NOT NULL REFERENCES source_messages(id),
  content_hash TEXT NOT NULL,
  start_char_offset INTEGER,
  end_char_offset INTEGER,
  PRIMARY KEY(binding_id, ordinal)
);
CREATE INDEX idx_msbm_msg ON memory_source_binding_members(source_message_id);
"""),
(32, """
-- ===== 2026-10-05 宿主用户裁定：why_remember 字段删除 =====
-- 1) 桶编号持久计数表（fresh 基线已含；此处旧库补建）。心情层
--    CHECK 保持原样——曾误加 retrospective 值，随窗口回滚一并
--    撤销（见 service._validate_mood 勘误注释）
CREATE TABLE IF NOT EXISTS bucket_id_counters(
  category TEXT PRIMARY KEY,
  next INTEGER NOT NULL CHECK(next > 0)
);
-- 2) memory_versions.why_remember 物理删除由 migrate() 内
--    _drop_deleted_columns 按 pragma 形态分叉执行（编号迁移无法
--    表达"列存在才删"；列已在基线 CREATE 中移除）
"""),
(33, """
-- ===== episode（她批 2026-10-07）：语义事件当前态表 =====
-- 蓝图 §6.1 最小模型；短标签≤80 码点仅导航不参与检索；无叙事正文槽
CREATE TABLE IF NOT EXISTS semantic_episodes(
  episode_id TEXT PRIMARY KEY,
  scope_id TEXT NOT NULL,
  label TEXT NOT NULL CHECK(length(label) <= 80),
  state TEXT NOT NULL CHECK(state IN ('OPEN','QUIESCENT','CLOSED')),
  revision INTEGER NOT NULL CHECK(revision >= 1),
  source_selections_json TEXT NOT NULL DEFAULT '[]',
  terminal_source_ref TEXT,
  decision_source_refs_json TEXT NOT NULL DEFAULT '[]',
  last_reason_code TEXT,
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  closed_recorded_at TEXT
);
CREATE INDEX idx_episodes_scope ON semantic_episodes(scope_id, state, updated_at DESC);
"""),
    # 34（复审返修 2026-10-07 R06/R09）：episode 操作身份与授权映射表。
    # 教训：新表必须进**新版本号**迁移——塞进已应用的旧迁移体，既有库按
    # 版本跳过永远建不出来（测试全绿是因每次重建库走全量 DDL）。
    (34, """
CREATE TABLE IF NOT EXISTS episode_operations(
  operation_key TEXT PRIMARY KEY,
  principal_id TEXT NOT NULL,
  payload_hash TEXT NOT NULL,
  result_json TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS episode_scope_grants(
  scope_id TEXT NOT NULL,
  principal_id TEXT NOT NULL,
  actions TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY(scope_id, principal_id)
);
"""),
    # 35（MANUAL_HANDOFF_JUDGE_SWITCH_V1，2026-10-08 她裁定）：召回判断
    # 总开关持久正本（部署级单行）。estómago 不存副本；env 只作首次导入。
    # 缺行/坏行/未知 provider=未配置（阻断正文）≠ 关闭；enabled=0 是唯一
    # "人工关闭"形态（零判断调用+候选全集分页）。
    (35, """
CREATE TABLE IF NOT EXISTS recall_judge_policy(
  id INTEGER PRIMARY KEY CHECK(id = 1),
  revision INTEGER NOT NULL CHECK(revision >= 1),
  enabled INTEGER NOT NULL CHECK(enabled IN (0, 1)),
  provider TEXT,
  model_id TEXT,
  allowed_data TEXT NOT NULL DEFAULT '{}',
  updated_by TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS recall_judge_policy_history(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  revision INTEGER NOT NULL,
  enabled INTEGER NOT NULL,
  provider TEXT,
  model_id TEXT,
  changed_by TEXT NOT NULL,
  idempotency_key TEXT,
  created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_judge_policy_history_idem
  ON recall_judge_policy_history(idempotency_key)
  WHERE idempotency_key IS NOT NULL;
"""),
    (36, """
-- ===== 原文层会话摘要（2026-10-10）：官方导出的 summary 入库 =====
-- 仅展示证据，不参与检索/绑定；已有库由导入回填（importer 在后续
-- 导入时对已存在会话仅在 draft 带非空摘要时更新该列）。
ALTER TABLE source_conversations ADD COLUMN summary TEXT;
"""),
    (37, """
-- Independent anniversary dates are retired. Preserve historical records in
-- read-only archive tables; memory category 'anniversary' is unrelated.
ALTER TABLE anniversary_definitions RENAME TO legacy_anniversary_definitions;
ALTER TABLE anniversary_occurrences RENAME TO legacy_anniversary_occurrences;

CREATE TRIGGER legacy_anniversary_definitions_no_insert
BEFORE INSERT ON legacy_anniversary_definitions BEGIN
  SELECT RAISE(ABORT, 'RETIRED_ARCHIVE_READ_ONLY');
END;
CREATE TRIGGER legacy_anniversary_definitions_no_update
BEFORE UPDATE ON legacy_anniversary_definitions BEGIN
  SELECT RAISE(ABORT, 'RETIRED_ARCHIVE_READ_ONLY');
END;
CREATE TRIGGER legacy_anniversary_definitions_no_delete
BEFORE DELETE ON legacy_anniversary_definitions BEGIN
  SELECT RAISE(ABORT, 'RETIRED_ARCHIVE_READ_ONLY');
END;
CREATE TRIGGER legacy_anniversary_occurrences_no_insert
BEFORE INSERT ON legacy_anniversary_occurrences BEGIN
  SELECT RAISE(ABORT, 'RETIRED_ARCHIVE_READ_ONLY');
END;
CREATE TRIGGER legacy_anniversary_occurrences_no_update
BEFORE UPDATE ON legacy_anniversary_occurrences BEGIN
  SELECT RAISE(ABORT, 'RETIRED_ARCHIVE_READ_ONLY');
END;
CREATE TRIGGER legacy_anniversary_occurrences_no_delete
BEFORE DELETE ON legacy_anniversary_occurrences BEGIN
  SELECT RAISE(ABORT, 'RETIRED_ARCHIVE_READ_ONLY');
END;
"""),
    (38, """
-- ===== 十分类 CHECK（2026-10-17 她裁定加 diary"日记"）：A08 同款重建路径，
-- 数据逐行保留。
CREATE TABLE memory_categories_new(
  memory_id TEXT NOT NULL REFERENCES memories(memory_id),
  category TEXT NOT NULL CHECK(category IN
    ('daily','milestone','sad','sweet','date','plan','sex','anniversary',
     'reloplay','diary')),
  added_by TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY(memory_id, category)
);
INSERT INTO memory_categories_new SELECT * FROM memory_categories;
DROP TABLE memory_categories;
ALTER TABLE memory_categories_new RENAME TO memory_categories;
CREATE INDEX idx_categories_category ON memory_categories(category);
"""),
    (39, """
-- ===== 我们的话只剩原文（2026-10-18 她裁定）：删 expression_kind 列。
-- 概括/转述通道整体退役——话语一律为原文（勾选式录入，说话人跟随
-- 出处）。生产数据 84 行全部为 unspecified/verbatim，零 paraphrase，
-- 删列无损。
ALTER TABLE memory_our_words DROP COLUMN expression_kind;
"""),
    (40, """
-- Event evidence is an explicit semantic selection, never inferred from quotes.
-- Reuse bindings and member manifests; do not duplicate raw messages.
CREATE TABLE memory_source_spans (
  binding_id TEXT PRIMARY KEY REFERENCES memory_source_bindings(binding_id) ON DELETE CASCADE,
  binding_version INTEGER NOT NULL DEFAULT 1 CHECK(binding_version > 0)
);
"""),
    (41, """
-- GLM_VOICE_UNIFICATION（02§4/§5.2）：Source 附属信息——宿主专用补同步。
-- 正文/修订谱系不动（不改正文、不换 hash）；媒体引用/通话/观察关联幂等追加。
CREATE TABLE source_message_attachments_meta(
  operation_id TEXT PRIMARY KEY,
  stream_id TEXT NOT NULL,
  origin_message_id TEXT NOT NULL,
  revision INTEGER NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('media','call','observation')),
  payload_json TEXT NOT NULL,
  source_message_id TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_src_att_meta_msg
  ON source_message_attachments_meta(stream_id, origin_message_id, revision);
"""),
    (42, """
-- A05（联合审计 2026-10-27）读取面：精确读按 source_message_id 反查附属元数据
-- （写入仍走 operation_id 主键与 (stream,origin,revision) 索引；本索引只服务详情读取）。
CREATE INDEX IF NOT EXISTS idx_src_att_meta_smid
  ON source_message_attachments_meta(source_message_id);
"""),
    (43, """
-- 近期引用热度（宿主用户 2026-11-07 裁定）：episode 引用时刻列——
-- start/continue/correct 引用集合变化时刷新；pause/label 类转移不动。
ALTER TABLE semantic_episodes ADD COLUMN last_ref_at TEXT;
"""),
    (44, """
-- 2026-11-27 日历统一映射裁定（§11）：对象创建可信触发来源元数据。
-- 取值：chat / direct / heartbeat / autonomous / unknown；历史记录默认 unknown，不猜来源。
ALTER TABLE memories ADD COLUMN origin_trigger TEXT NOT NULL DEFAULT 'unknown';
ALTER TABLE plans ADD COLUMN origin_trigger TEXT NOT NULL DEFAULT 'unknown';
CREATE INDEX IF NOT EXISTS idx_memories_origin ON memories(origin_trigger, memory_date);
CREATE INDEX IF NOT EXISTS idx_plans_origin ON plans(origin_trigger);
"""),
    (45, """
-- 2026-11-27 独立复审 P1（§5.9）：将历史上仅有明确合法 YYYY-MM-DD date_end 且无 due_at 的
-- 计划版本一次性归一到权威列 plan_versions.due_at（all_day=1）；仅含 starts_at 的计划保持
-- due_at IS NULL（待补计划日期），不伪造 DDL。
UPDATE plan_versions
   SET due_at = trim(date_end),
       all_day = 1
 WHERE due_at IS NULL
   AND date_end IS NOT NULL
   AND length(trim(date_end)) = 10
   AND date(trim(date_end)) = trim(date_end);
"""),
    (46, """
-- 2026-11-27 二轮复审 P1-3（§5.9）：由 _apply 在同事务内调用 plans.normalize_legacy_date_end_in_tx，
-- 复用唯一 parse_stored_due 规则将含明确带时区 ISO date_end（及任意剩余合法全天 date_end）
-- 的旧计划版本归一到 plan_versions.due_at 并保留原始精度与 all_day；仅 starts_at 行仍保留待补。
SELECT 1;
"""),
    (47, """
-- 2026-11-30 双作者日记。复用 memories / memory_versions 正文；只新增
-- 日记开窗选择关系。10-13 已退役的通用 pinned 列不复活、不迁移旧标记。
CREATE TABLE diary_pins(
  memory_id TEXT PRIMARY KEY REFERENCES memories(memory_id),
  pinned_at TEXT NOT NULL,
  pinned_by TEXT NOT NULL REFERENCES principals(principal_id)
);
"""),
    (48, """
-- 2026-11-30 日记审计整改：轻量自由心情（与普通记忆 memory_moods 解耦）、
-- 对称已读追踪（写/改自读、对方未读）、对称删除审批（自删直删、删对方需审批）。
CREATE TABLE diary_moods(
  memory_id TEXT PRIMARY KEY REFERENCES memories(memory_id) ON DELETE CASCADE,
  mood TEXT NOT NULL,
  updated_by TEXT NOT NULL REFERENCES principals(principal_id),
  updated_at TEXT NOT NULL
);

CREATE TABLE diary_reads(
  memory_id TEXT NOT NULL REFERENCES memories(memory_id) ON DELETE CASCADE,
  reader_principal TEXT NOT NULL REFERENCES principals(principal_id),
  read_at TEXT NOT NULL,
  PRIMARY KEY(memory_id, reader_principal)
);
CREATE INDEX idx_diary_reads_reader ON diary_reads(reader_principal, memory_id);

CREATE TABLE diary_deletion_requests(
  request_id TEXT PRIMARY KEY,
  memory_id TEXT NOT NULL,
  requester_principal TEXT NOT NULL REFERENCES principals(principal_id),
  approver_principal TEXT NOT NULL REFERENCES principals(principal_id),
  reason TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending'
    CHECK(status IN ('pending', 'approved', 'rejected', 'withdrawn', 'superseded')),
  rejection_reason TEXT,
  created_at TEXT NOT NULL,
  decided_at TEXT
);
CREATE INDEX idx_diary_del_req_memory ON diary_deletion_requests(memory_id, status);
CREATE INDEX idx_diary_del_req_approver ON diary_deletion_requests(approver_principal, status);
"""),
    (49, """
-- 已知作者曾写下本篇。保留双方已有的阅读时间，不推断另一方是否阅读。
INSERT INTO diary_reads(memory_id, reader_principal, read_at)
SELECT m.memory_id, v.authored_by, m.created_at
FROM memory_categories c JOIN memories m ON m.memory_id=c.memory_id
JOIN memory_versions v ON v.memory_id=m.memory_id AND v.version_no=m.current_version_no
WHERE c.category='diary' AND v.authored_by IN ('qiaosheng', 'jiaming')
ON CONFLICT(memory_id, reader_principal) DO NOTHING;

-- 历史日记解除原文绑定。删除成员后删除绑定，事件区间随其外键级联。
DELETE FROM memory_source_binding_members WHERE binding_id IN (
    SELECT b.binding_id FROM memory_source_bindings b JOIN memory_categories c
    ON c.memory_id=b.memory_id WHERE c.category='diary'
);
DELETE FROM memory_source_bindings WHERE memory_id IN (
    SELECT memory_id FROM memory_categories WHERE category='diary'
);
UPDATE memory_our_words SET source_ref=NULL,
    source_binding_version=source_binding_version + CASE WHEN source_ref<>'' THEN 1 ELSE 0 END
WHERE source_ref IS NOT NULL AND memory_id IN (
    SELECT memory_id FROM memory_categories WHERE category='diary'
);
"""),
    (50, """
-- v49 清掉当时的原文绑定。封闭写入口后，再处理 v49 期间可能新增的残留。
DELETE FROM memory_source_binding_members WHERE binding_id IN (
    SELECT b.binding_id FROM memory_source_bindings b JOIN memory_categories c
    ON c.memory_id=b.memory_id WHERE c.category='diary'
);
DELETE FROM memory_source_bindings WHERE memory_id IN (
    SELECT memory_id FROM memory_categories WHERE category='diary'
);
UPDATE memory_our_words SET source_ref=NULL,
    source_binding_version=source_binding_version + CASE WHEN source_ref<>'' THEN 1 ELSE 0 END
WHERE source_ref IS NOT NULL AND memory_id IN (
    SELECT memory_id FROM memory_categories WHERE category='diary'
);
CREATE INDEX IF NOT EXISTS idx_audit_diary_created
ON audit_events(actor_principal, resource_id) WHERE event_type='diary.created';
DELETE FROM memory_mood_tags WHERE memory_id IN (
    SELECT memory_id FROM memory_categories WHERE category='diary'
);
"""),
    (51, """
-- Older dedicated writes recorded the server audit time but did not attach the
-- actual creation timestamp. Enrich that fact while its canonical bucket exists.
UPDATE audit_events AS a SET payload=json_set(COALESCE(a.payload,'{}'),'$.created_at',
  (SELECT m.created_at FROM memories m WHERE m.memory_id=a.resource_id))
WHERE a.event_type='diary.created' AND json_extract(a.payload,'$.created_at') IS NULL
  AND EXISTS(SELECT 1 FROM memory_categories c WHERE c.memory_id=a.resource_id AND c.category='diary');
INSERT INTO audit_events(event_id,event_type,occurred_at,actor_principal,resource_id,payload)
SELECT 'legacy-diary-created:' || m.memory_id, 'diary.created', strftime('%Y-%m-%dT%H:%M:%fZ','now'),
       v.authored_by, m.memory_id, json_object('created_at',m.created_at,'origin','legacy_diary')
FROM memories m JOIN memory_categories c ON c.memory_id=m.memory_id AND c.category='diary'
JOIN memory_versions v ON v.memory_id=m.memory_id AND v.version_no=m.current_version_no
WHERE v.authored_by IN ('jiaming','qiaosheng') AND NOT EXISTS (
 SELECT 1 FROM audit_events a WHERE a.event_type='diary.created' AND a.resource_id=m.memory_id);
"""),
    (52, """
CREATE INDEX idx_diary_request_page ON diary_deletion_requests(created_at DESC, request_id DESC);
"""),
    (53, """
CREATE TABLE diary_dispatch_permissions(
  operation_id TEXT PRIMARY KEY,
  binding_id TEXT NOT NULL,
  memory_id TEXT NOT NULL,
  version INTEGER,
  phase TEXT NOT NULL CHECK(phase IN ('active','released'))
);
CREATE INDEX idx_diary_dispatch_active ON diary_dispatch_permissions(memory_id) WHERE phase='active';
CREATE INDEX idx_audit_memory_creation_feed ON audit_events(actor_principal,occurred_at,resource_id)
  WHERE event_type='memory.created';
CREATE INDEX idx_audit_activity_deletions ON audit_events(event_type,resource_id,occurred_at)
  WHERE event_type IN ('memory.deleted','diary.deleted');
"""),
    (54, "-- Retire legacy diary recall projections after the read paths exclude them.\n"),
]


WORKSPACE_MIGRATIONS: list[tuple[int, str]] = [
    (8, """
-- ===== 迁移链压缩（审计 1005B，2026-10-06）：净效果等价收口 =====
-- 旧链 [4,2,1,6,7] 在 fresh 库上"建了又删"净效果 0 表：迁移 1 的
-- 70 行 recall_* DDL 与 RUNTIME 迁移 1 逐字重复（recall_sessions 只
-- 在 runtime 库建，workspace 里全是外键悬空的死表）；迁移 2 的
-- task_leases 被迁移 6 删；4/6/7 是三批重复退役 DROP。
-- 本迁移 = 4∪6∪7 的 DROP 并集（全 IF EXISTS）：
--   fresh 库：全 no-op，终态与旧链一致（零表）；
--   已应用旧链的库（schema_migrations 含 1/2/4/6/7）：no-op；
--   半途库（如只应用过 1/2）：一次收敛到同一终态。
-- 旧编号 1/2/4/6/7 退役不再复用；此后迁移只追加不改写（迁移 1 曾被
-- 就地追改——已部署库的档案与仓库文件不再一致的教训，1005B 收口）。
DROP TABLE IF EXISTS v2_review_items;
DROP TABLE IF EXISTS v2_proposal_versions;
DROP TABLE IF EXISTS worker_runs;
DROP TABLE IF EXISTS proposal_versions;
DROP TABLE IF EXISTS work_items;
DROP TABLE IF EXISTS workspace_task_leases;
DROP TABLE IF EXISTS recall_query_revisions;
DROP TABLE IF EXISTS recall_candidates;
DROP TABLE IF EXISTS recall_attempts;
DROP TABLE IF EXISTS recall_receipts;
DROP TABLE IF EXISTS recall_operation_keys;
"""),
]



def migrate() -> None:
    config.ensure_dirs()
    # 审计 2026-10-03（恒真断言揭出）：sqlite3.connect 会先落一个空
    # 库文件再做身份检查——"拒绝静默建库"必须在连接前按文件存在性
    # 拒绝，不留空壳库文件
    for _db_path in (config.FORMAL_DB, config.WORKSPACE_DB):
        if not _db_path.exists() and not config.ALLOW_DB_CREATE:
            raise RuntimeError(
                "目标路径下没有既有数据库且未显式 MARIPOSA_ALLOW_CREATE=1："
                "拒绝静默创建新的正式/工作区库（OPS-RECALL-01）。生产首次"
                "建库或迁移到新数据根时请显式设置该变量并在完成后关闭。")
    with db.formal() as conn:
        _require_identity(conn, "formal_v1")
        _apply(conn, FORMAL_MIGRATIONS)
        _drop_deleted_columns(conn)
        _stamp_identity(conn, "formal_v1")
    with db.workspace() as conn:
        _require_identity(conn, "workspace_v1")
        _apply(conn, WORKSPACE_MIGRATIONS)
        _stamp_identity(conn, "workspace_v1")


def _drop_deleted_columns(conn) -> None:
    """已删除字段的物理清理（幂等；对号入座的编号迁移无法表达
    "列存在才删"，只能按 pragma 实测形态分叉）。

    2026-10-05 宿主用户裁定删除 why_remember（解释槽归心情层）：
    - 检索无影响——S03 禁检裁定（2026-09-30）起投影只含事件正文；
    - 旧版本行的 payload_hash 只写不校验（无重算比对路径），删列
      不破坏既有版本不可变回执。
    """
    cols = {r["name"] for r in conn.execute(
        "PRAGMA table_info(memory_versions)")}
    if "why_remember" in cols:
        conn.execute("ALTER TABLE memory_versions"
                     " DROP COLUMN why_remember")
    # 2026-10-13 她裁定：死列清理——pinned/protected/anchor（遗忘
    # 退役后无消费方）+ memory_tags 表（tags.add/by_tag 已删）
    mcols = {r["name"] for r in conn.execute(
        "PRAGMA table_info(memories)")}
    for dead in ("pinned", "protected", "anchor"):
        if dead in mcols:
            conn.execute(f"ALTER TABLE memories DROP COLUMN {dead}")
    if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND"
            " name='memory_tags'").fetchone():
        conn.execute("DROP INDEX IF EXISTS idx_memory_tags")
        conn.execute("DROP TABLE memory_tags")
    # 2026-10-13 她裁定：memory_reengagements 表删除（第一版"回访
    # 记录"概念：生产 0 行 0 调用，capability/服务同批清除）
    if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND"
            " name='memory_reengagements'").fetchone():
        conn.execute("DROP TABLE memory_reengagements")
    # 2026-10-13 她裁定：handoffs 表删除（第一版遗留的交接便言，
    # capability/服务已清，审计日志零真实调用）
    if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND"
            " name='handoffs'").fetchone():
        conn.execute("DROP TABLE handoffs")


def _require_identity(conn, expected: str) -> None:
    """启动身份校验（v1.4 §10.1 / OPS-RECALL-01）。

    - 全新空库：必须显式 MARIPOSA_ALLOW_CREATE=1（测试根由 conftest 打开；
      生产首建/换根走显式允许），否则启动失败，不静默建空正式库；
    - 已有库：mariposa_db_meta.identity 不匹配时拒绝（防错误文件冒名）。
      迁移 13 之前的旧库无 meta 行，视为待补章的既有正式库，放行补章。
    """
    fresh = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'"
    ).fetchone() is None and conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='work_items'"
    ).fetchone() is None
    has_meta = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table'"
        " AND name='mariposa_db_meta'").fetchone()
    if has_meta:
        row = conn.execute(
            "SELECT value FROM mariposa_db_meta WHERE key='identity'").fetchone()
        if row is not None:
            if row["value"] != expected:
                raise RuntimeError(
                    f"数据库身份不匹配：期望 {expected}，实际 {row['value']}"
                    "（可能指向了错误的库文件；拒绝启动）。")
            return
    if fresh and not config.ALLOW_DB_CREATE:
        raise RuntimeError(
            "目标路径下没有既有数据库且未显式 MARIPOSA_ALLOW_CREATE=1："
            "拒绝静默创建新的正式/工作区库（OPS-RECALL-01）。生产首次"
            "建库或迁移到新数据根时请显式设置该变量并在完成后关闭。")


def _stamp_identity(conn, identity: str) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS mariposa_db_meta("
        " key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute(
        "INSERT OR IGNORE INTO mariposa_db_meta(key, value)"
        " VALUES('identity', ?)", (identity,))


RUNTIME_MIGRATIONS: list[tuple[int, str]] = [
    (1, """
CREATE TABLE recall_sessions(
  session_id TEXT PRIMARY KEY,
  principal_id TEXT NOT NULL,
  conversation_scope TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL CHECK(status IN
    ('ACTIVE','AMBIGUOUS','CONFLICT','DEGRADED','BUDGET_EXHAUSTED',
     'RESOLVED','CANCELLED','EXPIRED','STALE_RETRY_REQUIRED')),
  current_revision INTEGER NOT NULL DEFAULT 0,
  current_burst INTEGER NOT NULL DEFAULT 1,
  rounds_used INTEGER NOT NULL DEFAULT 0,
  bursts_used INTEGER NOT NULL DEFAULT 1,
  policy_version TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  expires_at TEXT NOT NULL
);
CREATE INDEX idx_recall_sessions_expiry ON recall_sessions(expires_at, status);

CREATE TABLE recall_query_revisions(
  session_id TEXT NOT NULL REFERENCES recall_sessions(session_id),
  revision INTEGER NOT NULL,
  request_ref TEXT,
  query_plan TEXT NOT NULL,
  change_reason TEXT,
  burst_no INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  PRIMARY KEY(session_id, revision)
);

CREATE TABLE recall_candidates(
  session_id TEXT NOT NULL REFERENCES recall_sessions(session_id),
  candidate_ref TEXT NOT NULL,
  resource_ref TEXT NOT NULL,
  channel TEXT NOT NULL,
  representation TEXT NOT NULL,
  content_version TEXT,
  representation_version TEXT,
  state TEXT NOT NULL CHECK(state IN
    ('seen','rejected','accepted','deferred')),
  score_ref TEXT,
  reject_target TEXT,
  first_seen_revision INTEGER NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY(session_id, candidate_ref)
);
CREATE INDEX idx_recall_candidates_resource ON recall_candidates(session_id, resource_ref);

CREATE TABLE recall_attempts(
  session_id TEXT NOT NULL REFERENCES recall_sessions(session_id),
  operation_id TEXT NOT NULL,
  revision INTEGER NOT NULL,
  burst_no INTEGER NOT NULL,
  kind TEXT NOT NULL,
  status TEXT NOT NULL CHECK(status IN
    ('reserved','running','completed','failed','cancelled')),
  budget_snapshot TEXT,
  provider_versions TEXT,
  error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY(session_id, operation_id)
);

CREATE TABLE recall_receipts(
  session_id TEXT NOT NULL REFERENCES recall_sessions(session_id),
  receipt_id TEXT PRIMARY KEY,
  resource_ref TEXT NOT NULL,
  content_version TEXT,
  representation_version TEXT,
  permission_version TEXT,
  valid_at TEXT NOT NULL,
  expires_at TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX idx_recall_receipts_resource
  ON recall_receipts(session_id, resource_ref);

CREATE TABLE recall_operation_keys(
  principal_id TEXT NOT NULL,
  operation_key TEXT NOT NULL,
  result_ref TEXT,
  created_at TEXT NOT NULL,
  PRIMARY KEY(principal_id, operation_key)
);
-- status/payload_hash/updated_at 列由 migration 3 统一补出
--（fresh 库也走 ALTER，避免双处定义漂移）
"""),
    (2, """
-- Jev 派生缓存：只保存指纹、标量判断与版本元数据，不保存记忆正文。
-- 与 Recall Session TTL 解耦；缓存可删除重建，绝不是正式记忆真源。
CREATE TABLE jev_rerank_cache(
  cache_key TEXT PRIMARY KEY,
  query_fingerprint TEXT NOT NULL,
  candidate_fingerprint TEXT NOT NULL,
  candidate_ref TEXT NOT NULL,
  candidate_version TEXT,
  representation_version TEXT,
  projection_version TEXT,
  requested_model TEXT NOT NULL,
  resolved_model TEXT,
  prompt_version TEXT NOT NULL,
  policy_version TEXT NOT NULL,
  schema_version TEXT NOT NULL,
  relevance_signal REAL NOT NULL,
  evaluation_status TEXT NOT NULL,
  provider_receipt_id TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  last_used_at TEXT NOT NULL
);
CREATE INDEX idx_jev_rerank_candidate
  ON jev_rerank_cache(candidate_ref, candidate_version);
CREATE INDEX idx_jev_rerank_last_used
  ON jev_rerank_cache(last_used_at);

-- 静态 feature 缓存底座：只供以后明确批准的 derived feature 使用。
-- 不自动生成“心情/分类”等业务字段，更不得覆盖正式 memory 数据。
CREATE TABLE jev_feature_cache(
  feature_key TEXT PRIMARY KEY,
  resource_ref TEXT NOT NULL,
  content_version TEXT,
  projection_version TEXT,
  feature_name TEXT NOT NULL,
  feature_schema_version TEXT NOT NULL,
  requested_model TEXT NOT NULL,
  resolved_model TEXT,
  feature_value TEXT NOT NULL,
  provider_receipt_id TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  last_used_at TEXT NOT NULL
);
CREATE INDEX idx_jev_feature_resource
  ON jev_feature_cache(resource_ref, content_version, feature_name);
"""),
    (3, """
-- ===== 审计 F26/F07：runtime 操作幂等原子认领 =====
-- 旧库补列（新库已由 migration 1 直接建出）：status 三态
-- running/completed/failed；payload_hash 区分同 key 异请求。
-- 既有行 result_ref 有值视为 completed（默认值兼容），NULL 行
-- 会被当作可重新认领的失败记录，安全。
ALTER TABLE recall_operation_keys ADD COLUMN status TEXT NOT NULL DEFAULT 'completed';
ALTER TABLE recall_operation_keys ADD COLUMN payload_hash TEXT;
ALTER TABLE recall_operation_keys ADD COLUMN updated_at TEXT;
"""),
    (4, """
-- ===== Recall 幂等与崩溃恢复（commit-at-end，2026-09-29）=====
-- 预算事实源改为"成功提交的 round 记录"；session 行上的 rounds_used
-- 不再是权威（读时由本表派生覆盖）。旧数据按 rounds_used 数量回填
-- round 行（burst 窗口按默认 RECALL_BURST_ROUNDS=3 推算；若部署曾改
-- 该配置，仅影响旧 session 的 burst 归属展示，不影响总量语义）。
CREATE TABLE recall_rounds(
  session_id TEXT NOT NULL REFERENCES recall_sessions(session_id),
  round_no INTEGER NOT NULL,
  burst_no INTEGER NOT NULL DEFAULT 1,
  operation_key TEXT,
  created_at TEXT NOT NULL,
  PRIMARY KEY(session_id, round_no)
);
CREATE INDEX idx_recall_rounds_op ON recall_rounds(operation_key);
INSERT INTO recall_rounds(session_id, round_no, burst_no, operation_key, created_at)
WITH RECURSIVE seq(sid, n) AS (
  SELECT session_id, 1 FROM recall_sessions WHERE rounds_used > 0
  UNION ALL
  SELECT sid, n + 1 FROM seq
  WHERE n < (SELECT rounds_used FROM recall_sessions WHERE session_id = sid)
)
SELECT sid, n, ((n - 1) / 3) + 1, NULL,
       (SELECT updated_at FROM recall_sessions WHERE session_id = sid)
FROM seq;
-- commit-at-end 模型不存在中间态：清掉上一阶段的 running/failed 残留
--（running 行的副作用状态不可知，删除后同 key 重试将重新完整计算）
DELETE FROM recall_operation_keys WHERE status <> 'completed';
"""),
    (5, """
-- ===== 审计 N08：无法验证身份/结果的旧 operation 行清理 =====
-- commit-at-end 下重试会重新完整计算，删除这些行只是让旧缓存响应
-- 失效，不产生副作用风险（重放本就必须通过当前状态重校验）。
-- payload_hash 为 NULL 的旧 completed 行无法验证同 key 异请求；
-- result_ref 为空的行无法重放。
DELETE FROM recall_operation_keys
 WHERE payload_hash IS NULL OR result_ref IS NULL OR result_ref = '';
"""),
    (6, """
-- ===== WP04/S13：Round1 成功回执 + round 逻辑类别 =====
-- 回执绑定 session/revision/plan hash/scope hash/policy/覆盖/judge
-- 统计——recall_attempts 的 completed 不再被当作 Jev 正常证据。
CREATE TABLE recall_round1_receipts(
  session_id TEXT NOT NULL,
  revision INTEGER NOT NULL,
  plan_hash TEXT NOT NULL,
  scope_hash TEXT NOT NULL,
  policy_version TEXT NOT NULL,
  round_kind TEXT NOT NULL DEFAULT 'memory',
  methods TEXT NOT NULL DEFAULT '{}',
  coverage TEXT NOT NULL DEFAULT '{}',
  candidate_set_hash TEXT NOT NULL,
  judged_count INTEGER NOT NULL DEFAULT 0,
  unavailable_count INTEGER NOT NULL DEFAULT 0,
  unjudged_count INTEGER NOT NULL DEFAULT 0,
  delivery_action TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY(session_id, revision)
);
-- S17：区分 logical kind（memory/words/raw）与记录序号
ALTER TABLE recall_rounds ADD COLUMN kind TEXT NOT NULL DEFAULT 'memory';
"""),
    (7, """
-- ===== 三轮复审#2：raw round2 分页游标（服务端签发，单活跃） =====
-- 翻页是同一 logical raw round 的延续：不消耗新轮、不触发
-- no_prior_raw_round 门禁。token 服务端生成，绑定当前
-- session/revision/burst；翻尽、refine 前进 revision/burst 或
-- 重签发即失效（单活跃游标，旧 token 不可重放）。
CREATE TABLE recall_raw_continuations(
  session_id TEXT NOT NULL,
  revision INTEGER NOT NULL,
  burst_no INTEGER NOT NULL,
  token TEXT NOT NULL,
  next_offset INTEGER NOT NULL,
  issued_at TEXT NOT NULL,
  PRIMARY KEY(session_id, revision, burst_no)
);
"""),
    (8, """
-- ===== 全量审计 P1-01（2026-10-01）：Round1 完成事实显式化 =====
-- 统计回执不再隐含"本 revision 真正完整完成"：completed 只在
-- mark_round1_complete=True 的同一最终事务里置 1。旧数据默认 0
--（不可证明则不可升级——旧 session 的 round2 升级被拒，不伪造）。
ALTER TABLE recall_round1_receipts
  ADD COLUMN completed INTEGER NOT NULL DEFAULT 0;
"""),
    (9, """
-- ===== 复审（2026-10-01）：raw-per-burst 唯一不变量 =====
-- 并发 Round2 的最后防线（进程锁 + 事务内复查之外的 DB 层不变量）：
-- 每 (session, burst) 至多一条 kind='raw' 轮。若存量数据违反（历史
-- 并发脏数据）建索引失败即迁移失败——fail fast，不静默取舍。
CREATE UNIQUE INDEX idx_recall_rounds_raw_per_burst
  ON recall_rounds(session_id, burst_no) WHERE kind='raw';
"""),
    (10, """
-- ===== CB-011（2026-10-02 审计 P1）：raw 深搜跨进程租约 =====
-- 进程锁只护单进程；跨进程并发 Round2 此前都执行 Raw/Jev 昂贵调用、
-- 输家在最终事务才失败（调用已花两次）。租约在昂贵调用前建立
-- (session, revision, burst) 互斥，TTL 过期可抢占（异常退出的持有者
-- 不永久阻塞）；commit-at-end 与 raw-per-burst 唯一索引保留兜底。
CREATE TABLE recall_raw_leases(
  session_id TEXT NOT NULL,
  revision INTEGER NOT NULL,
  burst_no INTEGER NOT NULL,
  lease_token TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY(session_id, revision, burst_no)
);
"""),
    (11, """

-- 裁定（2026-10-04 宿主用户）：线性接续消费表——continue_request_ref
-- 每 session 只能消费一次；第一次 refine 成功提交后 head 前移，
-- 旧 ref 再发起 refine 判 stale，不得从旧节点重复领 burst
CREATE TABLE recall_continue_refs(
  session_id TEXT NOT NULL,
  continue_request_ref TEXT NOT NULL,
  from_revision INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY(session_id, continue_request_ref)
);
"""),
    (12, """

-- 裁定（2026-10-04 宿主用户）：EXPLICIT_REJECT_AFTER_DELIVERY 的
-- "delivery" = 真实进入过出站交付包。交付回执补记 revision——
-- 拒绝理由必须能证明候选在哪一轮真实出站（内部 seen 不算）
ALTER TABLE recall_receipts ADD COLUMN revision INTEGER;
"""),
    (13, """

-- RECALL-02（2026-10-04 二批）：continue_request_ref 改为服务端签发
-- +绑定交付轮——签发（未消费）与消费态区分
ALTER TABLE recall_continue_refs ADD COLUMN consumed_at TEXT;
"""),
    # 14（MANUAL_HANDOFF_JUDGE_SWITCH_V1，2026-10-08）：关闭判断模式的
    # 冻结结果集快照 + 服务端游标。只存获授权出站投影（不含 _row/私密
    # 内部字段）；随 session 到期由 purge_expired 整链清理（M06）。
    (14, """
CREATE TABLE IF NOT EXISTS recall_page_sets(
  result_set_id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL,
  revision INTEGER NOT NULL,
  principal_id TEXT NOT NULL,
  conversation_scope TEXT NOT NULL DEFAULT '',
  query_fingerprint TEXT NOT NULL,
  policy_revision INTEGER NOT NULL,
  judge_mode TEXT NOT NULL,
  candidate_total INTEGER NOT NULL,
  candidates_json TEXT NOT NULL,
  coverage_json TEXT NOT NULL,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_recall_page_sets_session
  ON recall_page_sets(session_id);
CREATE TABLE IF NOT EXISTS recall_page_cursors(
  token TEXT PRIMARY KEY,
  result_set_id TEXT NOT NULL,
  position INTEGER NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_recall_page_cursors_set
  ON recall_page_cursors(result_set_id);
"""),
    # ===== 2026-10-13 她裁定：死列清理（"DB 死列也删了"）=====
    # memories.pinned / protected / anchor：遗忘机制 v1.7 退役后无消费方
    # 的死开关列；memory_tags 表随 tags.add/by_tag 退役删除（读路径已
    # 全部移除，唯一写方=旧库导入映射同批摘除）。
    # 物理删除走 migrate() 内 _drop_deleted_columns（列存在才删，
    # 新旧库同口径；迁移 1 的历史 DDL 不改写——已应用编号步不可变）。
    (15, """
-- 本步无 DDL：pinned/protected/anchor 三列与 memory_tags 表的
-- 物理清理由 _drop_deleted_columns 幂等执行（同 2026-10-05
-- why_remember 删除先例：裁定入链、删除走 pragma 实测分叉）。
"""),
    # ===== 16（EST_MARIPOSA_AUTO_SURFACING_V1，2026-10-19）：自动浮现运行面 =====
    # 有界运行数据（幂等/快照/回执/详情分页/判断台账），非正式新记忆；
    # 随 TTL 由 surfacing.store.purge_expired 清理，不进正式库。
    # 表含对话/记忆投影——保护级别同 recall 运行库（MARIPOSA_ROOT/runtime
    # 目录，不入 Git/普通日志）。
    (16, """
CREATE TABLE IF NOT EXISTS surface_operations(
  principal_id TEXT NOT NULL,
  operation_key TEXT NOT NULL,
  payload_hash TEXT,
  status TEXT NOT NULL,
  result_json TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY(principal_id, operation_key)
);
CREATE TABLE IF NOT EXISTS surface_runs(
  surface_run_id TEXT PRIMARY KEY,
  operation_key TEXT NOT NULL,
  conversation_scope TEXT NOT NULL,
  status TEXT NOT NULL,
  snapshot_json TEXT NOT NULL,
  coverage_json TEXT NOT NULL,
  policy_revision INTEGER NOT NULL,
  prompt_revision TEXT NOT NULL,
  reason_code TEXT,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_surface_runs_op
  ON surface_runs(operation_key);
CREATE INDEX IF NOT EXISTS idx_surface_runs_expiry
  ON surface_runs(expires_at);
CREATE TABLE IF NOT EXISTS surface_validation_receipts(
  receipt_id TEXT PRIMARY KEY,
  surface_run_id TEXT NOT NULL,
  conversation_scope TEXT NOT NULL,
  target_message_id TEXT NOT NULL,
  target_revision INTEGER NOT NULL,
  window_id TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  items_json TEXT NOT NULL,
  policy_revision INTEGER NOT NULL,
  status TEXT NOT NULL,
  as_of TEXT NOT NULL,
  expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_surface_receipts_run
  ON surface_validation_receipts(surface_run_id);
CREATE TABLE IF NOT EXISTS surface_detail_snapshots(
  snapshot_id TEXT PRIMARY KEY,
  detail_ref TEXT NOT NULL,
  memory_id TEXT NOT NULL,
  memory_version TEXT NOT NULL,
  domain_versions_json TEXT NOT NULL,
  conversation_scope TEXT NOT NULL,
  principal_id TEXT NOT NULL,
  surfaced_version TEXT,
  changed_since_surface INTEGER NOT NULL DEFAULT 0,
  pages_json TEXT NOT NULL,
  section_status_json TEXT NOT NULL,
  complete INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_surface_detail_ref
  ON surface_detail_snapshots(detail_ref);
CREATE TABLE IF NOT EXISTS surface_judge_ledger(
  ledger_id INTEGER PRIMARY KEY AUTOINCREMENT,
  operation_key TEXT NOT NULL,
  phase TEXT NOT NULL,
  provider TEXT NOT NULL,
  request_count INTEGER NOT NULL,
  est_cost_usd REAL,
  status TEXT NOT NULL,
  day TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_surface_ledger_day
  ON surface_judge_ledger(day);
"""),
    (17, """
ALTER TABLE surface_judge_ledger ADD COLUMN requested_model TEXT;
ALTER TABLE surface_judge_ledger ADD COLUMN resolved_model TEXT;
ALTER TABLE surface_judge_ledger ADD COLUMN reserved_cost_usd REAL;
ALTER TABLE surface_judge_ledger ADD COLUMN input_tokens INTEGER;
ALTER TABLE surface_judge_ledger ADD COLUMN cost_basis TEXT;
CREATE INDEX IF NOT EXISTS idx_surface_ledger_created_at
  ON surface_judge_ledger(created_at);
"""),
    (18, """
ALTER TABLE surface_detail_snapshots RENAME TO surface_detail_snapshots_v17;
CREATE TABLE surface_detail_snapshots(
  snapshot_id TEXT PRIMARY KEY,
  detail_ref TEXT NOT NULL,
  memory_id TEXT,
  memory_version TEXT NOT NULL,
  domain_versions_json TEXT NOT NULL,
  conversation_scope TEXT NOT NULL,
  principal_id TEXT NOT NULL,
  surfaced_version TEXT,
  changed_since_surface INTEGER NOT NULL DEFAULT 0,
  pages_json TEXT NOT NULL,
  section_status_json TEXT NOT NULL,
  complete INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL
);
INSERT INTO surface_detail_snapshots SELECT * FROM surface_detail_snapshots_v17;
DROP TABLE surface_detail_snapshots_v17;
CREATE INDEX idx_surface_detail_ref ON surface_detail_snapshots(detail_ref);
"""),
    (19, "ALTER TABLE recall_receipts ADD COLUMN detail_json TEXT;"),
]


def migrate_runtime() -> None:
    """Recall Session 运行库（runtime/recall/recall.sqlite3）。

    与正式库身份校验同一原则：运行库可随隔离根新建（测试根必然新建），
    但生产数据根未显式 ALLOW_CREATE 时不在此处新建文件。
    """
    config.RECALL_DB.parent.mkdir(parents=True, exist_ok=True)
    # CB-024（2026-10-02 审计 P2）：新建许可在连接前检查——此前条件
    # 只拒"已存在但结构不可识别"的库，缺失/空文件仍会在
    # ALLOW_DB_CREATE=false 下静默新建完整运行库（路径误配时
    # session/operation 状态被重置）
    # RA-023（2026-10-02 复审 P2）：身份判定看 recognized runtime
    # schema，不看文件大小——4096 字节合法空 SQLite（VACUUM）不是
    # 既有 Mariposa 运行库；无 recall_sessions 的库统一按"新建"受
    # ALLOW_DB_CREATE 约束
    _recognized = False
    if config.RECALL_DB.exists() and config.RECALL_DB.stat().st_size > 0:
        import sqlite3 as _sq
        try:
            _probe = _sq.connect(str(config.RECALL_DB))
            _recognized = bool(_probe.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND"
                " name='recall_sessions'").fetchone())
            _probe.close()
        except _sq.Error:
            _recognized = False
    _fresh = not _recognized
    if _fresh and not config.ALLOW_DB_CREATE:
        raise RuntimeError(
            "recall 运行库不存在（或非 Mariposa 运行库）且未显式"
            " MARIPOSA_ALLOW_CREATE=1：拒绝静默新建（路径误配时会话/"
            "operation 状态将被重置）。隔离/测试根由 conftest 显式置位。")
    with db.recall_runtime() as conn:
        if not config.ALLOW_DB_CREATE and not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table'"
                " AND name='recall_sessions'").fetchone() and conn.execute(
                "SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
            raise RuntimeError("recall 运行库文件已存在但结构不可识别；拒绝复用。")
        _apply(conn, RUNTIME_MIGRATIONS)


def _apply(conn, migrations: list[tuple[int, str]]) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations("
        "version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    applied = {r["version"] for r in conn.execute("SELECT version FROM schema_migrations")}
    for version, ddl in migrations:
        if version in applied:
            continue
        # executescript 会隐式提交已有事务，因此 BEGIN 必须写进脚本开头
        conn.executescript("BEGIN IMMEDIATE;\n" + ddl)
        try:
            if version == 46 and migrations is FORMAL_MIGRATIONS:
                from .plans import service as _plans_svc
                _plans_svc.normalize_legacy_date_end_in_tx(conn)
            if version == 50 and migrations is FORMAL_MIGRATIONS:
                _normalize_legacy_diary_dates(conn)
            if version == 54 and migrations is FORMAL_MIGRATIONS:
                from .retrieval.eligibility import remove_indexes
                for row in conn.execute("SELECT memory_id FROM memory_categories WHERE category='diary'").fetchall():
                    remove_indexes(conn, row["memory_id"])
            conn.execute(
                "INSERT INTO schema_migrations(version, applied_at) VALUES(?, datetime('now'))",
                (version,),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise


def _normalize_legacy_diary_dates(conn) -> None:
    from .memory.diary import written_date
    rows = conn.execute(
        "SELECT m.memory_id,m.created_at,m.memory_date FROM memories m"
        " JOIN memory_categories c ON c.memory_id=m.memory_id AND c.category='diary'"
    ).fetchall()
    for row in rows:
        try:
            if len(row["created_at"] or "") < 16:
                raise ValueError("creation timestamp missing")
            day = written_date(row["created_at"])
        except ValueError as error:
            raise RuntimeError(
                f"日记创建时间待核实 {row['memory_id']}: created_at={row['created_at']!r},"
                f" memory_date={row['memory_date']!r}"
            ) from error
        conn.execute(
            "UPDATE memories SET memory_date=?,date_confidence='exact',"
            " occurred_start=NULL,occurred_end=NULL WHERE memory_id=?",
            (day, row["memory_id"]),
        )
