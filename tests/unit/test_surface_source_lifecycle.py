"""正常入口取证：来源修订、真正续读、补查故障及同轮判断复用。"""
import json
import sqlite3

import pytest

from mariposa import config, db, schema
from mariposa.errors import Forbidden
from mariposa.source import ingest
from mariposa.surfacing import judge, store
from mariposa.recall import pipeline
from mariposa.retrieval import semantic
from tests.unit.test_surface_v5_purpose import (
    actors, _policy_on, _hold, _seed_source, _invoke, _prepare_args,
    _validate, _check, PurposeTransport)
from tests.unit.test_source_ingest import env as archive_actor, _msg, _req

PLAN = {"purpose": "核对月亮的原话和上下文", "route": "words", "breadth": "single",
        "queries": [{"need_kind": "words", "need": "找到可追溯的原话",
                     "semantic": "月亮原话", "keywords": ["月亮"],
                     "time_hint": None, "speaker": "jiaming"}]}
TEXT = "想看月亮那句原话"


def test_legal_source_revision_blocks_late_delivery_and_seen_ref(actors, monkeypatch):
    _policy_on(monkeypatch)
    monkeypatch.setattr(config, "RECALL_RAW_FALLBACK_ENABLED", True)
    worker = archive_actor.__wrapped__(actors)
    ingest.ingest(worker, _req("r1", [_msg("mid", 1, "月亮原话：周末我会来。", sender="assistant")]))
    transport = PurposeTransport()
    judge.set_transport_for_tests(transport)
    prepared = _invoke(actors, "memory.surfacing.prepare", _prepare_args(TEXT, PLAN, "before-edit"))["data"]
    delivered = _validate(actors, prepared["candidate_snapshot_ref"], TEXT, "before-edit-v")
    assert delivered["status"] == "ready"
    assert len(transport.calls) == 1, "同一目标/用途/证据已经判断，不重复delivery JEV"
    ref = delivered["items"][0]["detail_ref"]
    assert delivered["items"][0]["event_id"] is None
    ingest.ingest(worker, _req("r2", [_msg("mid", 1, "这是故事台词，不能当现实承诺。", rev=2, prev_rev=1, sender="assistant")]))
    late = _validate(actors, prepared["candidate_snapshot_ref"], TEXT, "after-edit-v")
    assert late["status"] == "rejected" and late["reason_code"] == "SURFACE_VERSION_STALE"
    with pytest.raises(Forbidden) as err:
        _invoke(actors, "memory.detail.read", {"detail_ref": ref, "view": "model"})
    assert err.value.code == "DETAIL_SNAPSHOT_STALE"


def test_source_reader_pages_all_context_and_preserves_budget(actors, monkeypatch):
    _policy_on(monkeypatch)
    monkeypatch.setattr(config, "RECALL_RAW_FALLBACK_ENABLED", True)
    worker = archive_actor.__wrapped__(actors)
    long_text = "完整故事内容。" * 4000
    messages = [_msg("center", 1, "月亮原话：我在念故事。", sender="assistant")]
    messages += [_msg(f"n{i}", i, long_text if i == 7 else f"合成后文{i}", sender="assistant") for i in range(2, 13)]
    receipt = ingest.ingest(worker, _req("source-pages", messages))
    expected = {m["source_message_id"]: source["text"] for m, source in zip(receipt["messages"], messages)}
    judge.set_transport_for_tests(PurposeTransport())
    prepared = _invoke(actors, "memory.surfacing.prepare", _prepare_args(TEXT, PLAN))["data"]
    delivered = _validate(actors, prepared["candidate_snapshot_ref"], TEXT)
    ref = delivered["items"][0]["detail_ref"]
    cursor = None
    read = {}
    pages = 0
    while True:
        result = _invoke(actors, "memory.detail.read", {"detail_ref": ref, "view": "model", **({"cursor": cursor} if cursor else {})})
        data = result["data"]
        assert data["kind"] == "source" and "memory_id" not in data
        if len(data["source"]) > 1:
            assert len(json.dumps(result, ensure_ascii=False).encode()) <= config.SURFACE_DETAIL_PAGE_BYTES
        for message in data.get("source", []):
            assert message["message_id"] not in read
            read[message["message_id"]] = message["text"]
        pages += 1
        cursor = data.get("next_cursor")
        if not cursor:
            break
        assert pages < 30
    assert read == expected
    assert pages > 3


