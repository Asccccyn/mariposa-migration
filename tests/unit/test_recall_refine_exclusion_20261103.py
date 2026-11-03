"""G1-F02（裁定 2026-11-03）：refine 的来源资格排除集继承。

- validate_query_plan：新 plan **键缺席** excluded_source_ids 时继承旧
  plan 的排除集；显式 [] = 明确清空（不继承）。
- 全链：start 带排除 → refine 不带该字段 → 新落库 plan 保留排除；
  显式 [] 才真正清空。
"""
from __future__ import annotations

import pytest

from mariposa.recall import store
from mariposa.recall.models import validate_query_plan


def _plan(**extra):
    base = {"original_request": "我当时的原话", "channels": ["words"],
            "lexical_terms": ["崧蓝"],
            "evidence_requirement": "verbatim_required"}
    base.update(extra)
    return base


def test_absent_key_inherits_old_exclusion():
    old = {"excluded_source_ids": ["sm_a1", "sm_a2"]}
    out = validate_query_plan(_plan(), inherit_excluded_from=old)
    assert out["excluded_source_ids"] == ["sm_a1", "sm_a2"]


def test_explicit_empty_array_means_clear():
    old = {"excluded_source_ids": ["sm_a1"]}
    out = validate_query_plan(_plan(excluded_source_ids=[]),
                              inherit_excluded_from=old)
    assert out["excluded_source_ids"] == []


def test_new_value_wins_no_merge():
    old = {"excluded_source_ids": ["sm_old"]}
    out = validate_query_plan(
        _plan(excluded_source_ids=["source_msg:sm_new"]),
        inherit_excluded_from=old)
    assert out["excluded_source_ids"] == ["sm_new"], \
        "调用方显式给值=替换（形态归一 source_msg:sm_ → sm_），不与旧集合并"


def test_no_inherit_source_keeps_old_behavior():
    out = validate_query_plan(_plan())
    assert out["excluded_source_ids"] == []


@pytest.fixture()
def actors():
    from mariposa.identity import service as identity
    from tests.conftest import reset_all
    reset_all()
    return {"jiaming": identity.Principal("jiaming", "char", "agent",
                                          "claude_chat", "bj")}


@pytest.fixture()
def judge_on(monkeypatch):
    from mariposa.retrieval.judges import factory as judge_factory
    from mariposa.retrieval.judges import base as jb
    from mariposa.retrieval.judges import typesafe_jev
    from mariposa import config as cfg

    class Granted(typesafe_jev.TypeSafeJevJudge):
        name = "f2_granted"
        _api_key = "test-key"

        def __init__(self):
            super().__init__()
            self._data_profile = frozenset(
                {"event_excerpt", "word_excerpt", "source_excerpt"})
            self._disabled_reason = None

        def judge(self, plan, candidates, ctx):
            items = [jb.JudgeItem(
                candidate_ref=c["resource_ref"],
                candidate_version=str(c.get("content_version") or ""),
                relevance_signal=0.8, evaluation_status="evaluated",
                model_id=self.name, prompt_version="t")
                for c in candidates]
            return jb.JudgeBatchResult(
                items=items, provider_status="evaluated",
                degraded_reason=None, cache_hits=0,
                cache_misses=len(candidates), request_count=1)

    judge_factory.register_for_tests("f2_granted", Granted())
    monkeypatch.setattr(cfg, "RECALL_JUDGE_PROVIDER", "f2_granted")


def test_full_refine_keeps_exclusion_end_to_end(actors, judge_on):
    from mariposa.capabilities import registry
    from mariposa.memory import service as memory

    memory.hold(actors["jiaming"], text="崧蓝事件正文",
                memory_date="2026-09-25", date_confidence="exact",
                original_title="f02", categories=["daily"],
                creation_mode="contemporaneous",
                our_words=[{"speaker": "qiaosheng", "text": "崧蓝原话"}])
    r1 = registry.invoke(actors["jiaming"], "memory.recall.start",
                         {"query_plan": _plan(
                             excluded_source_ids=["sm_cur1"]),
                          "operation_id": "op-f2-s"}, None)
    sid = r1["data"]["recall_session_id"]

    # refine 不带该字段：继承，不静默清空
    rr = registry.invoke(actors["jiaming"], "memory.recall.refine", {
        "session_id": sid,
        "query_plan": _plan(lexical_terms=["换词"], request_ref="ref-1"),
        "operation_id": "op-f2-r"}, None)
    assert rr["data"]["recall_session_id"] == sid
    new_plan = store.get_plan(sid)
    assert new_plan["excluded_source_ids"] == ["sm_cur1"], \
        "F02：refine 后排除集仍在（不再被整体替换清空）"

    # 显式 [] 才是明确清空
    rr2 = registry.invoke(actors["jiaming"], "memory.recall.refine", {
        "session_id": sid,
        "query_plan": _plan(lexical_terms=["再换"], request_ref="ref-2",
                            excluded_source_ids=[]),
        "operation_id": "op-f2-r2"}, None)
    assert rr2["data"]["recall_session_id"] == sid
    assert store.get_plan(sid)["excluded_source_ids"] == []
