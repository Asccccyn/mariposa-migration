"""R3.1 window coverage through the actual Recall and Surfacing capabilities."""
from mariposa import config
from mariposa.recall import judge_policy
from mariposa.retrieval.coverage import text_version
from mariposa.surfacing import judge
from tests.unit.test_surface_v5_purpose import (
    PurposeTransport, _hold, _invoke, _policy_on, _prepare_args, _rev,
    _seed_source, _validate, actors,
)


def _range(ref, version, start, end):
    return {"resource_ref": ref, "content_version": version,
            "start_char": start, "end_char": end}


def test_recall_fixed_cursor_and_covered_matching_receipt(actors, monkeypatch):
    judge_policy.update_policy("qiaosheng", expected_revision=_rev(), enabled=False)
    for i in range(11):
        text = f"沙滩行走的真正事件第{i}个🪁。"
        _hold(actors, i, text=text, memory_date=f"2026-07-{i + 1:02}")
    query = {"original_request": "沙滩", "lexical_terms": ["沙滩"]}
    packet = _invoke(actors, "memory.recall.start", {
        "request_ref": "coverage-old", "query_plan": query,
    })["data"]
    pages = packet["pagination"]
    next_args = {"result_set_id": pages["result_set_id"], "cursor": pages["next_cursor"]}
    last = _invoke(actors, "memory.recall.page", next_args)["data"]
    last_item = last["candidates"][0]
    known = last_item["evidence"][0]["coverage_ranges"]
    out = _invoke(actors, "memory.recall.page", {**next_args, "covered_ranges": known})["data"]
    receipt = out["candidates"][0]
    assert receipt["already_in_window"] is True
    assert receipt["memory_ref"] == last_item["memory_ref"]
    assert receipt["content_version"] == last_item["content_version"]
    assert "snippet" not in receipt["evidence"][0]
    assert out["pagination"] == last["pagination"]
    first_ranges = [card["evidence"][0]["coverage_ranges"][0]
                    for card in packet["candidates"]]
    new = _invoke(actors, "memory.recall.start", {
        "request_ref": "coverage-new", "query_plan": query,
        "covered_ranges": first_ranges,
    })["data"]
    assert all(c.get("already_in_window") for c in new["candidates"])
    assert new["pagination"]["has_more"] is True
    assert new["search_status"] == packet["search_status"]


def test_surface_covered_words_do_not_expand_raw(actors, monkeypatch):
    _policy_on(monkeypatch)
    monkeypatch.setattr(config, "RECALL_RAW_FALLBACK_ENABLED", True)
    quote = "今晚我们会完成纸风筝。"
    _seed_source("coverage-quote", [("sm-quote", "assistant", 1, quote)])
    _hold(actors, 0, our_words=[{"speaker": "jiaming", "text": quote,
                                "source_ref": "source_msg:sm-quote"}])
    transport = PurposeTransport()
    judge.set_transport_for_tests(transport)
    plan = {"purpose": "核对纸风筝的原话", "route": "words", "breadth": "single",
            "queries": [{"need_kind": "words", "need": "核对原话",
                         "semantic": "纸风筝", "keywords": ["纸风筝"], "speaker": "jiaming"}]}
    args = _prepare_args("当时纸风筝那句原话？", plan, "covered-q")
    args["covered_ranges"] = [_range("source_msg:sm-quote", text_version(quote), 0, len(quote))]
    out = _invoke(actors, "memory.surfacing.prepare", args)["data"]
    assert out["status"] == "empty" and out["reason_code"] == "SURFACE_ALREADY_COVERED"
    assert out["coverage"]["quote_supplement"]["ev_1"]["stage"] == "already_in_window"
    assert out["coverage"]["tiers"]["ev_1"]["raw_probe"]["ran"] is False
    assert not transport.calls


def test_mixed_keeps_event_when_words_source_is_blocked(actors, monkeypatch):
    _policy_on(monkeypatch)
    monkeypatch.setattr(config, "RECALL_RAW_FALLBACK_ENABLED", False)
    _hold(actors, 0, text="那次沙滩散步时，蓝风筝挂在松树上。")
    transport = PurposeTransport()
    judge.set_transport_for_tests(transport)
    plan = {"purpose": "取得事件和另一条原话", "route": "mixed", "breadth": "single",
            "queries": [{"need_kind": "event", "need": "取得沙滩事件",
                         "semantic": "沙滩散步", "keywords": ["沙滩"]},
                        {"need_kind": "words", "need": "查另一条原话",
                         "semantic": "橘色鸟巢", "keywords": ["橘色鸟巢"]}]}
    text = "那次沙滩散步是怎么回事？另找一句橘色鸟巢的原话。"
    out = _invoke(actors, "memory.surfacing.prepare", _prepare_args(text, plan, "partial-mixed"))["data"]
    assert out["status"] == "prepared" and out["selected_count"] == 1
    assert out["coverage"]["quote_supplement"]["ev_2"]["stage"] == "source_access_blocked"
    assert transport.calls[0]["state"]["active_need"]["kind"] == "event"
    delivered = _validate(actors, out["candidate_snapshot_ref"], text)
    assert delivered["status"] == "ready"
    assert delivered["items"][0]["coverage_ranges"][0]["end_char"] == len("那次沙滩散步时，蓝风筝挂在松树上。")