def test_needed_later_correction_reaches_judgment_and_reader(actors, monkeypatch):
    _policy_on(monkeypatch)
    monkeypatch.setattr(config, "RECALL_RAW_FALLBACK_ENABLED", True)
    _seed_source("correction", [("a", "assistant", 1, "我就是你的月亮。"),
                                ("b", "assistant", 2, "我再解释一下。"),
                                ("c", "assistant", 3, "这是故事台词，不是我的现实承诺。")])
    transport = PurposeTransport()
    judge.set_transport_for_tests(transport)
    p = _invoke(actors, "memory.surfacing.prepare", _prepare_args(TEXT, PLAN))["data"]
    assert "不是我的现实承诺" in json.dumps(transport.calls, ensure_ascii=False)
    v = _validate(actors, p["candidate_snapshot_ref"], TEXT)
    data = _invoke(actors, "memory.detail.read", {"detail_ref": v["items"][0]["detail_ref"], "view": "model"})["data"]
    assert any("不是我的现实承诺" in r["text"] for r in data["source"])


def test_post_rejection_source_failure_is_not_empty(actors, monkeypatch):
    _policy_on(monkeypatch)
    monkeypatch.setattr(config, "RECALL_RAW_FALLBACK_ENABLED", True)
    _hold(actors, 0, our_words=[{"speaker": "jiaming", "text": "月亮很圆"}])
    judge.set_transport_for_tests(PurposeTransport(.01, .01))
    def unavailable(*args, **kwargs):
        raise RuntimeError("synthetic source service unavailable")
    monkeypatch.setattr(pipeline, "raw_deep_search", unavailable)
    result = _invoke(actors, "memory.surfacing.prepare", _prepare_args(TEXT, PLAN))["data"]
    assert result["status"] == "blocked"
    assert result["reason_code"] == "SURFACE_UNKNOWN_OUTCOME"
    assert result["coverage"]["quote_supplement"]["ev_1"] == {"stage": "incomplete", "reason": "provider_error"}


def test_same_source_expanded_body_can_be_judged(actors, monkeypatch):
    _policy_on(monkeypatch)
    monkeypatch.setattr(config, "RECALL_RAW_FALLBACK_ENABLED", True)
    full = "月亮很亮。周末我会陪你画完花园草图。"
    _seed_source("expanded", [("expanded-msg", "assistant", 1, full)])
    _hold(actors, 0, our_words=[{"speaker": "jiaming", "text": "月亮很亮。", "source_ref": "source_msg:expanded-msg"}])
    seen = []
    def transport(payload):
        text = payload["state"]["candidates"][0]["text"]
        seen.append(text)
        return {"model": "fake", "answers": {key: {"noul": .1 if key.endswith("same_occurrence") else .95 if text == full else .01} for key in payload["questions"]}}
    judge.set_transport_for_tests(transport)
    result = _invoke(actors, "memory.surfacing.prepare", _prepare_args(TEXT, PLAN))["data"]
    assert seen == ["月亮很亮。", full]
    assert result["status"] == "prepared"


def test_rrf_uses_both_actual_candidate_families(actors, monkeypatch):
    _policy_on(monkeypatch)
    _hold(actors, 0, text="海边海边海边散步")
    b = _hold(actors, 1, text="仅向量能找到的旅行")
    c = _hold(actors, 2, text="我们一起去海边")
    monkeypatch.setattr(config, "SEMANTIC_PROVIDER", "qwen3e4b")
    monkeypatch.setattr(config, "SURFACE_JUDGE_POOL_CAP", 1)
    monkeypatch.setattr(semantic, "dense_ready", lambda: True)
    queries = []
    def embedding_boundary(conn, query, k, **kwargs):
        queries.append(query)
        return [{"memory_id": row["memory_id"], "score": score, "content_version": "1", "whitelist_body": text} for row, score, text in [(b, .99, "仅向量能找到的旅行"), (c, .9, "我们一起去海边")]]
    monkeypatch.setattr(semantic, "semantic_search", embedding_boundary)
    judge.set_transport_for_tests(PurposeTransport())
    plan = {"purpose": "海边旅行", "route": "event", "breadth": "single", "queries": [{"need_kind": "event", "need": "找到相关历史事件证据", "semantic": "共同海边散步", "keywords": ["海边"]}]}
    result = _invoke(actors, "memory.surfacing.prepare", _prepare_args("想起一起旅行", plan))["data"]
    assert queries == ["共同海边散步"]
    snap = store.load_surface_run(result["candidate_snapshot_ref"])
    assert snap["snapshot"]["winners"][0]["memory_id"] == c["memory_id"]


def test_relative_hint_uses_utterance_time_and_stays_soft_if_ambiguous():
    source = {"text": "那句话的原文呢？", "occurred_at": "2026-11-03T00:00:00Z"}
    prior = {"role": "owner", "text": "昨天说过的那句话", "occurred_at": "2026-10-31T23:30:00Z"}
    plan = {**PLAN, "queries": [{**PLAN["queries"][0], "time_hint": "昨天"}]}
    groups = judge.plan_groups(source, plan, [prior])
    assert groups[0].constraints["dates"] == [{"year": 2026, "month": 10, "day": 31}]
    assert judge._state(source, [prior], plan, None)["time_basis"]["at"] == prior["occurred_at"]
    assert judge.plan_groups(source, plan, [prior, dict(prior)])[0].constraints["dates"] == []
    assert judge.plan_groups(source, plan, [{**prior, "occurred_at": None}])[0].constraints["dates"] == []


