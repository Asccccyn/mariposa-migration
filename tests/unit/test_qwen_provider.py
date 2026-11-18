"""Qwen3-Embedding-4B provider 接入回归（2026-09-30 授权部署）。

真实模型验证以隔离根冒烟记录为准（加载 1.1s / 热编码 0.06s /
2560 维 / 近义干扰 margin 对比）；本组测试用注入向量验证接线
与隔离语义，不在测试进程加载 2.5GB 权重。
"""
from __future__ import annotations

import pytest

from mariposa import db
from mariposa.capabilities import registry
from mariposa.identity import service as identity
from mariposa.memory import service as memory
from mariposa.retrieval import semantic
from tests.conftest import reset_all


@pytest.fixture()
def actors():
    reset_all()
    semantic._provider = None
    yield {
        "jiaming": identity.Principal("jiaming", "char", "agent",
                                      "claude_chat", "bj"),
    }
    semantic._provider = None


def hold(principal, text, date):
    return memory.hold(principal, text=text, memory_date=date,
                       date_confidence="exact", original_title="qwen",
                       categories=["daily"],
                       creation_mode="contemporaneous",
                       raw_pending=False)


def _fake_qwen(monkeypatch, hit_word):
    """注入确定性向量：含命中词的文本与查询同向。"""
    import numpy as np
    from mariposa.retrieval import qwen_embed

    def fake_embed(texts):
        return [np.asarray(
            [1.0, 0.0] + [0.0] * 2558
            if hit_word in t.replace(" ", "") else
            [0.0, 1.0] + [0.0] * 2558, dtype=np.float32)
            for t in texts]

    def fake_query(q):
        import numpy as np
        return np.asarray([1.0, 0.0] + [0.0] * 2558, dtype=np.float32)

    monkeypatch.setattr(qwen_embed, "embed", fake_embed)
    monkeypatch.setattr(qwen_embed, "embed_query", fake_query)
    # 单元测试的 fake 世界里：就绪探测同样指向 fake（真加载不可用）
    monkeypatch.setattr(qwen_embed, "status", lambda: "ready")
    monkeypatch.setattr(qwen_embed, "is_resident", lambda: True)


class TestQwenProviderWiring:
    def test_qwen3e4b_in_local_whitelist(self):
        assert "qwen3e4b" in semantic.LOCAL_PROVIDERS

    def test_qwen_threshold_independent(self, monkeypatch):
        """SOL_R31：Qwen 是唯一模型——阈值恒取 QWEN_COSINE_THRESHOLD
        （BGE 分支已退役，provider 值不再改变阈值）。"""
        monkeypatch.setattr(semantic, "QWEN_COSINE_THRESHOLD", 0.35,
                            raising=False)
        from mariposa import config as cfg
        monkeypatch.setattr(cfg, "SEMANTIC_PROVIDER", "qwen3e4b")
        assert semantic._active_threshold() == 0.35
        monkeypatch.setattr(cfg, "SEMANTIC_PROVIDER", "")
        assert semantic._active_threshold() == 0.35

    def test_qwen_full_chain_recall(self, actors, monkeypatch):
        from mariposa import config as cfg
        monkeypatch.setattr(cfg, "SEMANTIC_PROVIDER", "qwen3e4b")
        _fake_qwen(monkeypatch, "灯塔")
        out = hold(actors["jiaming"], "去看了海角的旧灯塔",
                  "2026-09-10")
        hold(actors["jiaming"], "在书房整理旧信件", "2026-09-11")
        r = registry.invoke(actors["jiaming"], "memory.recall.start",
                            { "operation_id": "op-auto-test_q-1","query_plan": {
                                "original_request": "找灯塔",
                                "channels": ["event"],
                                "semantic_query": "那座海角的白色灯塔",
                                "lexical_terms": ["qqqxyz"]}}, None)
        cands = r["data"]["candidates"]
        assert any(c.get("memory_id") == out["memory_id"] for c in cands)
        with db.formal() as conn:
            row = conn.execute(
                "SELECT model, dim FROM memory_embeddings WHERE"
                " memory_id=? AND model LIKE 'Qwen/%'",
                (out["memory_id"],)).fetchone()
        assert row is not None and row["dim"] == 2560

    def test_model_identity_switch_invalidates_vectors(self, actors,
                                                       monkeypatch):
        """换代 = 换向量身份：model key 绑定模型名/generation，旧向量
        不命中、按新身份重嵌（S07 generation；SOL_R31 后唯一模型内换代
        依同机制，BGE 分支已退役）。"""
        from mariposa import config as cfg
        from mariposa.retrieval import qwen_embed
        monkeypatch.setattr(cfg, "SEMANTIC_PROVIDER", "qwen3e4b")
        _fake_qwen(monkeypatch, "灯塔")
        out = hold(actors["jiaming"], "灯塔正文", "2026-09-10")
        with db.formal() as conn:
            row = conn.execute(
                "SELECT model FROM memory_embeddings WHERE memory_id=?",
                (out["memory_id"],)).fetchone()
        assert row is not None and row["model"].startswith("Qwen/")
        # 模型身份换代：改名后同对象按新 model key 重嵌，旧键向量不命中
        monkeypatch.setattr(semantic, "QWEN_MODEL_NAME",
                            "Qwen/Qwen3-Embedding-4B-8bit-DWQ")
        semantic._provider = None
        with db.formal() as conn:
            semantic.reindex(conn, out["memory_id"])
            rows = {x["model"] for x in conn.execute(
                "SELECT model FROM memory_embeddings WHERE memory_id=?",
                (out["memory_id"],))}
        assert any("8bit" in m for m in rows), "按新身份重嵌"
