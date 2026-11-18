"""WP05：words 专项 dense 与三入口一致（S08）。"""
from __future__ import annotations

import pytest

from mariposa import db
from mariposa.capabilities import registry
from mariposa.identity import service as identity
from mariposa.memory import service as memory
from mariposa.recall import service as recall_service, store
from tests.conftest import reset_all


@pytest.fixture()
def actors():
    reset_all()
    return {
        "jiaming": identity.Principal("jiaming", "char", "agent",
                                      "claude_chat", "bj"),
    }




def _fake_qwen_world(monkeypatch, hit_word):
    """SOL_R31：Qwen 唯一——结构测试不加载真实模型，文档/查询/就绪
    探测全部指向确定性 2560 维假向量；向量写入经显式回填（查询路径
    零隐式补嵌）。"""
    import numpy as np
    from mariposa.retrieval import qwen_embed

    def fake(texts):
        return [np.asarray(
            [1.0, 0.0] + [0.0] * 2558
            if hit_word in t.replace(" ", "") else
            [0.0, 1.0] + [0.0] * 2558, dtype=np.float32)
            for t in texts]

    def fake_query(q):
        return np.asarray([1.0, 0.0] + [0.0] * 2558, dtype=np.float32)

    monkeypatch.setattr(qwen_embed, "embed", fake)
    monkeypatch.setattr(qwen_embed, "embed_query", fake_query)
    monkeypatch.setattr(qwen_embed, "status", lambda: "ready")
    monkeypatch.setattr(qwen_embed, "is_resident", lambda: True)


def _backfill_words():
    from mariposa.retrieval import semantic
    with db.formal() as conn:
        return semantic.backfill_missing(conn)


def hold_words(principal, words):
    return memory.hold(principal, text="普通事件正文",
                       memory_date="2026-09-25", date_confidence="exact",
                       original_title="wp05", categories=["daily"],
                       creation_mode="contemporaneous", raw_pending=False,
                       our_words=words)


class TestWordsDense:
    def test_dense_recalls_paraphrased_word(self, actors, monkeypatch):
        """S08：词义近邻召回（fake embedder：语义查询 ↔ 话语改述）。"""
        from mariposa import config as cfg
        monkeypatch.setattr(cfg, "SEMANTIC_PROVIDER", "qwen3e4b")
        _fake_qwen_world(monkeypatch, "海边的风")

        hold_words(actors["jiaming"], [
            {"speaker": "qiaosheng", "text": "海边的风好大啊",
             "expression_kind": "verbatim"}])
        _backfill_words()
        p = recall_service.words_recall(actors["jiaming"], {
            "query": "zzz不命中的词",
            "semantic_query": "海边的风"})
        cands = p["candidates"]
        assert cands, "words dense 应召回语义近邻话语"
        assert any("海边的风" in (c.get("excerpt") or
                                 str(c.get("evidence")))
                   for c in cands)

    def test_dense_separate_space_from_event(self, actors, monkeypatch):
        """S08/#6：word 向量独立空间且 model 身份绑定当前 provider。"""
        from mariposa import config as cfg
        monkeypatch.setattr(cfg, "SEMANTIC_PROVIDER", "qwen3e4b")
        # CB-054：结构测试不加载真实模型——文档/查询/就绪都走假向量
        _fake_qwen_world(monkeypatch, "空间身份")
        # 显式回填建表建向量（查询路径零隐式补嵌）
        hold_words(actors["jiaming"], [
            {"speaker": "qiaosheng", "text": "空间身份测试话语",
             "expression_kind": "verbatim"}])
        _backfill_words()
        with db.formal() as conn:
            models = {r["model"] for r in conn.execute(
                "SELECT DISTINCT model FROM word_embeddings")}
        from mariposa.retrieval.words_semantic import _active_model_key
        want = _active_model_key()
        # 换代隔离：不同 provider 身份的行可共存（generation 隔离设计），
        # 但当前 provider 的行必须存在且身份精确
        assert want in models, \
            f"当前 provider 向量缺失：{models}"
        assert all(m != "words|wordbody-v1" for m in models), \
            "不得存在无模型身份的旧格式行"

    def test_fingerprint_invalidates_on_edit(self, actors, monkeypatch):
        """S18/S08：话语编辑/来源变化 → 旧向量失效重嵌。"""
        from mariposa import config as cfg
        monkeypatch.setattr(cfg, "SEMANTIC_PROVIDER", "qwen3e4b")
        _fake_qwen_world(monkeypatch, "初版话语内容")
        m = hold_words(actors["jiaming"], [
            {"speaker": "jiaming", "text": "初版话语内容",
             "expression_kind": "verbatim"}])
        # 显式回填建立向量，再取基线指纹
        _backfill_words()
        with db.formal() as conn:
            wid = conn.execute(
                "SELECT word_id FROM memory_our_words WHERE memory_id=?",
                (m["memory_id"],)).fetchone()["word_id"]
            fp1 = conn.execute(
                "SELECT word_fingerprint FROM word_embeddings"
                " WHERE word_id=?", (wid,)).fetchone()["word_fingerprint"]
        # 编辑该词条文本 → 词条指纹变化 → 旧向量失效重嵌
        with db.formal() as conn:
            conn.execute(
                "UPDATE memory_our_words SET text='二版话语内容'"
                " WHERE word_id=?", (wid,))
        _backfill_words()
        with db.formal() as conn:
            fp2 = conn.execute(
                "SELECT word_fingerprint FROM word_embeddings"
                " WHERE word_id=?", (wid,)).fetchone()["word_fingerprint"]
        assert fp1 and (fp2 is None or fp2 != fp1), \
            "词身份变化必须令旧向量失效"


class TestUnifiedEntries:
    def test_speaker_filter_applies_to_dense_too(self, actors,
                                                 monkeypatch):
        from mariposa import config as cfg
        monkeypatch.setattr(cfg, "SEMANTIC_PROVIDER", "qwen3e4b")
        _fake_qwen_world(monkeypatch, "晚风")
        hold_words(actors["jiaming"], [
            {"speaker": "jiaming", "text": "晚风说话者甲",
             "expression_kind": "verbatim"},
            {"speaker": "qiaosheng", "text": "晚风说话者乙",
             "expression_kind": "verbatim"}])
        _backfill_words()
        p = recall_service.words_recall(actors["jiaming"], {
            "query": "zzz", "semantic_query": "晚风",
            "explicit_constraints": {"speaker": "qiaosheng"}})
        assert p["candidates"]
        assert all(c.get("speaker") == "qiaosheng"
                   for c in p["candidates"]), \
            "S08：dense 候选同样应用 speaker 条件"