def test_runtime_migration_preserves_existing_detail_rows_and_allows_source():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    schema._apply(conn, schema.RUNTIME_MIGRATIONS[:-1])
    row = ("s1", "ref1", "00001", "1", "{}", "room", "actor", "1", 0, "[]", "{}", 1, "created", "expires")
    conn.execute("INSERT INTO surface_detail_snapshots VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", row)
    schema._apply(conn, schema.RUNTIME_MIGRATIONS)
    assert tuple(conn.execute("SELECT * FROM surface_detail_snapshots WHERE snapshot_id='s1'").fetchone()) == row
    conn.execute("INSERT INTO surface_detail_snapshots VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", ("s2", "ref2", None, *row[3:]))
    assert tuple(conn.execute("SELECT memory_id FROM surface_detail_snapshots WHERE snapshot_id='s2'").fetchone()) == (None,)


def test_source_continuation_rejects_revision_on_not_yet_read_page(actors, monkeypatch):
    _policy_on(monkeypatch)
    monkeypatch.setattr(config, "RECALL_RAW_FALLBACK_ENABLED", True)
    worker = archive_actor.__wrapped__(actors)
    messages = [_msg("center", 1, "月亮原话：我在念故事。", sender="assistant")]
    messages += [_msg(f"n{i}", i, f"原文后续{i}", sender="assistant") for i in range(2, 13)]
    ingest.ingest(worker, _req("pages-r1", messages))
    judge.set_transport_for_tests(PurposeTransport())
    p = _invoke(actors, "memory.surfacing.prepare", _prepare_args(TEXT, PLAN))["data"]
    v = _validate(actors, p["candidate_snapshot_ref"], TEXT)
    ref = v["items"][0]["detail_ref"]
    first = _invoke(actors, "memory.detail.read", {"detail_ref": ref, "view": "model"})["data"]
    cursor = first["next_cursor"]
    assert cursor.endswith(":2:p0")
    ingest.ingest(worker, _req("pages-r2", [_msg("n12", 12, "第二页修订", rev=2, prev_rev=1, sender="assistant")]))
    with pytest.raises(Forbidden) as err:
        _invoke(actors, "memory.detail.read", {"detail_ref": ref, "view": "model", "cursor": cursor})
    assert err.value.code == "DETAIL_SNAPSHOT_STALE"


def test_word_hit_delivers_current_parent_and_all_saved_words_as_one_unit(actors, monkeypatch):
    from mariposa.memory import our_words
    _policy_on(monkeypatch)
    _seed_source("parent-view", [
        ("match", "assistant", 1, "月亮原话。"), ("other", "human", 2, "另外一句。"),
        ("later", "human", 3, "后来补了一句。")])
    saved = _hold(actors, 0, text="完整的事件正文。", our_words=[
        {"speaker":"jiaming", "text":"月亮原话。", "source_ref":"source_msg:match"},
        {"speaker":"qiaosheng", "text":"另外一句。", "source_ref":"source_msg:other"}])
    judge.set_transport_for_tests(PurposeTransport())
    plan = {**PLAN, "breadth":"related", "queries":[*PLAN["queries"], {
        "need_kind":"words", "need":"找另一位说话人的第二句", "semantic":"另外一句",
        "keywords":["另外一句"], "speaker":"qiaosheng", "time_hint":None}]}
    prepared = _invoke(actors, "memory.surfacing.prepare", _prepare_args(TEXT, plan))["data"]
    assert prepared["selected_count"] == 2
    snap = prepared["candidate_snapshot_ref"]
    reply = _validate(actors, snap, TEXT, words_view="memory_with_words")
    item, = reply["items"]
    assert item["kind"] == "words" and item["memory_id"] == saved["memory_id"]
    assert item["matched_memory"] == {"title":"标题0", "mood_tags":[], "text":"完整的事件正文。", "our_words":[
        {"speaker":"jiaming", "text":"月亮原话。"}, {"speaker":"qiaosheng", "text":"另外一句。"}]}
    refs = {r["resource_ref"] for r in item["coverage_ranges"]}
    assert f"memory:{saved['memory_id']}" in refs
    assert len([r for r in refs if r.startswith("our_word:")]) == 2
    assert _check(actors, reply["validation_receipt"])["valid"]
    small = _validate(actors, snap, TEXT, "small-budget", words_view="memory_with_words",
                      delivery_budget_bytes=10)
    assert small["items"] == []
    our_words.append("jiaming", saved["memory_id"], [
        {"speaker":"qiaosheng","text":"后来补了一句。","source_ref":"source_msg:later"}])
    assert not _check(actors, reply["validation_receipt"])["valid"]


