"""包 2 返修（2026-11-17，Codex 复审指令）M 侧两项定向：

1. P2-5：bootstrap 近三日条目携带**正文当前版本号** version（与 representation_version
   语义分开）——E 开窗 vN 展示与 memory_update.expected_version 的真实来源；修订后
   version 前进、旧 N 提交得版本冲突（经正式 memory.update 入口）。
2. P1-2：source.bindings.of_memory 按**记忆**列全部有效绑定（只读领域入口）——
   跨会话人工绑定防护的核对基础（会话方向查询看不到其他会话的绑定）。
"""
from __future__ import annotations

import pytest

from mariposa import db
from mariposa.bootstrap import service as bootstrap
from mariposa.capabilities import registry
from mariposa.identity import service as identity
from mariposa.memory import service as memory
from mariposa.memory.extras import update_text
from mariposa.errors import VersionConflict
from tests.conftest import reset_all


@pytest.fixture()
def jiaming():
    reset_all()
    return identity.Principal("jiaming", "char", "agent", "estomago", "bj")


def _hold(p, text="返修正文", title="返修标题"):
    return memory.hold(p, text=text, original_title=title,
                       categories=["daily"], creation_mode="contemporaneous",
                       raw_pending=False)


class TestBootstrapBodyVersion:
    def test_item_carries_body_version_and_advances_on_revision(self, jiaming):
        r = _hold(jiaming)
        mid = r["memory_id"]
        pack = bootstrap.get("jiaming", "estomago", "estomago")
        item = next(it for it in pack["memory_days"]["items"]
                    if it["memory_id"] == mid)
        v1 = item["version"]
        assert isinstance(v1, int) and v1 >= 1, "正文当前版本号进开窗条目"
        assert "representation_version" in item, "representation 语义保留"

        # 修订一次：正式 memory.update 入口（expected_version=E 的 CAS）
        update_text("jiaming", mid, expected_version=v1,
                    text="返修正文（修订后）")
        pack2 = bootstrap.get("jiaming", "estomago", "estomago")
        item2 = next(it for it in pack2["memory_days"]["items"]
                     if it["memory_id"] == mid)
        assert item2["version"] == v1 + 1, "修订后 version 前进"

        # 旧 N 再提交：版本冲突（同一 ID/旧 N 不可覆盖新正文）
        with pytest.raises(VersionConflict):
            update_text("jiaming", mid, expected_version=v1,
                        text="旧版本提交应被拒")


class TestBindingsOfMemory:
    def test_of_memory_lists_all_bindings_readonly(self, jiaming):
        r = _hold(jiaming, text="按记忆查绑定")
        mid = r["memory_id"]
        out = registry.invoke(jiaming, "source.bindings.of_memory",
                              {"memory_id": mid}, None)
        assert out["data"]["bindings"] == [], "无绑定时为空列表"

        # 领域正本插一行绑定（前置会话/消息行满足外键——本项验证能力入口的读取面）
        with db.formal() as conn:
            conn.execute(
                "INSERT INTO source_conversations(id, provider,"
                " provider_conversation_id, message_count,"
                " first_import_batch_id, last_import_batch_id)"
                " VALUES ('sc_t', 'estomago', 'room-ofm', 2,"
                " 'batch_ofm', 'batch_ofm')")
            for i, smid in enumerate(("sm_a", "sm_b"), start=1):
                conn.execute(
                    "INSERT INTO source_messages(id, conversation_id,"
                    " provider, provider_conversation_id,"
                    " provider_message_id, normalized_sender, sequence,"
                    " published, content_hash, import_batch_id)"
                    " VALUES (?, 'sc_t', 'estomago', 'room-ofm', ?,"
                    " 'human', ?, 1, ?, 'batch_ofm')",
                    (smid, f"pm_{smid}", i, "h" * 64))
            conn.execute(
                "INSERT INTO memory_source_bindings(binding_id, memory_id,"
                " conversation_id, start_message_id, end_message_id,"
                " bind_confidence, created_by, created_at)"
                " VALUES ('bnd_test_ofm', ?, 'sc_t', 'sm_a', 'sm_b',"
                " 'exact', 'jiaming', '2026-11-17T00:00:00Z')", (mid,))
        out2 = registry.invoke(jiaming, "source.bindings.of_memory",
                               {"memory_id": mid}, None)
        rows = out2["data"]["bindings"]
        assert len(rows) == 1 and rows[0]["binding_id"] == "bnd_test_ofm"
        assert rows[0]["memory_id"] == mid


