"""2026-10-23: current same-turn contract, no paid providers or model loads."""
from datetime import datetime, timedelta, timezone
import hashlib
import socket

import pytest

from mariposa import config, db
from mariposa.capabilities import registry
from mariposa.surfacing import service, judge, facts, store
from mariposa.errors import Busy, OutcomeUnknown
from tests.unit.test_surface_capability import _policy_on, _hold, CountingTransport


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", lambda *a, **k: pytest.fail("external network forbidden"))
    judge.clear_transport_override()
    yield
    judge.clear_transport_override()


def source():
    text = "你还记得2026年7月9日记忆库建成那件事吗？"
    return {"message_id": "same-turn", "revision": 1, "sequence": 1,
            "text": text, "body_hash": hashlib.sha256(text.encode()).hexdigest(), "occurred_at": None}


def prepare_args():
    src = source()
    return {"operation_id": "audit-prepare", "conversation_scope": "audit-room",
            "source_input": src, "recent_dialogue": [],
            "plan": {"purpose": "找用户当前提到的往事证据",
                     "route": "event", "breadth": "single",
                     "queries": [{"need_kind": "event", "need": "找到相关历史事件证据", "semantic": src["text"], "keywords": []}],
                     }}


def invoke(actors, name, args):
    return registry.invoke(actors["jiaming"], name, args, None)["data"]


def prepared(actors, monkeypatch):
    _policy_on(monkeypatch)
    _hold(actors, 1, text="2026年7月9日记忆库建成了。", original_title="记忆库建成")
    transport = CountingTransport()
    judge.set_transport_for_tests(transport)
    p = invoke(actors, "memory.surfacing.prepare", prepare_args())
    assert p["status"] == "prepared"
    args = {"operation_id": "audit-validate", "conversation_scope": "audit-room",
            "candidate_snapshot_ref": p["candidate_snapshot_ref"],
            "source_input_ref": {"message_id": source()["message_id"], "revision": 1},
            "target_input": source(), "recent_dialogue": [], "window_id": "w-audit",
            "deadline_at": (datetime.now(timezone.utc) + timedelta(seconds=10)).isoformat()}
    return transport, args


def test_expired_prepare_total_deadline_prevents_retrieval(actors, monkeypatch):
    _policy_on(monkeypatch)
    monkeypatch.setattr(service.cand_mod, "tiered_partition_retrieval", lambda *a, **k: pytest.fail("expired retrieval ran"))
    args = {**prepare_args(), "deadline_at": "2000-01-01T00:00:00+00:00"}
    result = invoke(actors, "memory.surfacing.prepare", args)
    assert result["reason_code"] == "SURFACE_TIMEOUT"


def test_prepare_remaining_budget_covers_retrieval_and_judge(actors, monkeypatch):
    _policy_on(monkeypatch)
    _hold(actors, 1, text="2026年7月9日记忆库建成了。", original_title="记忆库建成")
    real = service.cand_mod.tiered_partition_retrieval
    clock = [100.0]
    monkeypatch.setattr(service.time, "monotonic", lambda: clock[0])
    def slow(*a, **kw):
        result = real(*a, **kw)
        clock[0] += 2.0
        return result
    monkeypatch.setattr(service.cand_mod, "tiered_partition_retrieval", slow)
    judge.set_transport_for_tests(lambda _: pytest.fail("late judge ran"))
    args = {**prepare_args(), "deadline_at": (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat()}
    result = invoke(actors, "memory.surfacing.prepare", args)
    assert result["reason_code"] == "SURFACE_TIMEOUT"
    assert result["selected_count"] == 0


@pytest.mark.parametrize("change", ["source_ref", "target_id", "target_revision", "target_hash"])
def test_validate_rejects_rebinding_without_another_judge_call(actors, monkeypatch, change):
    transport, args = prepared(actors, monkeypatch)
    if change == "source_ref": args["source_input_ref"]["message_id"] = "another-source"
    elif change == "target_id": args["target_input"]["message_id"] = "next-turn"
    elif change == "target_revision": args["target_input"]["revision"] = 2
    else: args["target_input"]["body_hash"] = "b" * 64
    before = transport.calls
    result = invoke(actors, "memory.surfacing.validate", args)
    assert result["status"] == "rejected"
    assert result["reason_code"] == "SURFACE_TARGET_MISMATCH"
    assert transport.calls == before


def test_final_check_honors_revoked_current_dialogue_grant(actors, monkeypatch):
    transport, args = prepared(actors, monkeypatch)
    result = invoke(actors, "memory.surfacing.validate", args)
    assert result["status"] == "ready"
    before = transport.calls
    with db.formal() as conn:
        conn.execute("UPDATE recall_judge_policy SET allowed_data='{}' WHERE id=1")
    checked = invoke(actors, "memory.surfacing.check", {
        "validation_receipt": result["validation_receipt"], "conversation_scope": "audit-room",
        "target_message_id": source()["message_id"], "target_revision": 1, "window_id": "w-audit"})
    assert checked["valid"] is False
    assert checked["reason_code"] == "SURFACE_OUTBOUND_NOT_GRANTED"
    assert transport.calls == before


@pytest.mark.parametrize("state,expected", [("running", Busy), ("unknown", OutcomeUnknown)])
def test_validate_inflight_or_unknown_operation_never_runs_judge_again(actors, monkeypatch, state, expected):
    transport, args = prepared(actors, monkeypatch)
    op_key = "surface:validate:" + args["operation_id"]
    assert store.claim_operation("jiaming", op_key, store.payload_hash(args)) is None
    if state == "unknown":
        store.mark_unknown("jiaming", op_key)
    before = transport.calls
    with pytest.raises(expected):
        invoke(actors, "memory.surfacing.validate", args)
    assert transport.calls == before


def test_explicit_dates_are_real_constraints_not_ignored():
    # v5：日期约束来自完整源消息原话 + plan.time_hint 的显式日期
    text = "2026年7月9日记忆库建成，也是结婚纪念日。"
    plan = {"purpose": "找那天的往事", "route": "event", "breadth": "single",
            "queries": [{"need_kind": "event", "need": "找到相关历史事件证据",
                     "semantic": "记忆库建成那天", "keywords": [],
                     "time_hint": "2026年7月9日", "speaker": None}]}
    groups = judge.plan_groups({"text": text}, plan)
    constraint = groups[0].constraints
    assert constraint["dates"] == [{"year": 2026, "month": 7, "day": 9}]
    verdict = facts.hard_checks({"memory_date": "2026-08-19"}, constraint)
    assert verdict["time"]["status"] == "conflict"


def test_relative_time_hint_cannot_manufacture_a_date():
    # 相对措辞（"那天/前几年"）不得凭空造出显式日期；无年份不猜年份
    text = "我们当初约定好的那件事，你还记得吗？"
    plan = {"purpose": "找那次约定", "route": "event", "breadth": "single",
            "queries": [{"need_kind": "event", "need": "找到相关历史事件证据",
                     "semantic": "当初的约定", "keywords": [],
                     "time_hint": "那天", "speaker": None}]}
    groups = judge.plan_groups({"text": text}, plan)
    assert not groups[0].constraints["dates"]