def test_raw_context_and_saved_words_use_distinct_delivery_views(actors, monkeypatch):
    _policy_on(monkeypatch)
    quote = "月亮原话：我们周末见。"
    correction = "是说周六，不是周日。"
    worker = archive_actor.__wrapped__(actors)
    archived = ingest.ingest(worker, _req("context-view", [
        _msg("center", 1, quote, sender="assistant"),
        _msg("correction", 2, correction, sender="user",
             pred={"origin_message_id": "center", "revision": 1}),
        _msg("other", 3, "这句与问题无关。", sender="user",
             pred={"origin_message_id": "correction", "revision": 1}),
    ]))["messages"]
    center_ref, correction_ref = ["source_msg:" + message["source_message_id"] for message in archived[:2]]
    parent_text = "完整的事件正文。"
    _hold(actors, 0, text=parent_text, our_words=[
        {"speaker": "jiaming", "text": quote, "source_ref": center_ref}])
    judge.set_transport_for_tests(PurposeTransport(context_parts=[0]))
    raw_query = {**PLAN["queries"][0], "source_mode": "raw_context"}
    saved_query = {**PLAN["queries"][0], "source_mode": "words_only"}
    plan = {**PLAN, "breadth": "related", "queries": [saved_query, raw_query]}
    prepared = _invoke(actors, "memory.surfacing.prepare", _prepare_args(TEXT, plan))["data"]
    snapshot = prepared["candidate_snapshot_ref"]

    delivered = _validate(actors, snapshot, TEXT, words_view="memory_with_words")
    assert delivered["status"] == "ready" and "missing" not in delivered
    saved, raw = delivered["items"]
    assert saved["matched_memory"]["text"] == parent_text
    assert "source_context_parts" not in saved
    assert raw["kind"] == "words" and raw["quote_text"] == quote
    assert raw["raw_context_needs"] == ["ev_2"]
    assert "matched_memory" not in raw
    part, = raw["source_context_parts"]
    assert part["text"] == correction and correction in raw["source_context_text"]
    assert [r["resource_ref"] for r in raw["source_context_ranges"]] == [correction_ref]
    assert center_ref in {r["resource_ref"] for r in raw["coverage_ranges"]}
    assert _check(actors, delivered["validation_receipt"])["accepted_detail_refs"] == [
        saved["detail_ref"], raw["detail_ref"]]

    raw_plan = {**PLAN, "queries": [raw_query]}
    prepared = _invoke(actors, "memory.surfacing.prepare",
                       _prepare_args(TEXT, raw_plan, "raw-only"))["data"]
    short = _validate(actors, prepared["candidate_snapshot_ref"], TEXT, "low-budget",
                      words_view="memory_with_words", delivery_budget_bytes=1)
    assert short["items"] == [] and short["status"] == "ready"
    assert short["missing"] == [{"kind": "raw_context", "status": "incomplete"}]
    assert _check(actors, short["validation_receipt"])["accepted_detail_refs"] == []

    tiny_args = {**_prepare_args(TEXT, raw_plan, "raw-only-small"), "delivery_budget_bytes": 1}
    skipped = _invoke(actors, "memory.surfacing.prepare", tiny_args)["data"]
    assert skipped["status"] == "prepared" and skipped["selected_count"] == 0
    assert skipped["coverage"]["budget_skipped"] == 1
    missing = _validate(actors, skipped["candidate_snapshot_ref"], TEXT, "prepared-with-gap",
                        words_view="memory_with_words", delivery_budget_bytes=1)
    assert missing["items"] == [] and missing["status"] == "ready"
    assert missing["missing"] == [{"kind": "raw_context", "status": "incomplete"}]

    ingest.ingest(worker, _req("context-view-revised", [
        _msg("correction", 2, "改成周日。", sender="user", rev=2, prev_rev=1,
             pred={"origin_message_id": "center", "revision": 1}),
    ]))
    stale = _validate(actors, prepared["candidate_snapshot_ref"], TEXT, "stale-context",
                      words_view="memory_with_words")
    assert stale["items"] == []
    assert stale["missing"] == [{"kind": "raw_context", "status": "incomplete"}]
    assert _check(actors, delivered["validation_receipt"])["accepted_detail_refs"] == [saved["detail_ref"]]


