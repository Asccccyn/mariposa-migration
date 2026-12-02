"""Diary corpus exclusion: real SQLite/hold/recall; no model/network calls."""
from __future__ import annotations

import pytest

from mariposa import config, db, schema
from mariposa.capabilities import registry
from mariposa.errors import Forbidden, NotFound
from mariposa.identity import service as identity
from mariposa.memory import detail, diary, listing, service as memory
from mariposa.recall import revalidation, service as recall
from mariposa.retrieval import field_projection, projection, semantic, words, words_semantic
from mariposa.retrieval import rebuild, search
from mariposa.surfacing import candidates
from mariposa.surfacing import store as surface_store
from mariposa.surfacing.models import SurfaceBlocked
from tests.conftest import reset_all


@pytest.fixture()
def corpus(monkeypatch):
    monkeypatch.setattr(config, "SEMANTIC_PROVIDER", "disabled")
    reset_all()
    actor = identity.Principal("jiaming", "char", "agent", "claude_chat", "bj")
    words = [{"speaker": "qiaosheng", "text": "灯塔映着海风"}]
    data = {
        "diary": diary.create(actor, "海边灯塔", "海边灯塔共同散步", words),
        "sweet": memory.hold(actor, text="海边灯塔共同散步", original_title="海边灯塔",
                             categories=["sweet"], creation_mode="contemporaneous",
                             date_confidence="exact", our_words=words),
    }
    return actor, data


def test_diary_never_enters_event_words_or_date_pools_but_remains_readable(corpus):
    actor, data = corpus
    journal, normal = data["diary"]["memory_id"], data["sweet"]["memory_id"]
    out = recall.start(actor, {"query_plan": {
        "original_request": "灯塔", "lexical_terms": ["灯塔"],
        "channels": ["event", "words"],
    }})
    assert out["candidates"]
    assert {x["memory_id"] for x in out["candidates"]} == {normal}
    word_packet = recall.words_recall(actor, {"query": "灯塔"})
    assert word_packet["candidates"]
    assert {x["memory_id"] for x in word_packet["candidates"]} == {normal}
    with db.formal() as conn:
        assert {x["memory_id"] for x in search.search(conn, "灯塔")["hits"]} == {normal}
        assert not search.recall(conn, filters={"categories": ["diary"]})["hits"]
        year, month, day = map(int, memory.get(conn, journal)["memory_date"].split("-"))
        assert set(candidates.date_set(conn, [{"year": year, "month": month, "day": day}], year)["ids"]) == {normal}
        assert {x["memory_id"] for x in candidates.latest_person_events(conn, ["灯塔"], "h1", 5)["candidates"]} == {normal}
    assert listing.diary_get(journal)["text"] == "海边灯塔共同散步"


def test_projection_rebuild_keeps_diary_and_quotes_out_of_indexes(corpus):
    _, data = corpus
    journal, normal = data["diary"]["memory_id"], data["sweet"]["memory_id"]
    with db.formal() as conn:
        projection.upsert(conn, journal, 1, "full", "灯 塔", whitelist_body="灯 塔")
        assert field_projection.build_for_memory(conn, journal) == 0
        assert words.rebuild_words_index(conn) == 1
        for table in ("retrieval_documents", "search_fts", "field_search_docs", "field_fts", "words_search_docs"):
            assert conn.execute(f"SELECT count(*) FROM {table} WHERE memory_id=?", (journal,)).fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM memory_our_words WHERE memory_id=?", (journal,)).fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM retrieval_documents WHERE memory_id=?", (normal,)).fetchone()[0] == 1
    assert rebuild.rebuild_index()["rebuilt"] == {"full": 1, "forgotten_summary": 0, "removed": 1}
    with db.formal() as conn:
        assert not conn.execute("SELECT 1 FROM retrieval_documents WHERE memory_id=?", (journal,)).fetchone()
        assert conn.execute("SELECT count(*) FROM memory_our_words WHERE memory_id=?", (journal,)).fetchone()[0] == 1


