"""公开输入校验（V2_INPUT_SCHEMAS 单一运行时正本）。

WP-05（D11）口径更正：V2_INPUT_SCHEMAS 是公开输入校验的唯一运行时
正本（schema_for 单源，2026-10-06 她/林石见批准）。最小校验器：
required / 类型 / additionalProperties:false / enum；tools/list 与
HTTP/MCP invoke 共用。R09（2026-10-24）：历史 v1.1 合同读取器退役——
档案仍在 docs/execution_pack_v1.1/ 供考古，运行时无任何读取路径。
"""
from __future__ import annotations

from ..errors import Forbidden

_TYPES = {"string": str, "integer": int, "number": (int, float),
          "boolean": bool, "object": dict, "array": list, "null": type(None)}

# 心情词表单一事实源（审计 1005B）：schema 枚举运行时从 MOOD_CATEGORIES
# 构建——词表调整一处生效，不再维护第二份硬编码副本（7/8 漂移已实际发生）
from ..memory.service import (MOOD_CATEGORIES as _MOOD_CATEGORIES,
                              MOOD_TAGS_MAX as _MOOD_TAGS_MAX, HOLD_TITLE_MAX, CREATION_MODES, DATE_CONFIDENCES, MOOD_CREATION_MODE, DEFAULT_DATE_CONFIDENCE)
_MOOD_ENUM = list(_MOOD_CATEGORIES)
from ..memory.relations import TRACE_DEFAULT_DEPTH, TRACE_PUBLIC_MAX_DEPTH, RELATION_TYPES
from ..memory.categories import CATEGORIES, DESCRIPTIONS
from ..recall.models import query_plan_schema
from ..recall.round2 import _ROUND2_REASONS


_SPEAKER_NAMES = {
    "type": "object", "additionalProperties": False,
    "required": ["owner", "assistant"],
    "properties": {
        "owner": {"type": "string", "minLength": 1, "maxLength": 80},
        "assistant": {"type": "string", "minLength": 1, "maxLength": 80},
    },
}

_COVERED_RANGES = {
    "type": "array", "maxItems": 256,
    "items": {
        "type": "object", "additionalProperties": False,
        "required": ["resource_ref", "content_version", "start_char", "end_char"],
        "properties": {
            "resource_ref": {"type": "string", "minLength": 1, "maxLength": 256},
            "content_version": {"type": "string", "minLength": 1, "maxLength": 128},
            "start_char": {"type": "integer", "minimum": 0},
            "end_char": {"type": "integer", "minimum": 1},
        },
    },
}


def _resolve(spec: dict, root: dict) -> dict:
    """解 $ref（仅支持本文件 #/$defs/x）。"""
    ref = spec.get("$ref")
    if not ref:
        return spec
    name = ref.split("/")[-1]
    d = root.get("$defs", {}).get(name, {})
    return {**d, **{k: v for k, v in spec.items() if k != "$ref"}}


def _matches(spec: dict, value, root: dict) -> bool:
    """字段值是否满足该（已解析 $ref 的）spec；anyOf 任一即可。

    深度校验（OPS-02）：嵌套对象 required、数组 minItems/maxItems、
    数值 minimum/maximum 与字符串长度同等生效。
    """
    spec = _resolve(spec, root)
    if "anyOf" in spec and not any(_matches(sub, value, root) for sub in spec["anyOf"]):
        return False
    if "allOf" in spec and not all(_matches(sub, value, root) for sub in spec["allOf"]):
        return False
    if "not" in spec and _matches(spec["not"], value, root):
        return False
    if "if" in spec:
        branch = "then" if _matches(spec["if"], value, root) else "else"
        if branch in spec and not _matches(spec[branch], value, root):
            return False
    if "const" in spec and value != spec["const"]:
        return False
    t = spec.get("type")
    if t:
        py = _TYPES.get(t)
        if py is None:
            return True
        if isinstance(value, bool) and t in ("integer", "number"):
            return False  # bool 不是数字
        if not isinstance(value, py):
            return False
    if "enum" in spec and value not in spec["enum"]:
        return False
    if isinstance(value, str):
        if "minLength" in spec and len(value) < spec["minLength"]:
            return False
        if "maxLength" in spec and len(value) > spec["maxLength"]:
            return False
        if "pattern" in spec:
            import re
            if not re.match(spec["pattern"], value):
                return False
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in spec and value < spec["minimum"]:
            return False
        if "maximum" in spec and value > spec["maximum"]:
            return False
    if isinstance(value, list):
        if "minItems" in spec and len(value) < spec["minItems"]:
            return False
        if "maxItems" in spec and len(value) > spec["maxItems"]:
            return False
        if "items" in spec and not all(
                _matches(spec["items"], item, root) for item in value):
            return False
    if isinstance(value, dict):
        sub_props = spec.get("properties", {})
        if "minProperties" in spec and len(value) < spec["minProperties"]:
            return False
        if spec.get("additionalProperties") is False:
            for k in value:
                if k not in sub_props:
                    return False
        for req in spec.get("required", []):
            if req not in value:
                return False
            # 归档死信根因（2026-11-17 生产 bb273899）：required 字段空串默认视为缺失；
            # 显式声明 minLength:0 的字段（如 source.ingest text——E 对无转写的空正文
            # 消息按 B03 如实发空串）放行——缺席/null 仍拒。
            empty_ok = _resolve(sub_props.get(req, {}), root).get("minLength") == 0
            if value[req] in (None, "") and not empty_ok:
                return False
        for k, sub in sub_props.items():
            if k in value and not _matches(sub, value[k], root):
                return False
    return True