def test_event_hit_carries_saved_scene_and_rechecks_its_display_fields(actors, monkeypatch):
    from mariposa.memory import extras
    _policy_on(monkeypatch)
    saved_text = "我们去海边散步。"
    saved_quote = "合成的当时原话。"
    saved = _hold(actors, 0, text=saved_text, original_title="蓝色信封",
                  mood={"tags":["开心"], "text":"这段心情笔记不进入浮现"},
                  our_words=[{"speaker":"qiaosheng", "text":saved_quote}])
    transport = PurposeTransport()
    judge.set_transport_for_tests(transport)
    query = "一起去海边散步"
    plan = {"purpose":"找海边散步的记忆", "route":"event", "breadth":"single",
            "queries":[{"need_kind":"event", "need":"海边散步的经历",
                        "semantic":query, "keywords":["海边"]}]}
    prep = _invoke(actors, "memory.surfacing.prepare", _prepare_args(query, plan))["data"]
    ref = prep["candidate_snapshot_ref"]
    legacy = _validate(actors, ref, query, "legacy")
    assert "matched_memory" not in legacy["items"][0]
    result = _validate(actors, ref, query, "scene", words_view="memory_with_words")
    item, = result["items"]
    assert item["kind"] == "event" and item["memory_date"] == "2026-07-09"
    assert item["matched_memory"] == {"title":"蓝色信封", "mood_tags":["开心"],
                                      "text":saved_text, "our_words":[
                                          {"speaker":"qiaosheng", "text":saved_quote}]}
    assert {r["resource_ref"].split(":")[0] for r in item["coverage_ranges"]} == {"memory", "our_word"}
    assert _check(actors, result["validation_receipt"])["valid"]
    # The primary model may see the bucket title. The independent judge still
    # receives its approved event evidence without the new display material.
    assert transport.calls
    for call in transport.calls:
        for candidate in call["state"]["candidates"]:
            assert candidate["text"] == saved_text
            assert not ({"title", "original_title", "mood_tags", "our_words"} & candidate.keys())
    assert "这段心情笔记" not in json.dumps(item, ensure_ascii=False)
    extras.update_mood("jiaming", saved["memory_id"], {"tags":["爱"]})
    assert not _check(actors, result["validation_receipt"])["valid"]

    refreshed = _validate(actors, ref, query, "new-mood", words_view="memory_with_words")
    assert refreshed["items"][0]["matched_memory"]["mood_tags"] == ["爱"]
    with db.formal() as conn:
        conn.execute("UPDATE recall_judge_policy SET allowed_data=? WHERE id=1",
                     (json.dumps({"event_excerpt":True, "current_dialogue":True, "structured_metadata":True}),))
    assert _check(actors, refreshed["validation_receipt"])["reason_code"] == "SURFACE_OUTBOUND_NOT_GRANTED"
    event_only = _validate(actors, ref, query, "event-grant", words_view="memory_with_words")
    allowed, = event_only["items"]
    assert allowed["matched_memory"]["text"] == saved_text
    assert allowed["matched_memory"]["our_words"] == []
    assert [r["resource_ref"] for r in allowed["coverage_ranges"]] == [f"memory:{saved['memory_id']}"]
    assert _check(actors, event_only["validation_receipt"])["valid"]


def test_word_grant_does_not_require_raw_context_grant(actors, monkeypatch):
    _policy_on(monkeypatch)
    monkeypatch.setattr(config, "RECALL_RAW_FALLBACK_ENABLED", False)
    _seed_source("word-grant", [("wg", "assistant", 1, "月亮原话。")])
    _hold(actors, 0, our_words=[{"speaker": "jiaming", "text": "月亮原话。", "source_ref": "source_msg:wg"}])
    with db.formal() as conn:
        conn.execute("UPDATE recall_judge_policy SET allowed_data=? WHERE id=1", (json.dumps({"word_excerpt": True, "structured_metadata": True, "current_dialogue": True}),))
    t = PurposeTransport()
    judge.set_transport_for_tests(t)
    p = _invoke(actors, "memory.surfacing.prepare", _prepare_args(TEXT, PLAN))["data"]
    assert p["status"] == "prepared"
    assert len(t.calls) == 1
    view = t.calls[0]["state"]["candidates"][0]
    assert view["text"] == "月亮原话。" and view["speaker"] == "jiaming"
    assert view["context_available"] is False and "context" not in view
    v = _validate(actors, p["candidate_snapshot_ref"], TEXT)
    assert v["status"] == "ready" and not v["items"][0].get("source_context_text")

    restricted = _validate(actors, p["candidate_snapshot_ref"], TEXT, "no-event-grant",
                           words_view="memory_with_words")
    assert restricted["items"] == []
    assert restricted["reason_code"] == "SURFACE_OUTBOUND_NOT_GRANTED"


