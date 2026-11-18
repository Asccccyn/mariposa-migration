"""SOL_R31（2026-11-16 包3）合同与选择的最小区分测试。

1. prepare 计划的查询级 need_kind/need 跨字段校验：route 与查询用途矛盾、
   mixed 缺类=SCHEMA_VIOLATION（语义无效记失败，不静默降级）。
2. covered_context 可选下传（E 的本窗口已读最小投影）。
3. R04：原文补查后的重选锁定已满足需要的赢家——同分区高分新候选不能
   推翻已锁定赢家；related 预算裁剪不裁锁定者。
4. JEV 出站 state 携带 needs/already_in_context；need 变化改变缓存身份。
"""
from __future__ import annotations

import pytest

from mariposa.capabilities import input_schemas
from mariposa.errors import Forbidden
from mariposa.surfacing import judge as surface_judge
from mariposa.surfacing import selection as sel
from tests.conftest import reset_all
from tests.unit.test_surface_selection_judge import _asm, _pool_entry
from tests.unit.test_surface_v5_purpose import _policy_on


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    reset_all()
    _policy_on(monkeypatch)
    surface_judge.clear_transport_override()
    yield
    surface_judge.clear_transport_override()


def _args(plan, **kw):
    a = {
        "operation_id": "op-r31", "conversation_scope": "c1",
        "source_input": {"message_id": "m1", "revision": 1, "sequence": 1,
                         "text": "当时的原话是什么", "body_hash": "a" * 64},
        "recent_dialogue": [], "plan": plan,
    }
    a.update(kw)
    return a


def _q(kind, semantic="方向"):
    return {"need_kind": kind, "need": "找到相关证据", "semantic": semantic,
            "keywords": [], "time_hint": None, "speaker": None}


class TestPlanSchemaCrossField:
    def test_valid_event_plan_passes(self):
        input_schemas.validate("memory.surfacing.prepare", _args({
            "purpose": "p", "route": "event", "breadth": "single",
            "queries": [_q("event")]}))

    def test_route_event_with_words_query_rejected(self):
        with pytest.raises(Forbidden) as e:
            input_schemas.validate("memory.surfacing.prepare", _args({
                "purpose": "p", "route": "event", "breadth": "single",
                "queries": [_q("words")]}))
        assert e.value.code == "SCHEMA_VIOLATION"

    def test_route_mixed_requires_both_kinds(self):
        plan_both = {"purpose": "p", "route": "mixed", "breadth": "single",
                     "queries": [_q("event"), _q("words")]}
        input_schemas.validate("memory.surfacing.prepare", _args(plan_both))
        with pytest.raises(Forbidden):
            input_schemas.validate("memory.surfacing.prepare", _args({
                "purpose": "p", "route": "mixed", "breadth": "single",
                "queries": [_q("event"), _q("event", "方向2")]}))

    def test_plan_level_time_hint_retired(self):
        plan = {"purpose": "p", "route": "event", "breadth": "single",
                "queries": [_q("event")], "time_hint": None}
        with pytest.raises(Forbidden) as e:
            input_schemas.validate("memory.surfacing.prepare", _args(plan))
        assert e.value.code == "SCHEMA_VIOLATION"

    def test_covered_context_optional_bounded(self):
        plan = {"purpose": "p", "route": "event", "breadth": "single",
                "queries": [_q("event")]}
        input_schemas.validate("memory.surfacing.prepare",
                               _args(plan, covered_context=["已送达事件：x"]))
        with pytest.raises(Forbidden):
            input_schemas.validate(
                "memory.surfacing.prepare",
                _args(plan, covered_context=["x" * 321]))