#: v2 能力输入 schema（spec_v2 §12；与包内 v1.1 契约分层，schema_for 优先取此层）
V2_INPUT_SCHEMAS: dict[str, dict] = {
    # —— episode（她批 2026-10-07"做吧"）：蓝图 §6 三个能力 ——
    "episode.apply": {
        "type": "object",
        "required": ["action", "scope_id", "reason_code"],
        "additionalProperties": False,
        "properties": {
            "action": {"type": "string",
                        "enum": ["start", "continue", "pause", "close",
                                  "correct"]},
            "scope_id": {"type": "string", "minLength": 1, "maxLength": 256},
            "episode_id": {"type": "string", "minLength": 1, "maxLength": 256},
            "expected_revision": {"type": "integer", "minimum": 1},
            "label": {"type": "string", "minLength": 1, "maxLength": 80},
            "source_selections": {"type": "array", "minItems": 1,
                                   "maxItems": 16},
            "terminal_source_ref": {"type": "object"},
            "decision_source_refs": {"type": "array", "minItems": 1,
                                      "maxItems": 16},
            "reason_code": {"type": "string",
                             "enum": ["tracking_requested", "same_episode",
                                       "waiting", "explicit_completion",
                                       "goal_resolved", "episode_concluded",
                                       "boundary_error"]},
            "note": {"type": "string", "maxLength": 500},
            "corrected_state": {"type": "string",
                                 "enum": ["OPEN", "QUIESCENT", "CLOSED"]},
            "operation_id": {"type": "string", "minLength": 1,
                             "maxLength": 256}},
    },
    "episode.get": {
        "type": "object", "required": ["episode_id"],
        "additionalProperties": False,
        "properties": {"episode_id": {"type": "string", "minLength": 1,
                                       "maxLength": 256}},
    },
    "episode.list": {
        "type": "object", "required": ["scope_id"],
        "additionalProperties": False,
        "properties": {"scope_id": {"type": "string", "minLength": 1,
                                     "maxLength": 256},
                        "states": {"type": "array",
                                    "items": {"type": "string",
                                               "enum": ["OPEN", "QUIESCENT",
                                                         "CLOSED"]}},
                        "limit": {},
                        "cursor": {"type": "object"}},
    },

    # —— 裁定（她 2026-10-06"删门不删档案"终版）：以下注册能力此前无
    #    schema（走零校验），按现行 handler 合同补齐——注册即可调用 ⇒
    #    必须有现行 schema，测试锁死（test_schema_single_source 无 backlog）
        # —— R13（复审 2026-10-07）：真实可见入口补齐（测试改按真实 registry
    #    断言，不再靠源码正则漏数）。activity.list 与 maintenance.activity.list
    #    同一形状（alias 复用现行 canonical 合同）
    "activity.list": {"type": "object", "additionalProperties": False,
                      "properties": {"event_type": {"type": "string"},
                                     "limit": {}}},
    "capabilities.list": {"type": "object",
                          "additionalProperties": False, "properties": {}},
    "capabilities.status": {"type": "object",
                            "additionalProperties": False, "properties": {}},
    "jobs.status": {"type": "object", "additionalProperties": False,
                    "properties": {}},
    "settings.get": {"type": "object", "additionalProperties": False,
                     "properties": {}},
    # R13 占位：blocked/reserved 能力——参数被忽略、能力被拒，占位显式
    # 合同（不恢复历史 fallback；handler 的 blocked 响应仍权威）
"emotion.context.get": {"type": "object", "additionalProperties": False,
                             "properties": {}},
    "maintenance.activity.list": {
        "type": "object", "additionalProperties": False,
        "properties": {"event_type": {"type": "string"},
                       "limit": {}}},
    "maintenance.jobs.status": {"type": "object",
                                 "additionalProperties": False,
                                 "properties": {}},
    "maintenance.outbox.status": {"type": "object",
                                   "additionalProperties": False,
                                   "properties": {}},
    "maintenance.settings.get": {"type": "object",
                                  "additionalProperties": False,
                                  "properties": {}},
    "media.get": {"type": "object", "required": ["content_hash"],
                   "additionalProperties": False,
                   "properties": {"content_hash": {"type": "string",
                                                    "minLength": 64,
                                                    "maxLength": 64}}},
    "media.list": {"type": "object", "additionalProperties": False,
                    "properties": {"limit": {}}},
    "memory.keeps.list": {"type": "object", "additionalProperties": False,
                           "properties": {"memory_id": {"type": "string",
                                                         "minLength": 1}}},
    "memory.list": {"type": "object", "additionalProperties": False,
                     "properties": {"limit": {},
                                    "cursor": {"type": "object"},
                                    "cursor_date": {"anyOf": [
                                        {"type": "string"},
                                        {"type": "null"}]},
                                    "state": {"type": "string"}}},
    "memory.relations.list": {"type": "object",
                               "required": ["memory_id"],
                               "additionalProperties": False,
                               "properties": {"memory_id": {"type": "string",
                                                             "minLength": 1},
                                               "direction": {"type": "string",
                                                              "enum": ["out",
                                                                        "in",
                                                                        "both"]}}},
    "memory.relations.trace": {"type": "object",
                                "required": ["memory_id"],
                                "additionalProperties": False,
                                "properties": {"memory_id": {"type": "string",
                                                              "minLength": 1},
                                                "max_depth": {"type": "integer", "minimum": 1, "maximum": TRACE_PUBLIC_MAX_DEPTH, "default": TRACE_DEFAULT_DEPTH,
                                                              "description": f"continuation_of 延续链深度，默认 {TRACE_DEFAULT_DEPTH}，整数 1–{TRACE_PUBLIC_MAX_DEPTH}"}}},
    "plan.list": {"type": "object", "additionalProperties": False,
                   "properties": {"states": {"type": "array",
                                              "items": {"type": "string"}},
                                  "missing_due_only": {"type": "boolean"}}},
    # C 档选 2（她 2026-10-10）：三动作从 v1 薄实现转正——schema 与
    # E 客户端现行调用形状一致（plan_id / plan_id+expected_version）
    "plan.get": {
        "type": "object", "required": ["plan_id"],
        "additionalProperties": False,
        "properties": {"plan_id": {"type": "string", "minLength": 1},
                       "include_links": {"type": "boolean"}},
    },
    "presence.status": {"type": "object", "additionalProperties": False,
                         "properties": {}},
    "source.bindings.of_conversation": {
        "type": "object", "required": ["conversation_id"],
        "additionalProperties": False,
        "properties": {"conversation_id": {"type": "string",
                                            "minLength": 1}}},
    "source.conversation.get": {"type": "object",
                                 "required": ["conversation_id"],
                                 "additionalProperties": False,
                                 "properties": {"conversation_id": {"type": "string",
                                                                     "minLength": 1},
                                                 "limit": {},
                                                 "after_seq": {"type": "integer"},
                                                 "before_seq": {"type": "integer"},
                                                 "around_seq": {"type": "integer"},
                                                 "around_message_id": {"type": "string", "minLength": 1},
                                                 "page": {"type": "integer", "minimum": 1},
                                                 "after_cursor": {"anyOf": [
                                                     {"type": "string"},
                                                     {"$ref": "#/$defs/cursor"}]},
                                                 "before_cursor": {"anyOf": [
                                                     {"type": "string"},
                                                     {"$ref": "#/$defs/cursor"}]}},
                                 "$defs": {"cursor": {
                                     "type": "object", "required": ["seq", "id"],
                                     "additionalProperties": False,
                                     "properties": {"seq": {"type": "integer"},
                                                    "id": {"type": "string", "minLength": 1}}}}},
    "source.conversations.list": {"type": "object",
                                   "additionalProperties": False,
                                   "properties": {"limit": {},
                                                    "offset": {},
                                                    "provider": {"type": "string"},
                                                    "titled": {"type": "boolean"},
                                                    "order": {"type": "string",
                                                              "enum": [
        "updated_desc", "first_asc", "first_desc"]}}},
    "source.archives.list": {"type": "object",
                             "additionalProperties": False,
                             "properties": {"limit": {}}},
    "source.memory.open": {"type": "object", "required": ["memory_id"],
                            "additionalProperties": False,
                            "properties": {"memory_id": {"type": "string",
                                                          "minLength": 1},
                                            "include_content": {"type": "boolean"}}},
    "source.message.get": {"type": "object",
                            "additionalProperties": False,
                            "properties": {"message_id": {"type": "string",
                                                           "minLength": 1},
                                            "provider": {"type": "string"},
                                            "provider_message_id": {"type": "string"},
                                            "context": {},
                                            "include_content": {"type": "boolean"}}},
    "source.range.open": {"type": "object",
                           "required": ["conversation_id",
                                         "start_message_id",
                                         "end_message_id"],
                           "additionalProperties": False,
                           "properties": {"conversation_id": {"type": "string",
                                                               "minLength": 1},
                                           "start_message_id": {"type": "string",
                                                                 "minLength": 1},
                                           "end_message_id": {"type": "string",
                                                               "minLength": 1},
                                           "start_char_offset": {"type": "integer",
                                                                   "minimum": 0},
                                           "end_char_offset": {"type": "integer",
                                                                "minimum": 0},
                                           "include_content": {"type": "boolean"}}},
    "source.search": {"type": "object",
                       "additionalProperties": False,
                       "properties": {"query": {"type": "string",
                                                 "minLength": 1,
                                                 "maxLength": 2000},
                                       "limit": {},
                                       "offset": {},
                                       "provider": {"type": "string"},
                                       "conversation_id": {"type": "string"},
                                       "senders": {"type": "array",
                                                     "items": {"type": "string"}},
                                       "date_from": {"type": "string"},
                                       "date_to": {"type": "string"},
                                       "include_ids": {"type": "array",
                                                        "items": {"type": "string"},
                                                        "maxItems": 500,
                                                        "description": "候选限定在给定 source_messages.id 集内（对话存档检索限定存档钉住的修订集；集合内的已发布历史修订同样可见）；空数组=无候选"}}},
    "time.context": {"type": "object", "additionalProperties": False,
                      "properties": {}},
    "time.now": {"type": "object", "additionalProperties": False,
                  "properties": {}},
    "time.since": {"type": "object", "additionalProperties": False,
                    "properties": {}},
    "memory.deletion.request": {
        "type": "object",
        "required": ["memory_id", "reason", "operation_id"],
        "additionalProperties": False,
        "properties": {
            "memory_id": {"type": "string", "minLength": 1},
            "reason": {"type": "string", "minLength": 1},
            "operation_id": {"type": "string", "minLength": 1}},
    },
    "memory.deletion.withdraw": {
        "type": "object", "required": ["request_id"],
        "additionalProperties": False,
        "properties": {"request_id": {"type": "string", "minLength": 1}},
    },
    "memory.deletion.decide": {
        "type": "object", "required": ["request_id", "decision"],
        "additionalProperties": False,
        "properties": {
            "request_id": {"type": "string", "minLength": 1},
            "decision": {"type": "string", "enum": ["approve", "reject"]},
            "rejection_reason": {"type": "string"},
            "operation_id": {"type": "string", "minLength": 1}},
    },
    "memory.deletion.get": {
        "type": "object", "required": ["request_id"],
        "additionalProperties": False,
        "properties": {"request_id": {"type": "string", "minLength": 1}},
    },
    "memory.deletion.direct": {
        "type": "object", "required": ["memory_id"],
        "additionalProperties": False,
        "properties": {"memory_id": {"type": "string", "minLength": 1},
                       "operation_id": {"type": "string", "minLength": 1}},
    },
    "memory.cards.batch": {
        "type": "object", "required": ["memory_ids"],
        "additionalProperties": False,
        "properties": {
            "include_memory": {"type": "boolean"},
            "memory_ids": {"type": "array", "minItems": 1, "maxItems": 100,
                           "items": {"type": "string", "minLength": 1}},
        },
    },
    "memory.deletion.list": {
        "type": "object", "additionalProperties": False,
        "properties": {"status": {"type": "string"},
                       "memory_id": {"type": "string"}},
    },
    "memory.relations.correct": {
        "type": "object",
        "required": ["relation_id", "correction_action", "operation_id"],
        "additionalProperties": False,
        "properties": {
            "relation_id": {"type": "string", "minLength": 1},
            "correction_action": {"type": "string",
                "enum": ["remove_wrong_binding",
                         "replace_wrong_binding"]},
            "replacement": {"type": "object"},
            "note": {"type": "string"},
            "operation_id": {"type": "string", "minLength": 1}},
    },
    "i.item.relations.correct": {
        "type": "object",
        "required": ["relation_id", "correction_action", "operation_id"],
        "additionalProperties": False,
        "properties": {
            "relation_id": {"type": "string", "minLength": 1},
            "correction_action": {"type": "string",
                "enum": ["remove_wrong_binding",
                         "replace_wrong_binding"]},
            "replacement": {"type": "object"},
            "note": {"type": "string"},
            "operation_id": {"type": "string", "minLength": 1}},
    },
    "source.binding.correct": {
        "type": "object",
        "required": ["binding_id", "correction_action", "operation_id"],
        "additionalProperties": False,
        "properties": {
            "binding_id": {"type": "string", "minLength": 1},
            "correction_action": {"type": "string",
                "enum": ["remove_wrong_binding",
                         "replace_wrong_binding"]},
            "replacement": {"type": "object"},
            "note": {"type": "string"},
            "operation_id": {"type": "string", "minLength": 1}},
    },
    "plan.memory.correct": {
        "type": "object",
        "required": ["link_id", "correction_action", "operation_id"],
        "additionalProperties": False,
        "properties": {
            "link_id": {"type": "string", "minLength": 1},
            "correction_action": {"type": "string",
                "enum": ["remove_wrong_binding",
                         "replace_wrong_binding"]},
            "replacement": {"type": "object"},
            "note": {"type": "string"},
            "operation_id": {"type": "string", "minLength": 1}},
    },
    # ===== CB-050（2026-10-02 审计 P2）：全部无 schema 的 write 能力
    # 补齐严格入参合同——错误布尔/类型形状在公开边界拒绝，不再被
    # handler 的 bool()/int() 强转静默改写正式标记 =====
    "memory.update": {
        "type": "object",
        "required": ["memory_id", "expected_version"],
        "additionalProperties": False,
        "properties": {
            "memory_id": {"type": "string", "minLength": 1},
            "expected_version": {"type": "integer", "minimum": 1},
            "text": {"type": "string", "minLength": 1},
            "original_title": {"type": "string", "minLength": 1,
                               "maxLength": HOLD_TITLE_MAX},
            "categories": {"type": "array", "minItems": 1,
                           "items": {"type": "string"}},
            "operation_id": {"type": "string"},
            "memory_date": {"anyOf": [{"type": "string"},
                                     {"type": "null"}]},
            "date_confidence": {"type": "string",
                                "enum": ["exact", "inferred",
                                         "unknown"]},
            # 2026-10-18 她裁定：话语新增/修改并入修改入口——只存原文，
            # speaker 不收（服务端由出处推导），text 须为出处消息的
            # 连续片段（逐字核验见 extras._derive_word）
            "our_words_add": {"type": "array", "items": {
                "type": "object", "additionalProperties": False,
                "required": ["text", "source_ref"],
                "properties": {
                    "text": {"type": "string", "minLength": 1},
                    "source_ref": {"type": "string", "minLength": 1}}}},
            "our_words_revise": {"type": "array", "items": {
                "type": "object", "additionalProperties": False,
                "required": ["word_id", "text", "source_ref"],
                "properties": {
                    "word_id": {"type": "string", "minLength": 1},
                    "text": {"type": "string", "minLength": 1},
                    "source_ref": {"type": "string", "minLength": 1}}}}},
    },
    "memory.mood.vocab": {
        "type": "object", "additionalProperties": False, "properties": {},
    },
    "memory.mood.update": {
        "type": "object", "required": ["memory_id", "mood"],
        "additionalProperties": False,
        "properties": {
            "memory_id": {"type": "string", "minLength": 1},
            "mood": {"type": "object",
                     "additionalProperties": False,
                     "properties": {
                         "text": {"anyOf": [{"type": "string"},
                                            {"type": "null"}]},
                         "tags": {"type": "array", "maxItems": 3,
                                  "items": {"type": "string"}}}}},
    },
    "memory.keep.revoke": {
        "type": "object", "required": ["mark_id"],
        "additionalProperties": False,
        "properties": {"mark_id": {"type": "string", "minLength": 1}},
    },
    "memory.relations.link": {
        "type": "object",
        "required": ["from_memory", "to_memory", "relation_type"],
        "additionalProperties": False,
        "properties": {
            "from_memory": {"type": "string", "minLength": 1},
            "to_memory": {"type": "string", "minLength": 1},
            "relation_type": {"type": "string",
                              "enum": list(RELATION_TYPES)},
            "custom_label": {"type": "string"},
            "reverse_label": {"type": "string"}},
    },
    "plan.create": {
        "type": "object", "required": ["title"],
        "additionalProperties": False,
        "properties": {
            # G2-F06（裁定 2026-11-03）：宿主 create 必发操作身份（既非
            # 可选装饰）——schema 接受；幂等执行由信封 idempotency_key/
            # Idempotency-Key 走通用传输幂等层，不在此收窄
            "operation_id": {"type": "string", "minLength": 1},
            "title": {"type": "string", "minLength": 1},
            "content": {"anyOf": [{"type": "string"}, {"type": "null"}]},
            "state": {"type": "string",
                      "enum": ["planned", "active", "waiting", "blocked",
                               "done", "cancelled"]},
            "starts_at": {"anyOf": [{"type": "string"}, {"type": "null"}]},
            "due_at": {"anyOf": [{"type": "string"}, {"type": "null"}]},
            "date_start": {"anyOf": [{"type": "string"}, {"type": "null"}]},
            "date_end": {"anyOf": [{"type": "string"}, {"type": "null"}]},
            "timezone": {"anyOf": [{"type": "string"}, {"type": "null"}]},
            "all_day": {"type": "boolean"},
            "weight": {"type": "integer"},
            "link_memory_ids": {"type": "array",
                                "items": {"type": "string",
                                          "minLength": 1}}},
    },
    "plan.update": {
        # RA-001（2026-10-02 复审 P1）：与 handler 真实合同对齐——
        # 受支持变更字段是顶层平铺（handler/UI 均发顶层），不是嵌套
        # changes；state 枚举与 plans.STATES 一致
        "type": "object",
        "required": ["plan_id", "expected_version"],
        "additionalProperties": False,
        "properties": {
            "plan_id": {"type": "string", "minLength": 1},
            "expected_version": {"type": "integer", "minimum": 1},
            "title": {"type": "string", "minLength": 1},
            "content": {"anyOf": [{"type": "string"},
                                  {"type": "null"}]},
            "state": {"type": "string",
                      "enum": ["planned", "active", "waiting", "blocked",
                               "done", "cancelled"]},
            "starts_at": {"anyOf": [{"type": "string"},
                                    {"type": "null"}]},
            "due_at": {"anyOf": [{"type": "string"},
                                 {"type": "null"}]},
            "date_start": {"anyOf": [{"type": "string"},
                                     {"type": "null"}]},
            "date_end": {"anyOf": [{"type": "string"},
                                   {"type": "null"}]},
            "all_day": {"type": "boolean"},
            "weight": {"type": "integer"},
            "operation_id": {"type": "string"}},
    },
    "plan.complete": {
        "type": "object", "required": ["plan_id", "expected_version"],
        "additionalProperties": False,
        "properties": {
            "plan_id": {"type": "string", "minLength": 1},
            "expected_version": {"type": "integer", "minimum": 1}},
    },
    "plan.cancel": {
        "type": "object", "required": ["plan_id", "expected_version"],
        "additionalProperties": False,
        "properties": {
            "plan_id": {"type": "string", "minLength": 1},
            "expected_version": {"type": "integer", "minimum": 1}},
    },
    "presence.touch": {
        "type": "object", "additionalProperties": False,
        "properties": {},
    },
    "identity.bindings.revoke": {
        "type": "object", "required": ["binding_id"],
        "additionalProperties": False,
        "properties": {"binding_id": {"type": "string", "minLength": 1}},
    },
    "maintenance.rebuild_index": {
        "type": "object", "additionalProperties": False,
        "properties": {"memory_id": {"type": "string"}},
    },
    "maintenance.semantic.warmup": {
        "type": "object", "additionalProperties": False,
        "properties": {},
    },
    "maintenance.outbox.drain": {
        "type": "object", "additionalProperties": False,
        "properties": {"limit": {}},
    },
    "maintenance.source.cleanup": {
        "type": "object", "additionalProperties": False,
        "properties": {"max_age_hours": {"type": "integer", "minimum": 1,
                                         "maximum": 24 * 30}},
    },
    "maintenance.idempotency.reconcile": {
        "type": "object",
        "required": ["capability", "idempotency_key"],
        "additionalProperties": False,
        "properties": {
            "capability": {"type": "string", "minLength": 1},
            "idempotency_key": {"type": "string", "minLength": 1},
            "record_principal": {"type": "string"},
            "stale_seconds": {"type": "integer", "minimum": 1}},
    },
    "source.import": {
        "type": "object", "required": ["path"],
        "additionalProperties": False,
        "properties": {
            "path": {"type": "string", "minLength": 1},
            # SRC-04：未显式给 filename 时调用方传 null——importer
            # 回退 src.name，schema 必须接受
            "filename": {"anyOf": [{"type": "string"},
                                   {"type": "null"}]}},
    },
    "source.ingest": {
        # estómago 生命周期 WP1（迁移 30）：在线 live_delta。50 条/1MiB
        # 工程初值在 config（SOURCE_LIVE_*）；schema 限形状，服务端再
        # 校验 hash/链/授权
        "type": "object",
        "required": ["operation_id", "stream_id", "origin_instance",
                     "origin_conversation_id", "messages"],
        "additionalProperties": False,
        "properties": {
            "operation_id": {"type": "string", "minLength": 1,
                             "maxLength": 200},
            "stream_id": {"type": "string", "minLength": 1,
                          "maxLength": 200},
            "origin_instance": {"type": "string", "minLength": 1,
                                "maxLength": 100},
            "origin_conversation_id": {"type": "string", "minLength": 1,
                                       "maxLength": 200},
            "messages": {"type": "array", "minItems": 1, "maxItems": 50,
                         "items": {
                "type": "object",
                "required": ["origin_message_id", "revision",
                             "conversation_sequence", "sender",
                             "published_kind", "text", "content_hash"],
                "additionalProperties": False,
                "properties": {
                    "origin_message_id": {"type": "string",
                                          "minLength": 1, "maxLength": 200},
                    "revision": {"type": "integer", "minimum": 1},
                    "previous_revision": {"anyOf": [
                        {"type": "integer", "minimum": 1},
                        {"type": "null"}]},
                    "conversation_sequence": {"type": "integer",
                                              "minimum": 0},
                    "predecessor": {"anyOf": [{
                        "type": "object",
                        "required": ["origin_message_id", "revision"],
                        "additionalProperties": False,
                        "properties": {
                            "origin_message_id": {"type": "string",
                                                  "minLength": 1,
                                                  "maxLength": 200},
                            "revision": {"type": "integer",
                                         "minimum": 1}}}, {"type": "null"}]},
                    "sender": {"type": "string",
                               "enum": ["user", "assistant"]},
                    "published_kind": {"type": "string",
                                       "enum": ["chat_message",
                                                 "sticker_message",
                                                 "voice_message"]},
                    "occurred_at": {"anyOf": [{"type": "string"},
                                              {"type": "null"}]},
                    "received_at": {"anyOf": [{"type": "string"},
                                              {"type": "null"}]},
                    "published_at": {"anyOf": [{"type": "string"},
                                               {"type": "null"}]},
                    "text": {"type": "string", "minLength": 0},
                    "assets": {"type": "array",
                               "items": {"type": "string"}},
                    "content_hash": {"type": "string", "minLength": 64,
                                     "maxLength": 64}}}}},
    },
    "source.ingest.status": {
        "type": "object", "required": ["operation_id"],
        "additionalProperties": False,
        "properties": {"operation_id": {"type": "string", "minLength": 1,
                                        "maxLength": 200}},
    },
    "source.binding.bind": {
        "type": "object",
        "required": ["memory_id", "conversation_id", "start_message_id",
                     "end_message_id"],
        "additionalProperties": False,
        "properties": {
            "memory_id": {"type": "string", "minLength": 1},
            "conversation_id": {"type": "string", "minLength": 1},
            "start_message_id": {"type": "string", "minLength": 1},
            "end_message_id": {"type": "string", "minLength": 1},
            "start_char_offset": {"type": "integer", "minimum": 0},
            "end_char_offset": {"type": "integer", "minimum": 0},
            # RA-026（2026-10-02 复审 P2）：与 service/DB CHECK 统一
            # ——现行置信度为 exact/high/low（inferred 非现行值）
            "confidence": {"type": "string",
                           "enum": ["exact", "high", "low"]},
            # 三轮复审②/生命周期③（2026-11-17）：提交时原子核对判断快照——
            # 旧版漏登记导致 E 携带即 SCHEMA_VIOLATION。均可选，手工入口不受影响。
            "expected_memory_version": {"type": "integer"},
            "expected_binding_ids": {"type": "array", "items": {"type": "string"}}},
    },
    "bootstrap.get": {
        # CB-045：与现行 handler/service 对齐——loaded_snapshot_id 是
        # 去重快照参数（v1 pack schema 缺此字段致公开路径被拒）
        "type": "object", "required": ["profile"],
        "additionalProperties": False,
        "properties": {"profile": {"type": "string",
                                   "enum": ["claude_chat", "cc", "estomago"]},
                       "known_snapshot_id": {"type": "string"},
                       "loaded_snapshot_id": {"type": "string"},
                       "cursor": {"type": "object"}},
    },
    "bootstrap.next": {
        # CB-045：cursor 是服务端返回的 object 复合游标（v1 pack 要
        # 求 string 致续页 SCHEMA_VIOLATION）；section 枚举为现行
        # v2 开窗段（raw 已退役，不再作为默认值）
        "type": "object", "required": ["snapshot_id", "cursor", "section"],
        "additionalProperties": False,
        "properties": {"snapshot_id": {"type": "string", "minLength": 1},
                       "cursor": {"type": "object"},
                       # MEM-02（2026-10-04 二批）：枚举必须包含服务端
                       # 实际签发的续取段——i / plan_content 游标否则
                       # 被 schema 拒绝，续取承诺不可消费。
                       # RRA-006（回访 2026-10-09）：memory_item（estomago
                       # 桶正文/话语分节续取）服务层已有但被公开 schema
                       # 拒绝（SCHEMA_VIOLATION），分节承诺在 registry
                       # 面不可消费
                       "section": {"type": "string",
                                   "enum": ["memory_days", "plans", "i",
                                            "plan_content",
                                            "memory_item", "diaries"]}},
    },
    "memory.our_words.source.correct": {
        "type": "object",
        "required": ["word_id", "correction_action", "operation_id",
                     "expected_source_version"],
        "additionalProperties": False,
        "properties": {
            "word_id": {"type": "string", "minLength": 1},
            "expected_source_ref": {"anyOf": [{"type": "string"},
                                              {"type": "null"}]},
            # CB-007：word 来源换代计数进入 CAS——仅比 source_ref 无法
            # 识别 A→(撤销)→A 的实例换代，旧请求会删掉新绑定
            "expected_source_version": {"type": "integer",
                                        "minimum": 0},
            "correction_action": {"type": "string",
                "enum": ["remove_wrong_binding",
                         "replace_wrong_binding"]},
            "replacement": {"type": "object"},
            "note": {"type": "string"},
            "operation_id": {"type": "string", "minLength": 1}},
    },
    "relations.list": {
        "type": "object", "additionalProperties": False,
        "properties": {
            # F21（2026-10-03 审计 P2）：resource 嵌套字段定型——id 为
            # 数组/未知字段此前越过 schema 在路由层变 500；未知 type
            # 由路由层结构化 4xx 拒绝
            "resource": {"type": "object", "additionalProperties": False,
                         "properties": {
                             "type": {"type": "string"},
                             "memory_id": {"type": "string"},
                             "item_id": {"type": "string"},
                             "revision": {"type": "integer"},
                             "plan_id": {"type": "string"},
                             "word_id": {"type": "string"},
                             "conversation_id": {"type": "string"},
                             "start_message_id": {"type": "string"},
                             "end_message_id": {"type": "string"},
                             "start_char_offset": {"type": "integer"},
                             "end_char_offset": {"type": "integer"},
                             "ref": {"type": "string"}}},
            "memory_id": {"type": "string"},
            "plan_id": {"type": "string"},
            "word_id": {"type": "string"},
            "item_id": {"type": "string"},
            "revision": {"type": "integer"},
            "direction": {"type": "string",
                          "enum": ["in", "out", "both"]},
            "domains": {"type": "array",
                        "items": {"type": "string"}},
            "limit": {"type": "integer"},
            "offset": {"type": "integer"}},
    },
    "relations.corrections.list": {
        "type": "object", "additionalProperties": False,
        "properties": {
            "endpoint": {"type": "string"},
            "instance_id": {"type": "string"},
            "domain": {"type": "string"},
            "limit": {"type": "integer"},
            "offset": {"type": "integer"}},
    },
    "media.upload.prepare": {
        "type": "object", "required": ["mime", "size"],
        "additionalProperties": False,
        "properties": {"mime": {"type": "string", "minLength": 1},
                       "size": {"type": "integer"}},
    },
    "media.upload.finalize": {
        "type": "object", "required": ["upload_token"],
        "additionalProperties": False,
        "properties": {"upload_token": {"type": "string",
                                        "minLength": 1,
                                        # CB-001：token 只允许服务端
                                        # 签发字符集，路径元字符在公开
                                        # 边界即拒绝（服务层另有同款
                                        # 校验兜底）
                                        "pattern": "^[A-Za-z0-9_-]{8,128}$"}},
    },
    "memory.get": {
        # 按现行 handler 合同（registry._get：仅 memory_id——version 不是
        # 公开参数；旧 execution_pack schema 的 filters/mode 形状是 9 月口径）
        "type": "object", "required": ["memory_id"],
        "additionalProperties": False,
        "properties": {"memory_id": {"type": "string", "minLength": 1}},
    },
    "memory.hold": {
        # F-J-22（她批准 2026-10-06）：creation_mode 公开面显式必填——
        # 当下/补记由调用方声明，服务端不猜；D1 当天自动日期保留
        # （显式 contemporaneous 且未给日期时同事务补 held_at 上海日）
        "type": "object",
        "required": ["text", "original_title",
                     "categories", "creation_mode"],
        "additionalProperties": False,
        "properties": {
            "view": {"enum": ["full", "model"]},
            "text": {"type": "string", "minLength": 1},
            "memory_date": {"anyOf": [{"type": "string"}, {"type": "null"}]},
            "date_confidence": {"type": "string",
                                 "enum": list(DATE_CONFIDENCES)},
            "occurred_start": {"anyOf": [{"type": "string"}, {"type": "null"}]},
            "occurred_end": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                        "raw_pending": {"type": "boolean"},
            "original_title": {"type": "string", "minLength": 1,
                               "maxLength": HOLD_TITLE_MAX},
            "categories": {"type": "array", "items": {"type": "string", "enum": list(CATEGORIES)}},
            "plan_ids": {"type": "array",
                         "items": {"type": "string", "minLength": 1}},
            "plan_due_at": {"type": "string", "minLength": 1,
                            "description": "自动新建计划的明确 DDL（YYYY-MM-DD 或带时区 ISO 日期时间）；仅当 categories 含 plan 且未绑定已有 plan_ids 时必填"},
            "mood": {"type": "object", "additionalProperties": False,
                      "properties": {"text": {"type": "string"},
                                     "tags": {"type": "array",
                                              "maxItems": _MOOD_TAGS_MAX,
                                              "items": {"type": "string",
                                              "enum": _MOOD_ENUM}}}},
            "our_words": {"type": "array", "items": {
                "type": "object", "additionalProperties": False,
                "required": ["speaker", "text"],
                "properties": {
                    "speaker": {"type": "string", "enum": ["jiaming", "qiaosheng"]},
                    "text": {"type": "string", "minLength": 1},
                    "source_ref": {"anyOf": [{"type": "string"}, {"type": "null"}]}}}},
            "creation_mode": {"type": "string",
                               "enum": list(CREATION_MODES)},
            # WP2（迁移 31）：宿主自动化路径——operation_id+可选钉住成员
            # 的来源片段（带 selections 必带 op；旧调用不带两字段不变）
            "operation_id": {"type": "string", "minLength": 1,
                             "maxLength": 200},
            "source_selections": {"type": "array", "maxItems": 20, "items": {
                "type": "object",
                "required": ["conversation_id", "members"],
                "additionalProperties": False,
                "properties": {
                    "conversation_id": {"type": "string", "minLength": 1},
                    "members": {"type": "array", "minItems": 1,
                                "maxItems": 500, "items": {
                        "type": "object",
                        "required": ["source_message_id", "content_hash"],
                        "additionalProperties": False,
                        "properties": {
                            "source_message_id": {"type": "string",
                                                  "minLength": 1},
                            "content_hash": {"type": "string",
                                             "minLength": 64,
                                             "maxLength": 64}}}},
                    "start_char_offset": {"type": "integer", "minimum": 0},
                    "end_char_offset": {"type": "integer", "minimum": 0}}}},
        },
    },
    "memory.hold.status": {
        "type": "object", "required": ["operation_id"],
        "additionalProperties": False,
        "properties": {"operation_id": {"type": "string", "minLength": 1,
                                        "maxLength": 200}},
    },
    "source.selection.open": {
        "type": "object", "required": ["selection"],
        "additionalProperties": False,
        "properties": {
            "include_content": {"type": "boolean"},
            "selection": {
                "type": "object",
                "required": ["conversation_id", "members"],
                "additionalProperties": False,
                "properties": {
                    "conversation_id": {"type": "string", "minLength": 1},
                    "members": {"type": "array", "minItems": 1,
                                "maxItems": 500, "items": {
                        "type": "object",
                        "required": ["source_message_id"],
                        "additionalProperties": False,
                        "properties": {
                            "source_message_id": {"type": "string",
                                                  "minLength": 1},
                            "content_hash": {"type": "string",
                                             "maxLength": 64}}}},
                    "start_char_offset": {"type": "integer", "minimum": 0},
                    "end_char_offset": {"type": "integer", "minimum": 0}}}},
    },
    "memory.open": {
        "type": "object", "required": ["memory_id"], "additionalProperties": False,
        "properties": {
            "view": {"enum": ["full", "model"]},"memory_id": {"type": "string", "minLength": 1}},
    },
    "memory.view.confirm": {
        "type": "object", "required": ["memory_id", "receipt_id"],
        "additionalProperties": False,
        "properties": {"memory_id": {"type": "string", "minLength": 1},
                        "receipt_id": {"type": "string", "minLength": 1},
                        "confirm_key": {"type": "string"}},
    },
    "memory.recollections.append": {
        "type": "object", "required": ["memory_id", "receipt_id", "text"],
        "additionalProperties": False,
        "properties": {"memory_id": {"type": "string", "minLength": 1},
                        "receipt_id": {"type": "string", "minLength": 1},
                        "text": {"type": "string", "minLength": 1},
                        "keep_wide": {"type": "boolean"}},
    },
    "memory.recollections.revise": {
        "type": "object", "required": ["recollection_id", "text"],
        "additionalProperties": False,
        "properties": {"recollection_id": {"type": "string", "minLength": 1},
                        "text": {"type": "string", "minLength": 1}},
    },
    "memory.recollections.list": {
        "type": "object", "required": ["memory_id"], "additionalProperties": False,
        "properties": {"memory_id": {"type": "string", "minLength": 1},
                        "include_history": {"type": "boolean"}},
    },
    "memory.categories.replace": {
        "type": "object", "required": ["memory_id", "categories"],
        "additionalProperties": False,
        "properties": {
            "memory_id": {"type": "string", "minLength": 1},
            "categories": {"type": "array", "minItems": 1, "items": {
                "type": "string", "enum": ["daily", "milestone", "sad", "sweet",
                                            "date", "plan", "sex", "anniversary",
                                            "reloplay", "diary"]}}},
    },
    "i.get": {"type": "object", "properties": {}, "additionalProperties": False},
    "i.versions.read": {"type": "object", "properties": {},
                         "additionalProperties": False},
    "i.items.list": {"type": "object", "properties": {},
                       "additionalProperties": False},
    "i.item.get": {
        "type": "object", "required": ["item_id"],
        "additionalProperties": False,
        "properties": {"item_id": {"type": "string", "minLength": 1}},
    },
    "i.item.history": {
        "type": "object", "required": ["item_id"],
        "additionalProperties": False,
        "properties": {"item_id": {"type": "string", "minLength": 1}},
    },
    "i.item.create": {
        "type": "object", "required": ["content"],
        "additionalProperties": False,
        "properties": {
            "content": {"type": "string", "minLength": 1},
            "operation_id": {"type": "string", "minLength": 1, "maxLength": 128},
            "change_reason": {"type": "string"},
            "relations": {"type": "array", "items": {
                "type": "object", "required": ["memory_id", "relation_type"],
                "additionalProperties": False,
                "properties": {
                    "memory_id": {"type": "string", "minLength": 1},
                    # CB-035：canonical 为 related_to（与读结果/
                    # relations.list 一致）；related 保留为旧客户端
                    # alias（service 层映射到 related_to）
                    "relation_type": {"type": "string", "enum": [
                        "changed_because_of", "clarified_by",
                        "informed_by", "related_to", "related"]}}}},
        },
    },
    "i.item.revise": {
        "type": "object",
        "required": ["item_id", "content", "expected_revision"],
        "additionalProperties": False,
        "properties": {
            "item_id": {"type": "string", "minLength": 1},
            "operation_id": {"type": "string", "minLength": 1, "maxLength": 128},
            "content": {"type": "string", "minLength": 1},
            "expected_revision": {"type": "integer", "minimum": 1},
            "change_reason": {"type": "string"},
            "informed_by_revision": {"type": "integer", "minimum": 1},
            "relations": {"type": "array", "items": {
                "type": "object", "required": ["memory_id", "relation_type"],
                "additionalProperties": False,
                "properties": {
                    "memory_id": {"type": "string", "minLength": 1},
                    # CB-035：canonical 为 related_to（与读结果/
                    # relations.list 一致）；related 保留为旧客户端
                    # alias（service 层映射到 related_to）
                    "relation_type": {"type": "string", "enum": [
                        "changed_because_of", "clarified_by",
                        "informed_by", "related_to", "related"]}}}},
        },
    },
    "i.item.restore": {
        "type": "object",
        "required": ["item_id", "restore_revision", "expected_revision"],
        "additionalProperties": False,
        "properties": {
            "item_id": {"type": "string", "minLength": 1},
            "operation_id": {"type": "string", "minLength": 1, "maxLength": 128},
            "restore_revision": {"type": "integer", "minimum": 1},
            "expected_revision": {"type": "integer", "minimum": 1},
            "change_reason": {"type": "string"},
            "relations": {"type": "array", "items": {
                "type": "object", "required": ["memory_id", "relation_type"],
                "additionalProperties": False,
                "properties": {
                    "memory_id": {"type": "string", "minLength": 1},
                    # CB-035：canonical 为 related_to（与读结果/
                    # relations.list 一致）；related 保留为旧客户端
                    # alias（service 层映射到 related_to）
                    "relation_type": {"type": "string", "enum": [
                        "changed_because_of", "clarified_by",
                        "informed_by", "related_to", "related"]}}}},
        },
    },
    "i.suggest": {
        "type": "object", "required": ["content"], "additionalProperties": False,
        "properties": {"content": {"type": "string", "minLength": 1}},
    },
    "i.suggestions.list": {
        "type": "object", "additionalProperties": False,
        "properties": {"status": {"type": "string",
                                   "enum": ["open", "accepted", "dismissed"]}},
    },
    "memory.recall": {
        "type": "object", "additionalProperties": False,
        "properties": {
            "query": {"type": "string"},
            "lexical_terms": {"type": "array", "maxItems": 16,
                              "items": {"type": "string", "minLength": 1, "maxLength": 256}},
            "keyword_match": {"type": "string", "enum": ["any", "all"]},
            "limit": {"type": "integer"},
            "cursor": {"type": "array", "items": {"anyOf": [
                {"type": "string"}, {"type": "null"}]}},
            "filters": {"type": "object", "additionalProperties": False,
                         "properties": {
                             "categories": {"type": "array", "items": {
                                 "type": "string"}},
                             "category_match": {"type": "string",
                                                 "enum": ["any", "all"]},
                             "mood_tags": {"type": "array", "items": {
                                 "type": "string"}},
                             "mood_match": {"type": "string",
                                             "enum": ["any", "all"]},
                             "event_date": {"type": "object",
                                             "additionalProperties": False,
                                             "properties": {
                                                 "from": {"type": "string"},
                                                 "to": {"type": "string"}}}}}},
    },
    # ---------- v1.3/v1.4 召回运行时（Recall Session + words 通道） ----------
    # query_plan 为自由对象：字段级校验（通道白名单/枚举/冲突检测）由
    # recall.models.validate_query_plan 在服务端执行。
    "memory.recall.round2": {
        "type": "object", "required": ["session_id", "reason", "operation_id"],
        "additionalProperties": False,
        "properties": {
            "covered_ranges": _COVERED_RANGES,
            "session_id": {"type": "string", "minLength": 1},
            "reason": {"type": "string", "minLength": 1},
            "conversation_scope": {"type": "string"},
            "offset": {"type": "integer"},
            "continuation_token": {"type": "string", "minLength": 1},
            "operation_id": {"type": "string", "minLength": 1}},
    },
    "memory.recall.start": {
        "type": "object",
        # 裁定（2026-10-04）：operation_id 与 request_ref 二选一——
        # request_ref 本身就是一次具体请求的幂等身份
        "required_oneof": [["operation_id", "request_ref"]],
        "additionalProperties": False,
        "properties": {
            "covered_ranges": _COVERED_RANGES,
            "query_plan": query_plan_schema(),
            "conversation_scope": {"type": "string"},
            "operation_id": {"type": "string", "minLength": 1},
            "request_ref": {"type": "string", "minLength": 1}},
    },
    # MANUAL_HANDOFF_JUDGE_SWITCH_V1（2026-10-08）：关闭模式续页——
    # 游标由服务端签发；result_set_id 必填防"猜集合"枚举
    "memory.recall.page": {
        "type": "object", "required": ["result_set_id"],
        "additionalProperties": False,
        "properties": {
            "covered_ranges": _COVERED_RANGES,
            "result_set_id": {"type": "string", "minLength": 1},
            "session_id": {"type": "string", "minLength": 1},
            "conversation_scope": {"type": "string"},
            "cursor": {"type": "string", "minLength": 1}},
    },
    "maintenance.recall_policy.get": {
        "type": "object", "additionalProperties": False,
        "properties": {},
    },
    "maintenance.recall_policy.update": {
        "type": "object",
        "required": ["expected_revision", "enabled"],
        "additionalProperties": False,
        "properties": {
            "expected_revision": {"type": "integer", "minimum": 0},
            "enabled": {"type": "boolean"},
            # null = 未选择 provider（关闭态保留配置的清空写法）
            "provider": {"anyOf": [
                {"type": "string", "enum": ["typesafe_jev",
                                            "codex_sdk", ""]},
                {"type": "null"}]},
            "model_id": {"anyOf": [{"type": "string"},
                                   {"type": "null"}]},
            "idempotency_key": {"type": "string", "minLength": 1}},
    },
    "source.attachments.sync": {
        "type": "object",
        "required": ["stream_id", "origin_message_id", "revision", "kind",
                      "payload", "operation_id"],
        "additionalProperties": False,
        "properties": {
            "stream_id": {"type": "string", "minLength": 1},
            "origin_message_id": {"type": "string", "minLength": 1},
            "revision": {"type": "integer", "minimum": 1},
            "kind": {"type": "string",
                      "enum": ["media", "call", "observation"]},
            "payload": {"type": "object"},
            "operation_id": {"type": "string", "minLength": 1}},
    },
    "memory.recall.refine": {
        "type": "object",
        "required": ["session_id", "query_plan"],
        "required_oneof": [["operation_id", "request_ref"]],
        "additionalProperties": False,
        "properties": {
            "covered_ranges": _COVERED_RANGES,
            "session_id": {"type": "string", "minLength": 1},
            "query_plan": query_plan_schema(),
            "expected_revision": {"type": "integer"},
            "continue_request_ref": {"type": "string", "minLength": 1},
            "conversation_scope": {"type": "string"},
            "operation_id": {"type": "string", "minLength": 1},
            "request_ref": {"type": "string", "minLength": 1}},
    },
    "memory.recall.reject": {
        "type": "object", "required": ["session_id", "operation_id"],
        "additionalProperties": False,
        "properties": {
            "session_id": {"type": "string", "minLength": 1},
            "candidate_ref": {"type": "string"},
            "resource_ref": {"type": "string"},
            "reject_target": {"type": "string",
                               "enum": ["candidate", "event", "word",
                                         "source_selection"]},
            "conversation_scope": {"type": "string"},
            "operation_id": {"type": "string", "minLength": 1}},
    },
    "memory.recall.accept": {
        "type": "object", "required": ["session_id", "operation_id"],
        "additionalProperties": False,
        "properties": {
            "session_id": {"type": "string", "minLength": 1},
            "candidate_ref": {"type": "string"},
            "close": {"type": "boolean"},
            "conversation_scope": {"type": "string"},
            "operation_id": {"type": "string", "minLength": 1}},
    },
    "memory.recall.navigate": {
        "type": "object", "required": ["session_id", "direction", "operation_id"],
        "additionalProperties": False,
        "properties": {
            "session_id": {"type": "string", "minLength": 1},
            "direction": {"type": "string",
                           "enum": ["earlier", "later"]},
            "anchor_candidate_ref": {"type": "string"},
            "conversation_scope": {"type": "string"},
            "operation_id": {"type": "string", "minLength": 1}},
    },
    "memory.recall.status": {
        "type": "object", "required": ["session_id"],
        "additionalProperties": False,
        "properties": {
            "session_id": {"type": "string", "minLength": 1},
            "conversation_scope": {"type": "string"}},
    },
    "memory.recall.close": {
        "type": "object", "required": ["session_id", "operation_id"],
        "additionalProperties": False,
        "properties": {
            "session_id": {"type": "string", "minLength": 1},
            "outcome": {"type": "string",
                         "enum": ["resolved", "cancelled"]},
            "conversation_scope": {"type": "string"},
            "operation_id": {"type": "string", "minLength": 1}},
    },
    # ===== EST_MARIPOSA_AUTO_SURFACING_V1（2026-10-19）：四新面输入
    # 合同（包内 contracts/*.schema.json 的仓内方言翻译；禁止
    # allowUnknownFields/additionalProperties 漏口）=====
    # SOL_RECALL_REFACTOR（2026-10-30）：prepare 合同承载 Sol 判定计划
    # （purpose/route/breadth/queries）；旧 event_hypotheses 分句假设链退役。
    # 近文上限 6→16：窗口按用户消息计数（3 条先前用户消息 + 其间回复 +
    # 依赖提问），不再是混合 LIMIT 6。
    "memory.surfacing.prepare": {
        "type": "object",
        "required": ["operation_id", "conversation_scope",
                     "source_input", "recent_dialogue",
                     "plan"],
        "additionalProperties": False,
        "properties": {
            "speaker_names": _SPEAKER_NAMES,
            "operation_id": {"type": "string", "minLength": 1},
            "conversation_scope": {"type": "string", "minLength": 1},
            # Absolute deadline from EST acceptance; older direct callers retain
            # the bounded local fallback, never a second budget in the host.
            "deadline_at": {"type": "string", "minLength": 1},
            # R1（裁定 2026-11-03）：E 下发的本轮剩余投递预算（最终投影
            # UTF-8 bytes）。属操作载荷（同 operation_id 重试同值）；
            # 可选——缺失=不启用 M 侧预算选择，E 终检仍权威。
            "delivery_budget_bytes": {"type": "integer", "minimum": 1},
            "source_input": {
                "type": "object",
                # occurred_at 允许 null（包合同 nullable）——本方言
                # required 不容 null，故不入 required，缺失按 null 处理
                "required": ["message_id", "revision", "sequence",
                             "text", "body_hash"],
                "additionalProperties": False,
                "properties": {
                    "message_id": {"type": "string", "minLength": 1},
                    "revision": {"type": "integer", "minimum": 1},
                    "sequence": {"type": "integer", "minimum": 0},
                    "text": {"type": "string"},
                    "body_hash": {"type": "string",
                                   "pattern": "^[0-9a-f]{64}$"},
                    "occurred_at": {"anyOf": [
                        {"type": "null"}, {"type": "string"}]}},
            },
            # RECALL_SOURCE_BOUNDARY（2026-11-01）：宿主下推的来源边界
            # （E 经 source_sync_receipts 解析的 sm id；可选，缺省=无边界）。
            # excluded=历史证据资格（触发消息及修订/回声，自动+主动共用）；
            # RR4-W2e（林石见 2026-11-10 修正稿）：排除资格是正确性约束，不做条数
            # 上限（旧 maxItems=64 使封存集增长后 E 无法完整下推）。SQL 层按块执行，
            # 单次逻辑检索仍对完整集合排除。
            "excluded_source_ids": {
                "type": "array",
                "items": {"type": "string", "minLength": 1}},
            "covered_ranges": _COVERED_RANGES,
            "recent_dialogue": {
                "type": "array", "maxItems": 16,
                "items": {
                    "type": "object",
                    "required": ["message_id", "revision", "role",
                                 "text", "sequence"],
                    "additionalProperties": False,
                    "properties": {
                        "message_id": {"type": "string", "minLength": 1},
                        "revision": {"type": "integer", "minimum": 1},
                        "role": {"enum": ["owner", "assistant"]},
                        "text": {"type": "string"},
                        "sequence": {"type": "integer", "minimum": 0},
                        "occurred_at": {"anyOf": [{"type": "null"},
                                                    {"type": "string"}]}}},
            },
            # SOL_R31（2026-11-16）：用途下沉到查询级——每个 query 声明
            # need_kind(event/words) 与 need(尚缺什么)；time_hint/speaker
            # 从计划级移到各 query 且仅约束该查询方向（计划级旧字段退役，
            # 不双份保存）。route 与各 query 的 need_kind 一致性由
            # _check_surface_prepare_plan 跨字段校验（02§2：JSON 合法只是
            # 格式条件，联动无效=失败，不改 none）。
            "plan": {
                "type": "object",
                "required": ["purpose", "route", "breadth", "queries"],
                "additionalProperties": False,
                "properties": {
                    "purpose": {"type": "string", "minLength": 1,
                                "maxLength": 400},
                    "route": {"enum": ["event", "words", "mixed"]},
                    "breadth": {"enum": ["single", "related"]},
                    "queries": {
                        "type": "array", "minItems": 1, "maxItems": 3,
                        "items": {
                            "type": "object",
                            "required": ["need_kind", "need",
                                         "semantic", "keywords"],
                            "additionalProperties": False,
                            "properties": {
                                "need_kind": {"enum": ["event", "words"]},
                                "need": {"type": "string", "minLength": 1,
                                         "maxLength": 240},
                                "source_mode": {"enum": [None, "words_only", "raw_context"]},
                                "person_focus": {"anyOf": [
                                    {"type": "null"},
                                    {"type": "object", "additionalProperties": False,
                                     "required": ["names", "order", "relation"],
                                     "properties": {
                                         "names": {"type": "array", "minItems": 1, "maxItems": 3,
                                                   "items": {"type": "string", "minLength": 2, "maxLength": 48}},
                                         "order": {"enum": ["latest", "relevance"]},
                                         "relation": {"enum": ["about", "participated"]},
                                     }},
                                ]},
                                "semantic": {"type": "string",
                                             "minLength": 1,
                                             "maxLength": 300},
                                "keywords": {
                                    "type": "array", "maxItems": 16,
                                    "items": {"type": "string",
                                              "minLength": 1,
                                              "maxLength": 48}},
                                # 查询级可空约束（缺席=null；仅约束本查询）
                                "time_hint": {"anyOf": [
                                    {"type": "null"},
                                    {"type": "string", "maxLength": 80}]},
                                "speaker": {"anyOf": [
                                    {"type": "null"},
                                    {"type": "string", "maxLength": 80}]},
                            },
                        },
                    },
                },
            },
            # SOL_R31：E 下传的本窗口实际已读内容最小投影（有界摘要行；
            # 可选——缺席=宿主未提供，判断不依赖）。供 Sol/JEV 按用途评
            # 估信息增量；进入 JEV 语境与缓存身份，不落第二份已读库。
            "covered_context": {
                "type": "array", "maxItems": 16,
                "items": {"type": "string", "minLength": 1,
                          "maxLength": 320}},
        },
    },
    "memory.surfacing.validate": {
        "type": "object",
        "required": ["operation_id", "conversation_scope",
                     "candidate_snapshot_ref", "source_input_ref",
                     "target_input", "recent_dialogue", "window_id",
                     "deadline_at"],
        "additionalProperties": False,
        "properties": {
            "speaker_names": _SPEAKER_NAMES,
            "operation_id": {"type": "string", "minLength": 1},
            "conversation_scope": {"type": "string", "minLength": 1},
            "candidate_snapshot_ref": {"type": "string", "minLength": 1},
            "words_view": {"type": "string", "enum": ["memory_with_words"]},
            # R1（裁定 2026-11-03）：预算贯穿 prepare→validate→check，
            # 同 job 同值（属操作载荷）；validate/check 接收并计入
            # payload_hash，消费点在 prepare 的赢家选择。
            "delivery_budget_bytes": {"type": "integer", "minimum": 1},
            "source_input_ref": {
                "type": "object",
                "required": ["message_id", "revision"],
                "additionalProperties": False,
                "properties": {
                    "message_id": {"type": "string", "minLength": 1},
                    "revision": {"type": "integer", "minimum": 1}},
            },
            "target_input": {
                "type": "object",
                # occurred_at 允许 null（包合同 nullable）——本方言
                # required 不容 null，故不入 required，缺失按 null 处理
                "required": ["message_id", "revision", "sequence",
                             "text", "body_hash"],
                "additionalProperties": False,
                "properties": {
                    "message_id": {"type": "string", "minLength": 1},
                    "revision": {"type": "integer", "minimum": 1},
                    "sequence": {"type": "integer", "minimum": 0},
                    "text": {"type": "string"},
                    "body_hash": {"type": "string",
                                   "pattern": "^[0-9a-f]{64}$"},
                    "occurred_at": {"anyOf": [
                        {"type": "null"}, {"type": "string"}]}},
            },
            "recent_dialogue": {
                "type": "array", "maxItems": 16,
                "items": {
                    "type": "object",
                    "required": ["message_id", "revision", "role",
                                 "text", "sequence"],
                    "additionalProperties": False,
                    "properties": {
                        "message_id": {"type": "string", "minLength": 1},
                        "revision": {"type": "integer", "minimum": 1},
                        "role": {"enum": ["owner", "assistant"]},
                        "text": {"type": "string"},
                        "sequence": {"type": "integer", "minimum": 0},
                        "occurred_at": {"anyOf": [{"type": "null"},
                                                    {"type": "string"}]}}},
            },
            "window_id": {"type": "string", "minLength": 1},
            "deadline_at": {"type": "string", "minLength": 1}},
    },
    "memory.surfacing.check": {
        "type": "object",
        "required": ["validation_receipt", "conversation_scope",
                     "target_message_id", "target_revision", "window_id"],
        "additionalProperties": False,
        "properties": {
            "validation_receipt": {"type": "string", "minLength": 1},
            "conversation_scope": {"type": "string", "minLength": 1},
            "target_message_id": {"type": "string", "minLength": 1},
            "target_revision": {"type": "integer", "minimum": 1},
            "window_id": {"type": "string", "minLength": 1},
            # R1（裁定 2026-11-03）：同 prepare/validate——载荷一致性字段
            "delivery_budget_bytes": {"type": "integer", "minimum": 1}},
    },
    "memory.detail.read": {
        "type": "object", "required": ["detail_ref"],
        "additionalProperties": False,
        "properties": {
            "conversation_scope": {"type": "string"},
            "view": {"enum": ["full", "model"]},
            "section": {"enum": ["memory", "relations", "source"]},
            "detail_ref": {"type": "string", "minLength": 1},
            "cursor": {"type": "string", "minLength": 1}},
    },
    # workspace.forgetting.* / workspace.review.*（v1.7 2026-09-28 整体
    # 退役）的 4 个死 schema 键已删（审计 1005B：schema_for 永远查不到
    # 它们——REGISTRY 不再注册这些能力）
}