class TestBindAtomicGuards:
    """三轮复审②（2026-11-17）：bind 提交时原子核对判断快照——
    expected_memory_version（版本移动→VersionConflict）与
    expected_binding_ids（判断后新建绑定→EVENT_SOURCE_STATE_CHANGED）。"""

    def _fixture(self, p):
        r = _hold(p, text="原子核对正文", title="原子核对")
        with db.formal() as conn:
            conn.execute(
                "INSERT INTO source_conversations(id, provider,"
                " provider_conversation_id, message_count,"
                " first_import_batch_id, last_import_batch_id)"
                " VALUES ('sc_atom', 'estomago', 'room-atom', 2,"
                " 'batch_atom', 'batch_atom')")
            for i, smid in enumerate(("sm_atom_a", "sm_atom_b"), start=1):
                conn.execute(
                    "INSERT INTO source_messages(id, conversation_id,"
                    " provider, provider_conversation_id,"
                    " provider_message_id, normalized_sender, sequence,"
                    " published, content_hash, import_batch_id)"
                    " VALUES (?, 'sc_atom', 'estomago', 'room-atom', ?,"
                    " 'human', ?, 1, ?, 'batch_atom')",
                    (smid, f"pm_{smid}", i, "h" * 64))
        return r["memory_id"]


    def test_version_moved_rejected(self, jiaming):
        from mariposa.source import binding as source_binding
        mid = self._fixture(jiaming)
        # 判断基于 v1；提交前正文升到 v2 → 旧判断被拒
        update_text("jiaming", mid, expected_version=1, text="修订后正文")
        with pytest.raises(VersionConflict):
            source_binding.bind("jiaming", mid, "sc_atom",
                                "sm_atom_a", "sm_atom_b",
                                expected_memory_version=1,
                                expected_binding_ids=[])

    def test_new_binding_after_judgement_rejected(self, jiaming):
        from mariposa.source import binding as source_binding
        from mariposa.errors import Forbidden
        mid = self._fixture(jiaming)
        with db.formal() as conn:
            conn.execute(
                "INSERT INTO memory_source_bindings(binding_id, memory_id,"
                " conversation_id, start_message_id, end_message_id,"
                " bind_confidence, created_by, created_at)"
                " VALUES ('bnd_atom_late', ?, 'sc_atom', 'sm_atom_a',"
                " 'sm_atom_b', 'exact', 'jiaming',"
                " '2026-11-17T01:00:00Z')", (mid,))
        with pytest.raises(Forbidden) as ei:
            source_binding.bind("jiaming", mid, "sc_atom",
                                "sm_atom_a", "sm_atom_b",
                                expected_memory_version=None,
                                expected_binding_ids=[])
        assert getattr(ei.value, "code", "") == "EVENT_SOURCE_STATE_CHANGED"

    def test_matching_snapshot_passes(self, jiaming):
        from mariposa.source import binding as source_binding
        mid = self._fixture(jiaming)
        # start==end（单条消息区间，无需 parent 链）；快照匹配 → 正常写入
        out = source_binding.bind("jiaming", mid, "sc_atom",
                                  "sm_atom_a", "sm_atom_a",
                                  expected_memory_version=1,
                                  expected_binding_ids=[])
        assert out["binding_id"]


    def test_decision_rolls_back_then_replays_with_live_sources(self, jiaming):
        from mariposa.errors import Forbidden, MariposaError
        mid = self._fixture(jiaming)
        def segment(suffix):
            return {"conversation_id": "sc_atom", "members": [
                {"source_message_id": "sm_atom_" + suffix, "content_hash": "x" * 64}]}
        args = {"memory_id": mid, "expected_memory_version": 1, "expected_binding_ids": [],
                "operation_id": "decision-1", "event_source_ranges": [segment("a"), segment("absent")]}
        with db.formal() as conn:
            current = conn.execute("SELECT content_hash FROM source_messages WHERE id='sm_atom_a'").fetchone()[0]
        for item in args["event_source_ranges"]:
            item["members"][0]["content_hash"] = current
        def state():
            return registry.invoke(jiaming, "source.bindings.of_memory",
                                   {"memory_id": mid, "operation_id": "decision-1"}, None)["data"]
        with pytest.raises(MariposaError):
            registry.invoke(jiaming, "source.binding.bind", args, None)
        assert state() == {"bindings": [], "event_bindings": [], "event_source_status": "unbound", "receipt": None}
        args["event_source_ranges"][1]["members"][0]["source_message_id"] = "sm_atom_b"
        result = registry.invoke(jiaming, "source.binding.bind", args, None)["data"]
        ids = result["binding_ids"]
        assert len(ids) == len(set(ids)) == 2
        assert state()["receipt"]["binding_ids"] == ids
        assert registry.invoke(jiaming, "source.binding.bind", args, None)["data"]["binding_ids"] == ids
        registry.invoke(jiaming, "source.binding.correct", {"binding_id": ids[0],
                        "correction_action": "remove_wrong_binding", "operation_id": "clear-a"}, None)
        with pytest.raises(Forbidden, match="撤销"):
            registry.invoke(jiaming, "source.binding.bind", args, None)
        assert [b["binding_id"] for b in state()["bindings"]] == [ids[1]]


