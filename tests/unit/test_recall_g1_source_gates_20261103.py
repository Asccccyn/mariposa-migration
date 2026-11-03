"""G1-F04/F05（裁定 2026-11-03）：来源资格门覆盖全部检索通道。

- F04：主动 recall 的 words 词法/Dense 与 event Dense 消费
  excluded_source_ids（此前只有 event 词法与 raw）。
- F05：自动 event 派生桶过滤按 memory_source_bindings 真实判定
  （旧实现查 evidence 里的 source_msg: 引用，真实 event 候选只带
  memory: 证据——过滤从未生效）。
"""
from __future__ import annotations

import pytest

from mariposa import db
from mariposa.recall import store
from mariposa.surfacing.candidates import echo_derived_entry
from tests.conftest import reset_all


@pytest.fixture()
def actors():
    from mariposa.identity import service as identity
    reset_all()
    return {"jiaming": identity.Principal("jiaming", "char", "agent",
                                          "claude_chat", "bj")}


def _seed_source(conv, rows):
    """rows=[(tag, sender, text)]——走正式 importer，返回按序 sm id。"""
    import json as _json
    import pathlib as _pl
    import tempfile as _tf
    from mariposa.source import importer
    tmp = _pl.Path(_tf.mkdtemp())
    f = tmp / f"{conv}.json"
    f.write_text(_json.dumps([{
        "uuid": conv,
        "chat_messages": [{
            "uuid": f"{tag}", "sender": sender,
            "created_at": "2026-09-01T10:00:00.000Z",
            "content": [{"type": "text", "text": text}]}
            for tag, sender, text in rows]}], ensure_ascii=False),
        encoding="utf-8")
    importer.import_file("jiaming", str(f))
    with db.formal() as conn:
        ids = conn.execute(
            "SELECT id FROM source_messages WHERE provider_conversation_id=?"
            " ORDER BY sequence", (conv,)).fetchall()
    return [r["id"] for r in ids]


def _hold_word(principal, text, source_ref=None, categories=None):
    from mariposa.memory import service as memory
    return memory.hold(
        principal, text="事件正文-" + text[:6], memory_date="2026-09-01",
        date_confidence="exact", original_title="g1",
        categories=categories or ["daily"],
        creation_mode="contemporaneous",
        our_words=[{"speaker": "qiaosheng", "text": text,
                    **({"source_ref": source_ref} if source_ref else {})}])


def test_f05_echo_derived_entry_uses_real_bindings(actors):
    sm_echo, sm_old = _seed_source("conv-f05", [
        ("m0", "human", "当前消息的回声原话紫鸢尾"),
        ("m1", "human", "真实旧原话绿萼梅"),
    ])
    echo_mem = _hold_word(actors["jiaming"], "当前消息的回声原话紫鸢尾",
                          source_ref=f"source_msg:{sm_echo}")
    old_mem = _hold_word(actors["jiaming"], "真实旧原话绿萼梅",
                         source_ref=f"source_msg:{sm_old}")
    _bind(echo_mem["memory_id"], sm_echo, sm_echo)
    _bind(old_mem["memory_id"], sm_old, sm_old)
    with db.formal() as conn:
        # 真实 event 候选形状：只有 memory: 证据（attach_event_evidence）
        entry_echo = {"memory_id": echo_mem["memory_id"],
                      "evidence": [{"evidence_kind": "authored_event",
                                    "source_ref": f"memory:{echo_mem['memory_id']}"}]}
        entry_old = {"memory_id": old_mem["memory_id"],
                     "evidence": [{"evidence_kind": "authored_event",
                                   "source_ref": f"memory:{old_mem['memory_id']}"}]}
        assert echo_derived_entry(conn, entry_echo, [sm_echo]) is True, \
            "F05：全排除绑定的派生桶现在能被识别（不再永远 False）"
        assert echo_derived_entry(conn, entry_old, [sm_echo]) is False, \
            "旧来源绑定不是派生"
        assert echo_derived_entry(conn, {"memory_id": None}, [sm_echo]) is False