_hold = V2_INPUT_SCHEMAS["memory.hold"]
_hold["allOf"] = [{"if": {"properties": {"creation_mode": {"const": "retrospective"}}, "required": ["creation_mode"]},
                   "then": {"required": ["memory_date"]}}]
_ordinary_categories = [name for name in CATEGORIES if name != "diary"]
_hold["properties"]["categories"]["items"]["enum"] = _ordinary_categories
_hold["properties"]["categories"]["description"] = (
    "普通分类可并列多选；reloplay 单分类隔离。" +
    "；".join(f"{name}={DESCRIPTIONS[name]}" for name in _ordinary_categories))
_hold["properties"]["categories"]["x-exclusive"] = ["reloplay"]
_hold["properties"]["plan_ids"]["description"] = (
    "关联已有计划时填写真实 plan_id。记录新计划时选 plan 分类并省略此字段，"
    "由服务端在保存记忆的同一事务创建并关联计划，需要 plan.create 权限。")
_hold["properties"]["date_confidence"]["default"] = DEFAULT_DATE_CONFIDENCE
_hold["properties"]["creation_mode"]["description"] = "contemporaneous=当下记录，省略 memory_date 时由服务端按业务时区取记录当日；retrospective=补记过去，须 memory_date。"
_hold["properties"]["memory_date"]["description"] = "事件发生日期（ISO 日期），补记必填；不以记录时间代替过去的事件日期。"
_hold["properties"]["mood"]["x-creation-mode"] = MOOD_CREATION_MODE
_hold["properties"]["mood"]["description"] = "仅 contemporaneous 可写当下心情；tags 或 text 任一出现都是写心情，两者都省略才是不写。"
_hold["properties"]["text"]["description"] = "自主选择保存，一条一事；正文可叙述经历和感受，逐字引语须有原文依据。"
# Round2 reasons are the gate's own closed set, not a copied host enumeration.
V2_INPUT_SCHEMAS["memory.recall.round2"]["properties"]["reason"]["enum"] = sorted(_ROUND2_REASONS)