def test_event_grant_does_not_authorize_word_body(actors, monkeypatch):
    _policy_on(monkeypatch)
    monkeypatch.setattr(config, "RECALL_RAW_FALLBACK_ENABLED", False)
    _hold(actors, 0, our_words=[{"speaker": "jiaming", "text": "月亮原话。"}])
    with db.formal() as conn:
        conn.execute("UPDATE recall_judge_policy SET allowed_data=? WHERE id=1", (json.dumps({"event_excerpt": True, "structured_metadata": True, "current_dialogue": True}),))
    t = PurposeTransport()
    judge.set_transport_for_tests(t)
    p = _invoke(actors, "memory.surfacing.prepare", _prepare_args(TEXT, PLAN))["data"]
    assert p["status"] == "blocked" and len(t.calls) == 0


@pytest.mark.parametrize("stage,limit_name,limit,reason,calls", [
    ("queries", "SURFACE_MAX_RETRIEVAL_QUERIES_PER_JOB", 1, "SURFACE_BUDGET_EXHAUSTED", 0),
    ("source", "SURFACE_MAX_SOURCE_CONTEXT_BYTES", 64, "SURFACE_BODY_TOO_LARGE", 0),
    ("judge", "SURFACE_MAX_JUDGE_REQUEST_BYTES", 64, "SURFACE_BODY_TOO_LARGE", 0),
    ("delivery", "SURFACE_MAX_EVENT_BODY_BYTES", 8, "SURFACE_BODY_TOO_LARGE", 1),
])
def test_capacity_incomplete_is_blocked_not_normal_empty(actors, monkeypatch, stage, limit_name, limit, reason, calls):
    _policy_on(monkeypatch)
    monkeypatch.setattr(config, limit_name, limit)
    _hold(actors, 0, text="我们一起去海边散步的合成记忆。")
    transport = PurposeTransport()
    judge.set_transport_for_tests(transport)
    plan = {"purpose": "寻找海边散步经历", "route": "event", "breadth": "single",
            "queries": [{"need_kind": "event", "need": "找到相关历史事件证据", "semantic": "共同海边散步", "keywords": ["海边"]}],
            }
    if stage == "queries":
        plan["queries"].append({"need_kind": "event", "need": "找到相关历史事件证据", "semantic": "那次共同出游", "keywords": ["散步"]})
    result = _invoke(actors, "memory.surfacing.prepare", _prepare_args("那次一起海边散步的经历", plan, "capacity-" + stage))["data"]
    assert result["status"] == "blocked" and result["reason_code"] == reason
    assert len(transport.calls) == calls
    if stage == "judge":
        assert result["coverage"]["capacity_unjudged"] == 1


def test_word_judgment_capacity_does_not_trigger_raw_fallback(actors, monkeypatch):
    _policy_on(monkeypatch)
    monkeypatch.setattr(config, "RECALL_RAW_FALLBACK_ENABLED", True)
    monkeypatch.setattr(config, "SURFACE_MAX_JUDGE_REQUEST_BYTES", 64)
    _hold(actors, 0, our_words=[{"speaker": "jiaming", "text": "月亮原话。"}])
    transport = PurposeTransport()
    judge.set_transport_for_tests(transport)
    def unexpected_fallback(*args, **kwargs):
        pytest.fail("判断容量不足不等于首轮正常查完，不能扩大raw检索")
    monkeypatch.setattr(pipeline, "raw_deep_search", unexpected_fallback)
    result = _invoke(actors, "memory.surfacing.prepare", _prepare_args(TEXT, PLAN))["data"]
    assert result["status"] == "blocked" and result["reason_code"] == "SURFACE_BODY_TOO_LARGE"
    assert transport.calls == []


def test_previous_source_cursor_walks_adjacent_whole_message_pages(actors, monkeypatch):
    _policy_on(monkeypatch)
    monkeypatch.setattr(config, "RECALL_RAW_FALLBACK_ENABLED", True)
    worker = archive_actor.__wrapped__(actors)
    long_text = "长前文。" * 7000
    messages = [_msg(f"n{i}", i, long_text if i == 1 else "月亮原话：我在念故事。" if i == 11 else f"合成原文{i}", sender="assistant") for i in range(1, 16)]
    receipt = ingest.ingest(worker, _req("backward-pages", messages))
    expected = {m["source_message_id"]: source["text"] for m, source in zip(receipt["messages"], messages)}
    judge.set_transport_for_tests(PurposeTransport())
    p = _invoke(actors, "memory.surfacing.prepare", _prepare_args(TEXT, PLAN))["data"]
    v = _validate(actors, p["candidate_snapshot_ref"], TEXT)
    ref = v["items"][0]["detail_ref"]
    first = _invoke(actors, "memory.detail.read", {"detail_ref": ref, "view": "model"})["data"]
    pages = [first]
    cursor = first["previous_cursor"]
    assert cursor.endswith(":1:last")
    while cursor:
        result = _invoke(actors, "memory.detail.read", {"detail_ref": ref, "view": "model", "cursor": cursor})
        page = result["data"]
        if len(page["source"]) > 1:
            assert len(json.dumps(result, ensure_ascii=False).encode()) <= config.SURFACE_DETAIL_PAGE_BYTES
        pages.insert(0, page)
        cursor = page.get("previous_cursor")
        assert len(pages) < 30
    read = {}
    for page in pages:
        for message in page["source"]:
            assert message["message_id"] not in read
            read[message["message_id"]] = message["text"]
    assert read == expected
    assert len(pages) >= 3