def test_upgrade_removes_legacy_diary_projections_only(corpus):
    _, data = corpus
    journal, normal = data["diary"]["memory_id"], data["sweet"]["memory_id"]
    with db.formal_write() as conn:
        row = dict(conn.execute("SELECT * FROM retrieval_documents WHERE memory_id=?", (normal,)).fetchone())
        row["memory_id"] = journal
        columns = ",".join(row)
        fields = ",".join("?" for _ in row)
        conn.execute(f"INSERT INTO retrieval_documents({columns}) VALUES({fields})", tuple(row.values()))
        conn.execute("DELETE FROM schema_migrations WHERE version=54")
    schema.migrate()
    schema.migrate()
    with db.formal() as conn:
        assert [r[0] for r in conn.execute("SELECT memory_id FROM retrieval_documents")] == [normal]
        assert conn.execute("SELECT count(*) FROM memory_our_words WHERE memory_id=?", (journal,)).fetchone()[0] == 1

def test_legacy_diary_vectors_are_excluded_before_scoring_and_warmup(corpus, monkeypatch):
    import numpy as np
    from mariposa.retrieval import qwen_embed

    _, data = corpus
    journal, normal = data["diary"]["memory_id"], data["sweet"]["memory_id"]
    monkeypatch.setattr(config, "SEMANTIC_PROVIDER", "qwen3e4b")
    monkeypatch.setattr(qwen_embed, "embed_query", lambda query: np.array([1., 0.], dtype=np.float32))
    monkeypatch.setattr(semantic, "dense_ready", lambda: True)
    embedded = []
    monkeypatch.setattr(semantic, "embed", lambda texts: embedded.extend(texts) or [np.array([1., 0.], dtype=np.float32) for _ in texts])
    monkeypatch.setattr(words_semantic, "_embed_texts", lambda texts: embedded.extend(texts) or [np.array([1., 0.], dtype=np.float32) for _ in texts])
    with db.formal() as conn:
        # Historical pre-upgrade indexes can remain until explicit rebuild.
        conn.execute(
            "INSERT INTO retrieval_documents SELECT ?, memory_version_no, projection_kind, search_text,"
            " search_text_hash, projection_revision, policy_version, updated_at, whitelist_body"
            " FROM retrieval_documents WHERE memory_id=?", (journal, normal))
        semantic.ensure_schema(conn)
        words_semantic.ensure_schema(conn)
        vector = np.array([1., 0.], dtype=np.float32).tobytes()
        for mid in (journal, normal):
            row = conn.execute("SELECT search_text_hash FROM retrieval_documents WHERE memory_id=?", (mid,)).fetchone()
            conn.execute("INSERT INTO memory_embeddings VALUES(?,?,?,?,?,?)",
                         (mid, semantic._active_model_key(), 2, row[0], vector, "2026-11-30T00:00:00Z"))
            word = conn.execute("SELECT * FROM memory_our_words WHERE memory_id=?", (mid,)).fetchone()
            conn.execute("INSERT INTO word_embeddings VALUES(?,?,?,?,?,?)",
                         (word["word_id"], words_semantic._active_model_key(),
                          words_semantic._word_fingerprint(word["text"], word["speaker"], word["source_ref"], 1),
                          2, vector, "2026-11-30T00:00:00Z"))
        assert {x["memory_id"] for x in semantic.semantic_search(conn, "灯塔", limit=1)} == {normal}
        assert {x["memory_id"] for x in words_semantic.words_semantic_search(conn, "灯塔", limit=1)["hits"]} == {normal}
        conn.execute("DELETE FROM memory_embeddings")
        conn.execute("DELETE FROM word_embeddings")
        assert semantic.backfill_missing(conn) == {"events_done": 1, "words_done": 1, "provider": "qwen3e4b"}
        assert len(embedded) == 2
        assert not semantic.reindex(conn, journal)
        assert len(embedded) == 2