def schema_for(capability: str) -> dict | None:
    # 裁定（2026-10-06 她/林石见批准）：V2_INPUT_SCHEMAS 是公开输入校验的
    # **唯一运行时正本**——不再回退历史 execution_pack v1.1 schema（历史合同
    # 绝不能重新成为当前运行时真源）。load_schemas() 仅存考古用途。
    return V2_INPUT_SCHEMAS.get(capability)


def _check_surface_prepare_plan(a: dict) -> None:
    """SOL_R31（02§2）：route 与各 query need_kind 的跨字段联动。

    JSON 结构合法不等于语义有效；route 必须与查询用途一致，mixed 必须确有
    两类未满足需要。违规按 SCHEMA_VIOLATION 失败，不静默降级成旧计划。
    """
    plan = a.get("plan") or {}
    route = plan.get("route")
    kinds = [q.get("need_kind") for q in plan.get("queries") or []]
    if any(q.get("person_focus") and q["need_kind"] != "event"
           for q in plan.get("queries") or []):
        raise Forbidden("person_focus requires an event query",
                        code="SCHEMA_VIOLATION",
                        capability="memory.surfacing.prepare")
    if route == "event" and any(k != "event" for k in kinds):
        raise Forbidden("route=event 但存在非 event 查询",
                        code="SCHEMA_VIOLATION",
                        capability="memory.surfacing.prepare")
    if route == "words" and any(k != "words" for k in kinds):
        raise Forbidden("route=words 但存在非 words 查询",
                        code="SCHEMA_VIOLATION",
                        capability="memory.surfacing.prepare")
    if route == "mixed" and not ("event" in kinds and "words" in kinds):
        raise Forbidden("route=mixed 须同时含 event 与 words 查询",
                        code="SCHEMA_VIOLATION",
                        capability="memory.surfacing.prepare")