class TestBindIdempotentReplay:
    """生命周期④（2026-11-17）：段操作身份走 M 既有幂等层——同 idempotency_key
    重放返回**原回执**（同 binding_id，不双写）。这是回执丢失段找回的事实基础。"""

    def test_same_key_replay_returns_original_binding(self, jiaming):
        r = _hold(jiaming, text="幂等重放正文", title="幂等重放")
        mid = r["memory_id"]
        with db.formal() as conn:
            conn.execute(
                "INSERT INTO source_conversations(id, provider,"
                " provider_conversation_id, message_count,"
                " first_import_batch_id, last_import_batch_id)"
                " VALUES ('sc_idem', 'estomago', 'room-idem', 1,"
                " 'batch_idem', 'batch_idem')")
            conn.execute(
                "INSERT INTO source_messages(id, conversation_id,"
                " provider, provider_conversation_id,"
                " provider_message_id, normalized_sender, sequence,"
                " published, content_hash, import_batch_id)"
                " VALUES ('sm_idem_a', 'sc_idem', 'estomago',"
                " 'room-idem', 'pm_idem_a', 'human', 1, 1, ?,"
                " 'batch_idem')", ("h" * 64,))
        args = {"memory_id": mid, "conversation_id": "sc_idem",
                "start_message_id": "sm_idem_a", "end_message_id": "sm_idem_a"}
        out1 = registry.invoke(jiaming, "source.binding.bind", args,
                               "source-bind:testjob:0")
        out2 = registry.invoke(jiaming, "source.binding.bind", args,
                               "source-bind:testjob:0")
        b1 = out1["data"]["binding_id"]
        assert b1 and out2["data"]["binding_id"] == b1, \
            "同操作键重放返回原回执（回执丢失找回的机制基础）"
        with db.formal() as conn:
            n = conn.execute(
                "SELECT COUNT(*) n FROM memory_source_bindings"
                " WHERE memory_id=?", (mid,)).fetchone()["n"]
        assert n == 1, "重放不双写"
        # expected 参数经正式 schema 放行（生命周期③）
        out3 = registry.invoke(jiaming, "source.binding.bind", {
            **args, "expected_memory_version": 1,
            "expected_binding_ids": [b1],
            "start_message_id": "sm_idem_a", "end_message_id": "sm_idem_a",
            "conversation_id": "sc_idem"}, "source-bind:testjob:1")
        assert out3["data"]["binding_id"]


class TestIngestEmptyText:
    """归档死信根因（2026-11-17 生产）：E 对无转写的空正文消息按 B03 如实发
    text=''，被 required 非空语义拒（SCHEMA_VIOLATION 死信 bb273899）。修后：
    text 显式声明 minLength:0 时空串放行（缺席/null 仍拒）。"""

    def test_empty_text_passes_absent_still_rejected(self):
        from mariposa.capabilities.input_schemas import V2_INPUT_SCHEMAS as INPUT_SCHEMAS
        schema = INPUT_SCHEMAS["source.ingest"]
        base = {
            "operation_id": "t-empty-1", "stream_id": "s",
            "origin_instance": "estomago", "origin_conversation_id": "c",
            "messages": [{
                "origin_message_id": "m1", "revision": 1,
                "conversation_sequence": 1, "sender": "user",
                "published_kind": "chat_message", "text": "",
                "assets": [], "content_hash": "h" * 64,
            }],
        }
        from mariposa.capabilities.input_schemas import _matches
        assert _matches(schema, base, schema) is True, "空串 text（声明 minLength:0）放行"
        no_text = {**base}
        no_text["messages"] = [{**base["messages"][0]}]
        del no_text["messages"][0]["text"]
        assert _matches(schema, no_text, schema) is False, "text 缺席仍拒"
        null_text = {**base, "messages": [{**base["messages"][0], "text": None}]}
        assert _matches(schema, null_text, schema) is False, "text null 仍拒"

def test_calendar_uses_event_date_and_current_bucket(jiaming):
    event_day = "2025-07-09"
    result = memory.hold(jiaming, text="当天记忆", original_title="当天标题", categories=["daily"],
                         creation_mode="retrospective", memory_date=event_day, raw_pending=False,
                         origin_trigger="chat")
    mid = result["memory_id"]
    def calendar(period):
        return registry.invoke(jiaming, "memory.calendar", {"period": period}, None)["data"]
    assert calendar(event_day[:7])["days"] == [
        {"date": event_day, "total": 1, "unbound": 1, "unverified_total": 0, "unverified_unbound": 0}
    ]
    assert calendar(event_day)["items"] == [
        {"memory_id": mid, "memory_date": event_day, "title": "当天标题", "origin_trigger": "chat", "source_count": 0, "event_source_status": "unbound"}
    ]
    from mariposa.deletion.service import direct_delete
    direct_delete("jiaming", mid)
    assert calendar(event_day)["items"] == []