@pytest.mark.parametrize("status", ["no_match", "access_blocked", "incomplete"])
@pytest.mark.parametrize("event_in_window", [False, True])
def test_mixed_delivery_preserves_event_and_quote_status(actors, monkeypatch, status, event_in_window):
    _policy_on(monkeypatch)
    monkeypatch.setattr(config, "RECALL_RAW_FALLBACK_ENABLED", status != "access_blocked")
    if status == "incomplete":
        monkeypatch.setattr(config, "SURFACE_SUPPLEMENT_MIN_BUDGET_MS", 1000000)
    event_text = "我们一起折了纸船"
    event = _hold(actors, 0, text=event_text, original_title="折纸船")
    judge.set_transport_for_tests(PurposeTransport())
    plan = {"purpose": "查纸船事件和鸟巢原话", "route": "mixed", "breadth": "related",
            "queries": [
                {"need_kind": "event", "need": "纸船事件", "semantic": "纸船", "keywords": ["纸船"]},
                {"need_kind": "words", "need": "鸟巢原话", "semantic": "鸟巢",
                 "keywords": ["鸟巢"], "source_mode": "raw_context"}]}
    args = _prepare_args(TEXT, plan)
    if event_in_window:
        args["covered_ranges"] = [{"resource_ref": "memory:" + event["memory_id"],
                                   "content_version": str(event["version"]), "start_char": 0,
                                   "end_char": len(event_text)}]
    p = _invoke(actors, "memory.surfacing.prepare", args)["data"]
    v = _validate(actors, p["candidate_snapshot_ref"], TEXT)
    assert [item["event_text"] for item in v["items"]] == ([] if event_in_window else [event_text])
    assert v["missing"] == [{"kind": "raw_context", "status": status}]
    checked = _check(actors, v["validation_receipt"])
    assert checked["valid"] and checked["accepted_detail_refs"] == [i["detail_ref"] for i in v["items"]]
    if event_in_window:
        wrong_target = _invoke(actors, "memory.surfacing.check", {
            "validation_receipt": v["validation_receipt"], "conversation_scope": "room-1",
            "target_message_id": "m1", "target_revision": 2, "window_id": "w1"})["data"]
        assert not wrong_target["valid"]


def test_different_spans_of_one_published_message_survive_selection(actors, monkeypatch):
    _policy_on(monkeypatch)
    worker = archive_actor.__wrapped__(actors)
    body = "红檐标记靠左。" + "柳叶" * 520 + "紫帆标记靠右。"
    ingest.ingest(worker, _req("span-pair", [_msg("source", 1, body, sender="assistant")]))
    judge.set_transport_for_tests(PurposeTransport())
    plan = {"purpose": "查两处原话", "route": "words", "breadth": "related", "queries": [
        {"need_kind": "words", "need": term, "semantic": term, "keywords": [term], "source_mode": "raw_context"}
        for term in ("红檐标记", "紫帆标记", "红檐标记")]}
    p = _invoke(actors, "memory.surfacing.prepare", _prepare_args(TEXT, plan))["data"]
    items = _validate(actors, p["candidate_snapshot_ref"], TEXT)["items"]
    left, right = [item["coverage_ranges"][0] for item in items]
    assert left["resource_ref"] == right["resource_ref"] and left["content_version"] == right["content_version"]
    assert left["start_char"] == 0 < left["end_char"] < right["start_char"] < right["end_char"] == len(body)
    assert all(body[r["start_char"]:r["end_char"]] in item["quote_text"] for r, item in zip((left, right), items))


def test_raw_context_favors_verified_source_over_high_scoring_unbound_quote(actors, monkeypatch):
    _policy_on(monkeypatch)
    worker = archive_actor.__wrapped__(actors)
    body = "青柠籽当时的原话。"
    ingest.ingest(worker, _req("context-supplement", [_msg("source", 1, body, sender="assistant")]))
    _hold(actors, 0, our_words=[{"speaker": "jiaming", "text": "青柠籽存词。"}])
    def judge_scores(payload):
        candidate = payload["state"]["candidates"][0]
        score = .95 if candidate["text"] == body else .99
        return {"model": "fake", "answers": {key: {"noul": .1 if key.endswith("same_occurrence") else score}
                                              for key in payload["questions"]}}
    judge.set_transport_for_tests(judge_scores)
    plan = {"purpose": "查原始聊天", "route": "words", "breadth": "single", "queries": [
        {"need_kind": "words", "need": "青柠籽原文", "semantic": "青柠籽",
         "keywords": ["青柠籽"], "source_mode": "raw_context"}]}
    p = _invoke(actors, "memory.surfacing.prepare", _prepare_args(TEXT, plan))["data"]
    v = _validate(actors, p["candidate_snapshot_ref"], TEXT)
    assert [(item["kind"], item["quote_text"]) for item in v["items"]] == [("source", body)]
    assert "missing" not in v