#: 能力级跨字段校验（validate() 通用规则之后执行）
_CROSS_FIELD_CHECKS = {
    "memory.surfacing.prepare": _check_surface_prepare_plan,
}


def validate(capability: str, arguments: dict) -> None:
    """按规格 schema 严格校验；违规抛 FORBIDDEN(SCHEMA_VIOLATION)。"""
    sch = schema_for(capability)
    if not sch:
        return
    if not isinstance(arguments, dict):
        raise Forbidden("arguments must be an object",
                        code="SCHEMA_VIOLATION", capability=capability)
    props = sch.get("properties", {})
    # 裁定（2026-10-04）：二选一必填组——组内至少一个非空字段；
    # request_ref 的既有合法位置含 query_plan 内（QueryPlan 字段）
    def _group_value(field: str):
        v = arguments.get(field)
        if v in (None, "") and field == "request_ref" and                 isinstance(arguments.get("query_plan"), dict):
            v = arguments["query_plan"].get("request_ref")
        return v

    for group in sch.get("required_oneof", []):
        if not any(_group_value(g) not in (None, "") for g in group):
            raise Forbidden(
                f"missing required field (one of {group})",
                code="SCHEMA_VIOLATION", capability=capability,
                fields=list(group))
    for req in sch.get("required", []):
        if req not in arguments or arguments[req] in (None, ""):
            raise Forbidden(f"missing required field: {req}",
                            code="SCHEMA_VIOLATION", capability=capability,
                            field=req)
    if sch.get("additionalProperties") is False:
        for k in arguments:
            if k not in props:
                raise Forbidden(f"unexpected field: {k}",
                                code="SCHEMA_VIOLATION", capability=capability,
                                field=k)
    combinations = {k: sch[k] for k in ("allOf", "anyOf", "not", "if", "then", "else") if k in sch}
    if combinations and not _matches(combinations, arguments, sch):
        raise Forbidden("argument combination does not match schema", code="SCHEMA_VIOLATION", capability=capability)
    for k, v in arguments.items():
        spec = props.get(k)
        if spec is None:
            continue
        if not _matches(spec, v, sch):
            raise Forbidden(f"field {k} does not match schema",
                            code="SCHEMA_VIOLATION", capability=capability,
                            field=k)
    if any(r["end_char"] <= r["start_char"] for r in arguments.get("covered_ranges", [])):
        raise Forbidden("covered_ranges requires start_char < end_char",
                        code="SCHEMA_VIOLATION", capability=capability,
                        field="covered_ranges")
    cross = _CROSS_FIELD_CHECKS.get(capability)
    if cross is not None:
        cross(arguments)