def test_pre_upgrade_recall_and_surface_receipts_reject_diary(corpus):
    _, data = corpus
    journal = data["diary"]["memory_id"]
    with db.formal() as conn:
        current = memory.get(conn, journal)
        # These are the fields a pre-upgrade event/words packet froze.
        card = {"resource_ref": f"memory:{journal}", "memory_id": journal,
                "content_version": str(current["version"]), "matched_fields": ["event_text"]}
        assert revalidation.revalidate_card(conn, card) == (None, "diary_not_recallable")
        word = conn.execute("SELECT * FROM memory_our_words WHERE memory_id=?", (journal,)).fetchone()
        word_card = {**card, "resource_ref": f"our_word:{word['word_id']}",
                     "matched_fields": ["our_words.text"], "source_binding_version": 0,
                     "evidence": words._word_evidence(word, conn)}
        assert revalidation.revalidate_card(conn, word_card) == (None, "diary_not_recallable")
        with pytest.raises(NotFound):
            candidates.memory_current_state(conn, journal, include_words=True)
        assert candidates.words_current_state(conn, word["word_id"]) is None


@pytest.mark.parametrize("kind", ["event", "word"])
def test_pre_upgrade_detail_ticket_cannot_reopen_diary(corpus, kind):
    actor, data = corpus
    journal = data["diary"]["memory_id"]
    with db.formal() as conn:
        word = conn.execute("SELECT * FROM memory_our_words WHERE memory_id=?", (journal,)).fetchone()
    item = {"kind": kind, "memory_id": journal, "memory_version": "1",
            "word_id": word["word_id"], "source_ref": word["source_ref"],
            "source_binding_version": word["source_binding_version"],
            "detail_ref": "diary-before-upgrade", "domain_versions": {}}
    surface_store.save_validation_receipt(
        "run-before-upgrade", "diary-test", "tm", 1, "w1", "h", [item], 1, "issued", 3600)
    with pytest.raises(SurfaceBlocked) as caught:
        detail.read_page(actor, {"detail_ref": "diary-before-upgrade"})
    assert caught.value.code == "DETAIL_NOT_RECALLABLE"
    assert detail.read_bucket_direct(journal)["memory_id"] == journal
    assert listing.diary_get(journal)["text"] == "海边灯塔共同散步"

def test_delivered_word_receipt_checks_its_current_diary_parent_and_status(corpus):
    actor, data = corpus
    mid = data["sweet"]["memory_id"]

    def call(capability, args):
        return registry.invoke(actor, capability, args, None)["data"]

    room = "diary-compat"
    query = {"original_request": "灯塔", "lexical_terms": ["灯塔"], "channels": ["words", "event"],
             "request_ref": "diary-transition"}
    packet = call("memory.recall.start", {"query_plan": query, "conversation_scope": room})
    refs = {card["resource_ref"]: card["memory_ref"] for card in packet["candidates"]}
    word_ref = next(resource for resource in refs if resource.startswith("our_word:"))
    args = {"detail_ref": refs[word_ref], "conversation_scope": room, "section": "memory", "view": "model"}
    assert call("memory.detail.read", args)["kind"] == "word"
    # v46 allowed recategorization while the delivered receipt was live.
    # Restore that historical state; all session, receipt and reference IDs above
    # were issued by the public recall path and stay exactly as delivered.
    with db.formal() as conn:
        conn.execute("UPDATE memory_categories SET category='diary' WHERE memory_id=?", (mid,))
    with pytest.raises(Forbidden) as blocked:
        call("memory.detail.read", args)
    assert blocked.value.code == "DETAIL_NOT_RECALLABLE"
    status = call("memory.recall.status", {"session_id": packet["recall_session_id"], "conversation_scope": room})
    assert word_ref in status["receipts_revalidated"]["invalid_refs"]
    assert set(refs).issubset(status["receipts_revalidated"]["invalid_refs"])
    assert not call("memory.diary.get", {"memory_id": mid})["pinned"]