def _bind(memory_id, start, end):
    with db.formal() as conn:
        conv = conn.execute(
            "SELECT conversation_id FROM source_messages WHERE id=?",
            (start,)).fetchone()["conversation_id"]
        conn.execute(
            "INSERT INTO memory_source_bindings(binding_id, memory_id,"
            " conversation_id, start_message_id, end_message_id,"
            " created_by, created_at) VALUES(?,?,?,?,?,?,?)",
            (f"b-{memory_id[:10]}", memory_id, conv, start, end,
             "test", "2026-11-03T00:00:00Z"))


def test_f04_words_lexical_filters_excluded_source(actors, monkeypatch):
    from mariposa.capabilities import registry
    from mariposa import config as cfg
    from mariposa.retrieval.judges import factory as judge_factory
    from mariposa.retrieval.judges import base as jb
    from mariposa.retrieval.judges import typesafe_jev

    [sm_cur] = _seed_source("conv-f04", [("m0", "human", "当前消息")])
    _hold_word(actors["jiaming"], "派生引语不该出现雪松影",
               source_ref=f"source_msg:{sm_cur}")
    _hold_word(actors["jiaming"], "真实旧话木樨香满院")

    class Granted(typesafe_jev.TypeSafeJevJudge):
        name = "f4_granted"
        _api_key = "test-key"

        def __init__(self):
            super().__init__()
            self._data_profile = frozenset(
                {"event_excerpt", "word_excerpt", "source_excerpt"})
            self._disabled_reason = None

        def judge(self, plan, candidates, ctx):
            return jb.JudgeBatchResult(
                items=[jb.JudgeItem(
                    candidate_ref=c["resource_ref"],
                    candidate_version=str(c.get("content_version") or ""),
                    relevance_signal=0.8, evaluation_status="evaluated",
                    model_id=self.name, prompt_version="t")
                    for c in candidates],
                provider_status="evaluated", degraded_reason=None,
                cache_hits=0, cache_misses=len(candidates), request_count=1)

    judge_factory.register_for_tests("f4_granted", Granted())
    monkeypatch.setattr(cfg, "RECALL_JUDGE_PROVIDER", "f4_granted")

    r = registry.invoke(actors["jiaming"], "memory.recall.start",
                        {"query_plan": {
                            "original_request": "找木樨与雪松的话",
                            "channels": ["words"],
                            "lexical_terms": ["木樨", "雪松"],
                            "evidence_requirement": "verbatim_required",
                            "excluded_source_ids": [sm_cur]},
                         "operation_id": "op-f4-s"}, None)
    assert r["data"]["recall_session_id"]
    refs = [c["resource_ref"] for c in store.list_candidates(
        r["data"]["recall_session_id"])]
    texts = " ".join(refs)
    # 派生引语（source_ref 落在排除集）不进 words 池；旧话保留
    with db.recall_runtime() as conn:
        rows = conn.execute(
            "SELECT resource_ref FROM recall_candidates WHERE session_id=?"
            " AND channel='words'", (r["data"]["recall_session_id"],)
        ).fetchall()
    word_refs = [x["resource_ref"] for x in rows]
    assert word_refs, "words 通道应有命中"
    # 用 our_word 身份反查文本，验证派生词不在、旧词在
    from mariposa.memory import service as memory_svc
    excluded_seen, kept_seen = False, False
    for ref in word_refs:
        wid = ref.split("our_word:", 1)[1]
        with db.formal() as conn:
            row = conn.execute(
                "SELECT w.text, w.source_ref FROM memory_our_words w"
                " WHERE w.word_id=?", (wid,)).fetchone()
        if row and row["source_ref"] and sm_cur in row["source_ref"]:
            excluded_seen = True
        if row and "木樨" in (row["text"] or ""):
            kept_seen = True
    assert not excluded_seen, "F04：排除集内的派生引语不得经 words 通道入围"
    assert kept_seen, "旧来源词条正常保留"