# Event ranges share the existing source member contract, but never quote offsets.
from copy import deepcopy as _copy_schema
_event_range = _copy_schema(V2_INPUT_SCHEMAS["memory.hold"]["properties"]["source_selections"])
for _key in ("start_char_offset", "end_char_offset"):
    _event_range["items"]["properties"].pop(_key, None)
V2_INPUT_SCHEMAS["memory.hold"]["properties"]["event_source_ranges"] = _event_range
V2_INPUT_SCHEMAS["source.binding.bind"]["properties"].update({
    "event_scope": {"type": "boolean"},
    "members": _copy_schema(_event_range["items"]["properties"]["members"]),
})

V2_INPUT_SCHEMAS["source.memory.open"]["properties"]["cursor"] = {"type": "string", "minLength": 1}

V2_INPUT_SCHEMAS['source.binding.bind']['properties']['source_revision'] = {'type': 'string', 'minLength': 64, 'maxLength': 64}
_event_endpoints = {'type': 'object', 'additionalProperties': False,
    'required': ['conversation_id', 'start_message_id', 'end_message_id', 'source_revision'],
    'properties': {key: {'type': 'string', 'minLength': 1} for key in
                   ['conversation_id', 'start_message_id', 'end_message_id', 'source_revision']}}
V2_INPUT_SCHEMAS['memory.hold']['properties']['event_source_ranges']['items'] = {
    'anyOf': [_copy_schema(_event_range['items']), _event_endpoints]}