@pytest.mark.parametrize("repeated_reply", [False, True])
def test_saved_quote_coverage_is_scoped_to_source_and_speaker(actors, monkeypatch, repeated_reply):
    _policy_on(monkeypatch)
    prefix = "松针纸条收好。"
    center = prefix if repeated_reply else prefix + "新货停靠雨巷石桥。"
    rows = [_msg("center", 1, center, sender="assistant")]
    if repeated_reply:
        rows.append(_msg("answer", 2, prefix, sender="user",
                         pred={"origin_message_id": "center", "revision": 1}))
    archived = ingest.ingest(archive_actor.__wrapped__(actors), _req("archive", rows))["messages"]
    source = "source_msg:" + archived[0]["source_message_id"]
    _hold(actors, 0, our_words=[{"speaker": "jiaming", "text": prefix, "source_ref": source}])
    judge_transport = PurposeTransport(context_parts=[0])
    judge.set_transport_for_tests(judge_transport)
    query = {"need_kind": "words", "need": "纸条原话", "semantic": "松针纸条", "keywords": ["松针纸条"]}
    def prepare(mode, op, covered):
        plan = {"purpose": "取原话", "route": "words", "breadth": "single",
                "queries": [{**query, "source_mode": mode}]}
        return _invoke(actors, "memory.surfacing.prepare",
                       {**_prepare_args(TEXT, plan, op), "covered_ranges": covered})["data"]
    first = prepare("words_only", "saved", [])
    saved, = _validate(actors, first["candidate_snapshot_ref"], TEXT, "v1")["items"]
    assert saved["kind"] == "words" and saved["quote_text"] == prefix
    second = prepare("raw_context", "raw", saved["coverage_ranges"])
    validation = _validate(actors, second["candidate_snapshot_ref"], TEXT, "v2")
    item, = validation["items"]
    if repeated_reply:
        part, = item["source_context_parts"]
        assert part["text"] == prefix and part["coverage_ranges"][0]["resource_ref"] == "source_msg:" + archived[1]["source_message_id"]
        assert part["speaker"] == "用户" and item["speaker"] == "jiaming"
    else:
        assert item["kind"] == "source" and item["quote_text"] == center
        span, = item["coverage_ranges"]
        assert (span["resource_ref"], span["start_char"], span["end_char"]) == (source, 0, len(center))
    before = len(judge_transport.calls)
    covered = item["coverage_ranges"] + item.get("source_context_ranges", [])
    assert prepare("raw_context", "full", covered)["reason_code"] == "SURFACE_ALREADY_COVERED"
    assert len(judge_transport.calls) == before
    monkeypatch.setattr(config, "RECALL_RAW_FALLBACK_ENABLED", False)
    assert not _check(actors, validation["validation_receipt"])["valid"]


def test_budget_skipped_raw_winner_reports_incomplete(actors, monkeypatch):
    _policy_on(monkeypatch)
    _hold(actors, 0, original_title="纸船", text="折纸船")
    ingest.ingest(archive_actor.__wrapped__(actors),
                  _req("source", [_msg("quote", 1, "鸟巢" + "树" * 200, sender="assistant")]))
    # The unbound saved quote cannot satisfy the raw-source need.
    _hold(actors, 1, our_words=[{"speaker": "jiaming", "text": "鸟巢存词"}])
    judge.set_transport_for_tests(PurposeTransport())
    plan = {"purpose": "纸船事件和鸟巢原话", "route": "mixed", "breadth": "related",
            "queries": [{"need_kind": "event", "need": "纸船", "semantic": "纸船", "keywords": ["纸船"]},
                        {"need_kind": "words", "need": "鸟巢原文", "semantic": "鸟巢",
                         "keywords": ["鸟巢"], "source_mode": "raw_context"}]}
    args = {**_prepare_args(TEXT, plan), "delivery_budget_bytes": 720}
    p = _invoke(actors, "memory.surfacing.prepare", args)["data"]
    assert p["coverage"]["budget_skipped"] == 1
    v = _validate(actors, p["candidate_snapshot_ref"], TEXT)
    assert [item["kind"] for item in v["items"]] == ["event"]
    assert v["missing"] == [{"kind": "raw_context", "status": "incomplete"}]