class TestLockedWinners:
    def _pools(self):
        winner = _pool_entry("memory:a", text="已满足的事件证据", hypotheses=["q_1"])
        supp = _pool_entry("source:s1", text="补查原文", hypotheses=["q_1"])
        supp["kind"] = "source"
        return winner, supp

    def test_lock_keeps_satisfied_winner_against_higher_rank_supplement(self):
        winner, supp = self._pools()
        groups = [{"event_id": "ev_1", "hypothesis_ids": ["q_1"]}]
        plan = {"purpose": "p", "route": "mixed", "breadth": "single"}
        assessments = [_asm("ev_1", "memory:a", rank=0.5),
                       _asm("ev_1", "source:s1", rank=0.99)]
        # 无锁定：补查高分新候选取代原赢家（全池赛马）
        picked, _ = sel.choose_winners(groups, assessments, [winner, supp], plan)
        assert [w["resource_ref"] for w in picked] == ["source:s1"]
        # R04：锁定已满足赢家——补查候选不再竞争该分区
        picked, _ = sel.choose_winners(groups, assessments, [winner, supp], plan,
                                       locked_refs={("ev_1", "memory:a")})
        assert [w["resource_ref"] for w in picked] == ["memory:a"]

    def test_related_budget_trim_never_drops_locked(self):
        winner, supp = self._pools()
        groups = [{"event_id": "ev_1", "hypothesis_ids": ["q_1"]},
                  {"event_id": "ev_2", "hypothesis_ids": ["q_2"]}]
        supp2 = _pool_entry("memory:b", text="未满足需要的新证据",
                            hypotheses=["q_2"])
        plan = {"purpose": "p", "route": "mixed", "breadth": "related",
                "_related_budget": 1}
        assessments = [_asm("ev_1", "memory:a", rank=0.5),
                       _asm("ev_2", "memory:b", rank=0.99)]
        picked, _ = sel.choose_winners(groups, assessments,
                                       [winner, supp2], plan,
                                       locked_refs={("ev_1", "memory:a")})
        assert {w["resource_ref"] for w in picked} == {"memory:a"}


class TestJudgeStateNeedsAndCovered:
    def test_state_carries_needs_and_covered_context(self):
        calls = []

        def transport(payload):
            calls.append(payload)
            return {"model": "fake",
                    "answers": {k: {"noul": 0.95} for k in payload["questions"]}}

        surface_judge.set_transport_for_tests(transport)
        sj = surface_judge.SurfaceJudge(
            "typesafe_jev",
            surface_judge.surface_policy_snapshot() if hasattr(
                surface_judge, "surface_policy_snapshot") else _pol())
        source = {"message_id": "m", "revision": 1, "text": "那句话原文呢",
                  "body_hash": "a" * 64}
        plan = {"purpose": "找原话", "route": "words", "breadth": "single",
                "queries": [{"need_kind": "words", "need": "找到可追溯的原话",
                             "semantic": "原话方向", "keywords": [],
                             "time_hint": None, "speaker": None}]}
        sj.judge_prepare(source, [], plan, [_pool_entry()],
                         covered_context=["已送达原话（2026-07-09 char）：月亮很圆"])
        state = calls[0]["state"]
        assert state["needs"] == [{"kind": "words", "need": "找到可追溯的原话"}]
        assert state["already_in_context"] == [
            "已送达原话（2026-07-09 char）：月亮很圆"]

    def test_need_changes_context_hash(self):
        source = {"message_id": "m", "revision": 1, "text": "x",
                  "body_hash": "a" * 64}
        plan_a = {"purpose": "p", "route": "event", "breadth": "single",
                  "queries": [{"need_kind": "event", "need": "找到事件",
                               "semantic": "s", "keywords": [],
                               "time_hint": None, "speaker": None}]}
        plan_b = {"purpose": "p", "route": "event", "breadth": "single",
                  "queries": [{"need_kind": "event", "need": "换一个尚缺项",
                               "semantic": "s", "keywords": [],
                               "time_hint": None, "speaker": None}]}
        h_a = surface_judge._context_hash("prepare", source, [], plan=plan_a)
        h_b = surface_judge._context_hash("prepare", source, [], plan=plan_b)
        assert h_a != h_b, "need 变化必须改变判断缓存身份"
        h_c = surface_judge._context_hash("prepare", source, [], plan=plan_a,
                                          covered=["已送达事件：x"])
        assert h_a != h_c, "已读投影变化必须改变判断缓存身份"


def _pol():
    from mariposa.surfacing.models import surface_policy_snapshot
    return surface_policy_snapshot()