V2_INPUT_SCHEMAS['source.range.open']['properties']['for_binding'] = {'type': 'boolean'}

# The automatic writer commits the whole decision. The original single-range
# contract stays available to the manual binding tool.
_single_bind = V2_INPUT_SCHEMAS["source.binding.bind"]
_batch_bind = {
    "type": "object", "additionalProperties": False,
    "required": ["memory_id", "expected_memory_version", "expected_binding_ids",
                 "event_source_ranges", "operation_id"],
    "properties": {
        "memory_id": {"type": "string", "minLength": 1},
        "expected_memory_version": {"type": "integer", "minimum": 1},
        "expected_binding_ids": _single_bind["properties"]["expected_binding_ids"],
        "event_source_ranges": {**_event_range, "minItems": 1, "maxItems": 100},
        "operation_id": {"type": "string", "minLength": 1, "maxLength": 200},
    },
}
V2_INPUT_SCHEMAS["source.binding.bind"] = {"type": "object", "anyOf": [_single_bind, _batch_bind]}
V2_INPUT_SCHEMAS["source.bindings.of_memory"] = {
    "type": "object", "additionalProperties": False, "required": ["memory_id"],
    "properties": {"memory_id": {"type": "string", "minLength": 1},
                   "operation_id": _batch_bind["properties"]["operation_id"]},
}
V2_INPUT_SCHEMAS["memory.calendar"] = {
    "type": "object", "additionalProperties": False, "required": ["period"],
    "properties": {"period": {"type": "string", "pattern": r"^\d{4}-\d{2}(-\d{2})?$"},
                   "after": {"type": "string", "minLength": 1},
                   "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                   "origin_group": {"type": "string", "enum": ["normal", "unverified"]}},
}
V2_INPUT_SCHEMAS["memory.bucket.read"] = {
    "type": "object", "additionalProperties": False, "required": ["memory_id"],
    "properties": {
        "memory_id": {"type": "string", "minLength": 1},
        "cursor": {"type": "string", "minLength": 1},
        "section": {"type": "string", "enum": ["memory", "relations", "source"]},
        "page_bytes": {"type": "integer", "minimum": 1024, "maximum": 262144},
    },
}
V2_INPUT_SCHEMAS["plan.calendar"] = {
    "type": "object", "additionalProperties": False, "required": ["period"],
    "properties": {"period": {"type": "string", "pattern": r"^\d{4}-\d{2}(-\d{2})?$"},
                   "after": {"type": "string", "minLength": 1},
                   "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                   "origin_group": {"type": "string", "enum": ["normal", "unverified"]}},
}
V2_INPUT_SCHEMAS["plan.unlinked_buckets"] = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "after": {"type": "string", "minLength": 1},
        "limit": {"type": "integer", "minimum": 1, "maximum": 200},
    },
}
V2_INPUT_SCHEMAS["memory.diary.list"] = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "references_only": {"type": "boolean", "description": "仅返回一次性的日记创建事实，不返回正文或更新活动"},
        "author": {"type": "string", "enum": ["jiaming", "qiaosheng", "unknown"]},
        "pinned": {"type": "boolean"},
        "unread_only": {"type": "boolean"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 200},
        "cursor_date": {"anyOf": [{"type": "string"}, {"type": "null"}]},
        "cursor": {"type": "object", "additionalProperties": False,
                   "properties": {
                       "memory_date": {"anyOf": [{"type": "string"}, {"type": "null"}]},
                       "created_at": {"type": "string", "minLength": 1},
                       "memory_id": {"type": "string", "minLength": 1}}},
    },
}
V2_INPUT_SCHEMAS["memory.diary.get"] = {
    "type": "object", "additionalProperties": False, "required": ["memory_id"],
    "properties": {
        "memory_id": {"type": "string", "minLength": 1},
        "mark_read": {"type": "boolean"},
    },
}

