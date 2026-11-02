# 执行包 GLM_EXECUTION_VOICE_RECALL_20261102 P4 §8.6/§8.8：
# 交付后明确否定 → 会话内结构性 reject → 同一 session 以
# EXPLICIT_REJECT_AFTER_DELIVERY 进入原文第二轮（Round2）。
# 真实链路（真实 store/状态机/门禁），fake judge 只替外部 LLM 边界。
from __future__ import annotations

import pytest

from mariposa import db
from mariposa.capabilities import registry
from mariposa.errors import Forbidden, NotFound
from mariposa.identity import service as identity
from mariposa.memory import service as memory
from mariposa.recall import store
from tests.conftest import reset_all
from tests.unit.test_closure_wp04_round2 import (
    _grant_source_excerpt, _seed_source, _seed_word, _start,
)


@pytest.fixture()
def actors():
    reset_all()
    return {"jiaming": identity.Principal("jiaming", "char", "agent",
                                          "claude_chat", "bj")}


def _reject(actors, sid, resource_ref, op="op-p4-rej"):
    return registry.invoke(actors["jiaming"], "memory.recall.reject",
                           {"session_id": sid, "resource_ref": resource_ref,
                            "operation_id": op}, None)


def _round2(actors, sid, reason="EXPLICIT_REJECT_AFTER_DELIVERY",
            op="op-p4-r2"):
    return registry.invoke(actors["jiaming"], "memory.recall.round2",
                           {"session_id": sid, "reason": reason,
                            "operation_id": op}, None)


def _delivered_resource_refs(sid) -> list[str]:
    from mariposa.recall import store as _st
    return [c["resource_ref"] for c in _st.list_candidates(sid)]


class TestRejectRound2:
    def test_reject_delivered_then_round2_raw(self, actors, monkeypatch):
        """核心验收（§8.8）：首轮交付候选 → 否定其中一条（真实否定记录）→
        同 session round2(EXPLICIT_REJECT_AFTER_DELIVERY) 过门禁并交付原文。"""
        old = _grant_source_excerpt(monkeypatch)
        try:
            _seed_word(actors["jiaming"], "复述：崧蓝染色的傍晚")
            r1 = _start(actors)
            sid = r1["data"]["recall_session_id"]
            delivered = _delivered_resource_refs(sid)
            assert delivered, "首轮应交付候选"
            _seed_source()
            rej = _reject(actors, sid, delivered[0])
            assert rej["data"]["rejected"]["scope"] == "session_local"
            # M 库中真实存在否定记录，且与已交付引用关联（§8.8 验证点）
            with db.recall_runtime() as conn:
                rejected = store.rejected_resource_refs(sid)
            assert delivered[0] in rejected
            r2 = _round2(actors, sid)
            packet = r2["data"]
            assert packet["round"] == 2
            assert packet["candidates"], "否定后同任务原文第二轮应交付原文"
            assert all(c["channel"] == "raw" for c in packet["candidates"])
        finally:
            from mariposa import config as cfg
            cfg.RECALL_JUDGE_PROVIDER = old

    def test_reject_reason_requires_real_reject_record(self, actors,
                                                       monkeypatch):
        """未做否定的会话不得以 EXPLICIT_REJECT_AFTER_DELIVERY 过门
        （事实支撑核验：rejected∩delivered 必须非空）。"""
        old = _grant_source_excerpt(monkeypatch)
        try:
            _seed_word(actors["jiaming"], "复述：崧蓝染色的傍晚")
            r1 = _start(actors, op="op-p4-s2")
            sid = r1["data"]["recall_session_id"]
            _seed_source()
            with pytest.raises(Forbidden) as ei:
                _round2(actors, sid, op="op-p4-r2b")
            assert ei.value.code == "ROUND2_GATE_DENIED"
        finally:
            from mariposa import config as cfg
            cfg.RECALL_JUDGE_PROVIDER = old

    def test_reject_unknown_resource_not_found(self, actors, monkeypatch):
        """引用缺失时如实失败，不猜测、不否定整组候选（§8.3）。"""
        old = _grant_source_excerpt(monkeypatch)
        try:
            _seed_word(actors["jiaming"], "复述：崧蓝染色的傍晚")
            r1 = _start(actors, op="op-p4-s3")
            sid = r1["data"]["recall_session_id"]
            with pytest.raises(NotFound):
                _reject(actors, sid, "memory:does-not-exist",
                        op="op-p4-rej3")
        finally:
            from mariposa import config as cfg
            cfg.RECALL_JUDGE_PROVIDER = old