def test_words_context_delivers_only_the_selected_real_neighbor(actors, monkeypatch):
    _policy_on(monkeypatch)
    quote = "那是那句约定。"
    _seed_source("needed-context", [
        ("sm-first", "human", 1, "无关前句"),
        ("sm-middle", "assistant", 2, quote),
        ("sm-last", "assistant", 3, "刚才我在念故事，并没有作出现实承诺。"),
    ])
    _hold(actors, 0, our_words=[{"speaker": "jiaming", "text": quote,
                                "source_ref": "source_msg:sm-middle"}])
    transport = PurposeTransport(context_parts=(1,))
    judge.set_transport_for_tests(transport)
    plan = {"purpose": "理解那句约定是否是现实承诺", "route": "words", "breadth": "single",
            "queries": [{"need_kind": "words", "need": "核对原句和语境",
                         "semantic": "那句约定", "keywords": ["约定"],
                         "speaker": "jiaming", "source_mode": "raw_context"}]}
    text = "那句约定在当时到底是什么意思？"
    args = _prepare_args(text, plan, "with-needed-context")
    args["speaker_names"] = {"owner": "合成甲", "assistant": "合成乙"}
    out = _invoke(actors, "memory.surfacing.prepare", args)["data"]
    delivered = _validate(actors, out["candidate_snapshot_ref"], text)
    item = delivered["items"][0]
    assert item["quote_text"] == quote
    assert "没有作出现实承诺" in item["source_context_text"]
    assert "无关前句" not in item["source_context_text"]
    assert item["source_context_ranges"][0]["resource_ref"] == "source_msg:sm-last"
    assert transport.calls[0]["state"]["speaker"] == "合成甲"


def test_named_latest_uses_real_event_date_before_judge_score(actors, monkeypatch):
    _policy_on(monkeypatch)
    older = _hold(actors, 0, text="第一次小安参加了合唱排练。", memory_date="2026-07-02")
    newer = _hold(actors, 1, text="后来我们聊到小安排练的情况。", memory_date="2026-07-20")
    _hold(actors, 2, text="月底我们整理风筝架。", memory_date="2026-07-30")

    def transport(payload):
        state = payload["state"]
        assert state["active_need"]["person_focus"]["relation"] == "about"
        body = state["candidates"][0]["text"]
        relevance = 0.95 if "第一次" in body else 0.85
        return {"model": "fake", "answers": {key: {"noul": relevance}
                                               for key in payload["questions"]}}

    judge.set_transport_for_tests(transport)
    plan = {"purpose": "找小安最近的相关往事", "route": "event", "breadth": "single",
            "queries": [{"need_kind": "event", "need": "小安最近的相关事件",
                         "semantic": "小安", "keywords": ["小安"],
                         "person_focus": {"names": ["小安"], "order": "latest", "relation": "about"}}]}
    text = "说说关于小安最近的一件事。"
    out = _invoke(actors, "memory.surfacing.prepare", _prepare_args(text, plan, "latest-person"))["data"]
    assert out["status"] == "prepared"
    assert out["coverage"]["tiers"]["ev_1"]["person_latest"]["hits"] == 2
    item = _validate(actors, out["candidate_snapshot_ref"], text)["items"][0]
    assert item["memory_id"] == newer["memory_id"] and item["memory_id"] != older["memory_id"]


def test_active_exact_match_is_already_in_window_without_judge(actors, monkeypatch):
    _policy_on(monkeypatch)
    row = _hold(actors, 0, text="木箱里还留着早上捡来的三枚玻璃珠。")
    body = "木箱里还留着早上捡来的三枚玻璃珠。"
    known = _range(f"memory:{row['memory_id']}", str(row["version"]), 0, len(body))
    packet = _invoke(actors, "memory.recall.start", {
        "request_ref": "exact-active-covered",
        "query_plan": {"original_request": "玻璃珠", "lexical_terms": ["玻璃珠"]},
        "covered_ranges": [known],
    })["data"]
    assert packet["judge_mode"] == "on"
    assert packet["judgement_status"] == "already_in_window"
    assert packet["search_status"] == "FOUND"
    assert packet["candidates"][0]["already_in_window"] is True
    assert packet["judged_count"] == 0
    assert packet["continuation"].get("action") != "round2_raw"