# 日记的作者和写入日只由认证主体与服务端时钟产生。
_DIARY_WORD = {
    "type": "object", "additionalProperties": False,
    "required": ["speaker", "text"],
    "properties": {
        "speaker": {"type": "string", "enum": ["jiaming", "qiaosheng"]},
        "text": {"type": "string", "minLength": 1},
    },
}
_DIARY_MOOD = {
    "anyOf": [
        {"type": "string", "maxLength": 200},
        {"type": "null"},
    ],
}
V2_INPUT_SCHEMAS["memory.diary.create"] = {
    "type": "object", "additionalProperties": False,
    "required": ["original_title", "text"],
    "properties": {
        "original_title": {"type": "string", "minLength": 1, "maxLength": 30},
        "text": {"type": "string", "minLength": 1},
        "mood": _DIARY_MOOD,
        "our_words": {"type": "array", "items": _DIARY_WORD},
    },
}
V2_INPUT_SCHEMAS["memory.diary.update"] = {
    "type": "object", "additionalProperties": False,
    "required": ["memory_id", "expected_version"],
    "properties": {
        "memory_id": {"type": "string", "minLength": 1},
        "expected_version": {"type": "integer", "minimum": 1},
        "notify_again": {"type": "boolean", "description": "明确选择保存后再提醒对方，默认不提醒。"},
        "original_title": {"type": "string", "minLength": 1, "maxLength": 30},
        "text": {"type": "string", "minLength": 1},
        "mood": _DIARY_MOOD,
        "our_words": {"type": "array", "items": {
            **_DIARY_WORD,
            "properties": {**_DIARY_WORD["properties"],
                           "word_id": {"type": "string", "minLength": 1}},
        }},
    },
}
V2_INPUT_SCHEMAS["memory.diary.pin"] = {
    "type": "object", "additionalProperties": False,
    "required": ["memory_id", "pinned"],
    "properties": {
        "memory_id": {"type": "string", "minLength": 1},
        "pinned": {"type": "boolean"},
    },
}
V2_INPUT_SCHEMAS["memory.diary.delete"] = {
    "type": "object", "additionalProperties": False,
    "required": ["memory_id"],
    "properties": {
        "memory_id": {"type": "string", "minLength": 1},
        "reason": {"type": "string", "minLength": 1, "maxLength": 500},
    },
}
V2_INPUT_SCHEMAS["memory.diary.delete.list"] = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "request_id": {"type": "string", "minLength": 1},
        "limit": {"type": "integer", "minimum": 1, "maximum": 200},
        "cursor": {
            "type": "object", "additionalProperties": False,
            "required": ["created_at", "request_id"],
            "properties": {
                "created_at": {"type": "string", "minLength": 1},
                "request_id": {"type": "string", "minLength": 1},
            },
        },
        "status": {"type": "string", "enum": ["pending", "approved", "rejected", "withdrawn", "superseded"]},
        "memory_id": {"type": "string", "minLength": 1},
        "role": {"type": "string", "enum": ["all", "approver", "requester"]},
    },
}
V2_INPUT_SCHEMAS["memory.diary.delete.decide"] = {
    "type": "object", "additionalProperties": False,
    "required": ["request_id", "decision"],
    "properties": {
        "request_id": {"type": "string", "minLength": 1},
        "decision": {"type": "string", "enum": ["approve", "reject"]},
        "rejection_reason": {"type": "string", "minLength": 1, "maxLength": 500},
    },
}
V2_INPUT_SCHEMAS["memory.diary.delete.withdraw"] = {
    "type": "object", "additionalProperties": False,
    "required": ["request_id"],
    "properties": {
        "request_id": {"type": "string", "minLength": 1},
    },
}
V2_INPUT_SCHEMAS["memory.diary.calendar"] = {
    "type": "object", "additionalProperties": False, "required": ["period"],
    "properties": {
        "period": {"type": "string", "pattern": r"^\d{4}-\d{2}(-\d{2})?$"},
        "after": {"type": "string", "minLength": 1},
        "limit": {"type": "integer", "minimum": 1, "maximum": 200},
    },
}
for _action in ("list", "get", "create", "update", "pin",
                "delete", "delete.list", "delete.decide", "delete.withdraw"):
    V2_INPUT_SCHEMAS[f"memory.diary.owner.{_action}"] = V2_INPUT_SCHEMAS[f"memory.diary.{_action}"]
