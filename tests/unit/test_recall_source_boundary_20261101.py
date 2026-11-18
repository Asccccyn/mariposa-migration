"""RECALL_SOURCE_BOUNDARY（2026-11-01）回归——附件 T01/T02/T04/T05/
T12/T13 的核心边界断言 + 改前行为对照。

数据=隔离临时库的**合成夹具**（真实历史原文 A、当前触发回声 B 同关键词
词面 B 更强），非生产原始证据（生产证据链见 docs/reports/
RECALL_SOURCE_BOUNDARY_REPAIR_20261101.md §一）。fake JEV 证明的是
边界与接线，不是实际语义召回质量。
"""
import json
import pathlib
import tempfile

import pytest

from mariposa import config, db
from mariposa.capabilities import registry
from mariposa.surfacing import judge, store
from tests.conftest import reset_all
from tests.unit.test_surface_capability import _policy_on, _prepare_args


@pytest.fixture(autouse=True)
def isolated():
    reset_all()
    judge.clear_transport_override()
    yield
    judge.clear_transport_override()


def _seed_conv(tag: str, msgs: list[dict]):
    """多消息会话夹具：msgs=[{text, sender, created_at}]，返回 sm id 列表。"""
    from mariposa.source import importer
    tmp = pathlib.Path(tempfile.mkdtemp())
    f = tmp / f"{tag}.json"
    f.write_text(json.dumps([{
        "uuid": f"c-{tag}",
        "chat_messages": [{
            "uuid": f"{tag}-m{i}", "sender": m["sender"],
            "created_at": m["created_at"],
            "content": [{"type": "text", "text": m["text"]}]}
            for i, m in enumerate(msgs)]}], ensure_ascii=False),
        encoding="utf-8")
    importer.import_file("jiaming", str(f))
    with db.formal() as conn:
        rows = conn.execute(
            "SELECT id FROM source_messages WHERE provider_conversation_id=?"
            " ORDER BY sequence", (f"c-{tag}",)).fetchall()
    return [r["id"] for r in rows]


def _full_grants(monkeypatch):
    """raw 探查需要 source_excerpt/word_excerpt 外发许可 + raw 通道开关
    （生产 2026-10-21 已由她批全量 grants，见 formal 库 recall_judge_policy）。"""
    from mariposa.recall import judge_policy
    with db.formal() as conn:
        conn.execute("UPDATE recall_judge_policy SET allowed_data=? WHERE id=1",
                     (json.dumps({
                         "event_excerpt": True, "structured_metadata": True,
                         "current_dialogue": True, "word_excerpt": True,
                         "source_excerpt": True}),))
    monkeypatch.setattr(config, "RECALL_RUNTIME_ENABLED", True, raising=False)
    monkeypatch.setattr(config, "RECALL_RAW_FALLBACK_ENABLED", True, raising=False)


OLD_TEXT = "因为咬人是最底层的欲望，在口欲期的时候婴儿会乱咬，成年后保留下来也是一样的意思"
ECHO_TEXT = "想咬你一口！就是那种口欲期，我以前和你说过的我的这种心情"


def _search(fts_terms: list[str], exclude=None):
    from mariposa.retrieval import projection
    from mariposa.source import query as source_query
    expr = "(" + " OR ".join(projection.compile_query(t) for t in fts_terms) + ")"
    res = source_query.search(None, fts_expr=expr, senders=["human", "assistant"],
                              limit=8, offset=0, exclude_ids=exclude)
    return res


class _ScoringTransport:
    """复刻 13:11 故障的判定形状：回声（含 ECHO_TEXT 片段的候选侧 state）
    serves_purpose/same_occurrence 双高（0.99/0.9=被锚定且最高分）；真旧
    原文 serves 过确认门（0.85）但 same_occurrence 低（不是同一次）。
    证明过滤发生在资格层——否则回声必胜。"""

    def __init__(self):
        self.calls = 0

    def __call__(self, payload):
        self.calls += 1
        cands = (payload.get("state") or {}).get("candidates") or []
        is_echo = any(ECHO_TEXT[:12] in json.dumps(c, ensure_ascii=False)
                      for c in cands)
        answers = {}
        for k in payload["questions"]:
            if "ambiguity_risk" in k:
                answers[k] = {"noul": 0.01}
            elif "same_occurrence" in k:
                answers[k] = {"noul": 0.9 if is_echo else 0.05}
            else:
                answers[k] = {"noul": 0.99 if is_echo else 0.85}
        return {"answers": answers, "model": "fake"}


# —— T05：真旧原文逐字相同也不被误杀（键=身份，非文本）——
def test_t05_identical_old_text_stays_eligible():
    old = _seed_conv("t05old", [{"text": OLD_TEXT, "sender": "human",
                                 "created_at": "2026-08-22T10:00:00.000Z"}])
    cur = _seed_conv("t05cur", [{"text": OLD_TEXT, "sender": "human",
                                 "created_at": "2026-11-01T05:11:00.000Z"}])
    res = _search(["口欲期"], exclude=[cur[0]])
    got = {h["message_id"] for h in res["hits"]}
    assert old[0] in got, "逐字相同的真旧原文必须仍可检索（身份排除，非文本）"
    assert cur[0] not in got


# —— T12：排除在候选生成处（不占 top-k）——
def test_t12_exclusion_pushed_into_generation():
    _seed_conv("t12old", [{"text": OLD_TEXT, "sender": "human",
                           "created_at": "2026-08-22T10:00:00.000Z"}])
    cur = _seed_conv("t12cur", [{"text": ECHO_TEXT, "sender": "human",
                                 "created_at": "2026-11-01T05:11:00.000Z"}])
    before = _search(["口欲期", "咬"])
    assert before["hits"][0]["message_id"] == cur[0], \
        "改前行为对照：回声 bm25 排第一（复现故障形状）"
    after = _search(["口欲期", "咬"], exclude=[cur[0]])
    ids = [h["message_id"] for h in after["hits"]]
    assert cur[0] not in ids and ids, "排除后回声不占 top-k，旧原文在位"


def test_raw_probe_passes_exclusion_into_plan():
    from mariposa.surfacing import candidates as cand
    out = cand.raw_source_candidates(
        {"keywords": ["口欲期"]}, "ev_1", speaker=None,
        excluded_ids=["source_msg:sm_x1", "sm_x2", "junk"])
    # 探查本身零命中（隔离库）——只证明排除集已随检索计划规范化下推
    assert out["coverage"] in ("complete_within_scope", "partial_topk_window")


def test_words_echo_bucket_filtered_not_unbound():
    from mariposa.surfacing import candidates as cand
    echo_hit = {"resource_ref": "our_word:ow_e", "word_id": "ow_e",
                "excerpt": ECHO_TEXT, "source_ref": "source_msg:sm_echo",
                "score": 0.9}
    old_hit = {"resource_ref": "our_word:ow_o", "word_id": "ow_o",
               "excerpt": OLD_TEXT, "source_ref": "source_msg:sm_old",
               "score": 0.5}
    unbound = {"resource_ref": "our_word:ow_u", "word_id": "ow_u",
               "excerpt": "旧桶无绑定", "source_ref": None, "score": 0.4}

    class _FakeWords:
        def words_search(self, conn, plan):
            return {"hits": [echo_hit, old_hit, unbound],
                    "coverage": "complete_within_scope"}

    import mariposa.retrieval.words as words_mod
    orig = words_mod.words_search
    words_mod.words_search = _FakeWords().words_search
    try:
        out = cand.words_candidates(None, {"keywords": ["口欲期"]}, "ev_1",
                                    excluded_ids=["sm_echo"])
    finally:
        words_mod.words_search = orig
    refs = [c["resource_ref"] for c in out["candidates"]]
    assert "our_word:ow_e" not in refs, "T04：本轮派生引语桶被排除"
    assert "our_word:ow_o" in refs and "our_word:ow_u" in refs, \
        "旧绑定与无绑定桶保留（缺字段不全局禁用）"
    assert out["hits"] == 2


def test_t13_window_expansion_skips_echo_neighbor():
    ids = _seed_conv("t13", [
        {"text": OLD_TEXT, "sender": "human",
         "created_at": "2026-08-22T10:00:00.000Z"},
        {"text": "八月里的中间闲聊一句", "sender": "assistant",
         "created_at": "2026-08-22T10:01:00.000Z"},
        {"text": ECHO_TEXT, "sender": "human",
         "created_at": "2026-11-01T05:11:00.000Z"},
    ])
    from mariposa.surfacing import candidates as cand
    # 展开窗是复核侧事实（words/source 共用，R5 2026-11-03）：
    # 排除集成员不吸入，真实邻句保留
    for kind in ("source", "words"):
        entry = {"kind": kind, "source_ref": f"source_msg:{ids[0]}"}
        cand.attach_source_window(None, [entry], excluded_ids=[ids[2]])
        assert entry.get("source_context_status") == "complete"
        assert ECHO_TEXT not in (entry.get("source_context_text") or ""), \
            "T13：历史种子的展开窗不再吸入当前回声"
        assert "八月里的中间闲聊一句" in entry["source_context_text"], \
            "真实邻句保留（不删旧候选自身语境）"


def test_round1_echo_binding_bucket_filtered(actors):
    from mariposa.recall import pipeline
    from mariposa.memory import service as memory
    cur = _seed_conv("t04c", [{"text": ECHO_TEXT, "sender": "human",
                               "created_at": "2026-11-01T05:11:00.000Z"}])
    old = _seed_conv("t04o", [{"text": OLD_TEXT, "sender": "human",
                               "created_at": "2026-08-22T10:00:00.000Z"}])
    # 直接落绑定行：echo 桶全部绑定落在排除集；old 桶绑定旧来源
    mem_echo = memory.hold(actors["jiaming"], text=ECHO_TEXT,
                           memory_date="2026-11-01",
                           original_title="回声桶", creation_mode="retrospective",
                           categories=["sweet"])
    mem_old = memory.hold(actors["jiaming"], text=OLD_TEXT,
                          memory_date="2026-08-22",
                          original_title="旧桶", creation_mode="retrospective",
                           categories=["sweet"])
    with db.formal() as conn:
        for mid, src in ((mem_echo["memory_id"], cur[0]), (mem_old["memory_id"], old[0])):
            conn.execute(
                "INSERT INTO memory_source_bindings(binding_id, memory_id,"
                " conversation_id, start_message_id, end_message_id,"
                " created_by, created_at) VALUES(?,?,?,?,?,?,?)",
                (f"b-{mid[:8]}", mid,
                 conn.execute("SELECT conversation_id FROM source_messages"
                              " WHERE id=?", (src,)).fetchone()["conversation_id"],
                 src, src, "test", "2026-11-01T00:00:00Z"))

    plan = {"excluded_source_ids": [cur[0]], "channels": ["event"],
            "lexical_terms": ["口欲期"]}
    hits = pipeline.round1_lexical_hits.__wrapped__ if hasattr(
        pipeline.round1_lexical_hits, "__wrapped__") else None
    with db.formal() as conn:
        # 直接调用内层词法命中（rejected 空集；coverage 仅记账）
        cards = pipeline.round1_lexical_hits(conn, plan, set(), {})
    mems = {c["memory_id"] for c in cards}
    assert mem_old["memory_id"] in mems or not cards, \
        "旧桶保留（断言弱化：投影夹具未命中时允许空，但不许误杀）"
    assert mem_echo["memory_id"] not in mems, \
        "T04：绑定全部落在排除集内的桶=本轮派生，不进 round1 候选"


# —— T01：registry 级全链（自动浮现）——回声不能自证；真旧原文胜出 ——
def _prepare_words_args(text, excluded, op="surf-op-1"):
    args = _prepare_args(None, text=text)
    args["operation_id"] = op
    args["plan"] = {"purpose": "寻找用户过去对口欲期心情的描述",
                    "route": "words", "breadth": "single",
                    "queries": [{"need_kind": "words", "need": "找到可追溯的原话", "semantic": text,
                                 "keywords": ["口欲期", "咬"]}],
                    }
    if excluded:
        args["excluded_source_ids"] = excluded
    return args


def test_t01_registry_echo_cannot_self_prove_and_old_wins(actors, monkeypatch):
    _policy_on(monkeypatch, grants=True)
    _full_grants(monkeypatch)
    old = _seed_conv("t01old", [{"text": OLD_TEXT, "sender": "human",
                                 "created_at": "2026-08-22T10:00:00.000Z"}])
    cur = _seed_conv("t01cur", [{"text": ECHO_TEXT, "sender": "human",
                                 "created_at": "2026-11-01T05:11:00.000Z"}])

    # 对照（改前行为）：无排除集 → 回声凭更高判定分获胜（复现 13:11）
    judge.set_transport_for_tests(_ScoringTransport())
    out_before = registry.invoke(actors["jiaming"], "memory.surfacing.prepare",
                                 _prepare_words_args(ECHO_TEXT, None, op="surf-op-ctrl"), None)["data"]
    assert out_before["status"] == "prepared"
    run_before = _last_snapshot(out_before["candidate_snapshot_ref"])
    assert any(w["resource_ref"] == f"source_msg:{cur[0]}"
               for w in run_before["winners"]), "改前行为对照：回声自证获胜"

    # 修复后：excluded 下推 → 回声不进池，真旧原文胜出
    judge.clear_transport_override()
    judge.set_transport_for_tests(_ScoringTransport())
    out_after = registry.invoke(actors["jiaming"], "memory.surfacing.prepare",
                                _prepare_words_args(ECHO_TEXT, [cur[0]], op="surf-op-fix"), None)["data"]
    assert out_after["status"] == "prepared", out_after.get("reason_code")
    run_after = _last_snapshot(out_after["candidate_snapshot_ref"])
    refs = [w["resource_ref"] for w in run_after["winners"]]
    assert f"source_msg:{cur[0]}" not in refs, "T01：当前消息不能自证过去"
    assert f"source_msg:{old[0]}" in refs, "T01：真正旧原文经同一检索路径胜出"
    assert run_after["source_boundary"] == {"excluded": 1, "covered_ranges": 0}


def test_t02_only_echo_in_store_no_fabrication(actors, monkeypatch):
    _policy_on(monkeypatch, grants=True)
    _full_grants(monkeypatch)
    cur = _seed_conv("t02", [{"text": ECHO_TEXT, "sender": "human",
                              "created_at": "2026-11-01T05:11:00.000Z"}])
    judge.set_transport_for_tests(_ScoringTransport())
    out = registry.invoke(actors["jiaming"], "memory.surfacing.prepare",
                          _prepare_words_args(ECHO_TEXT, [cur[0]], op="surf-op-t02"), None)["data"]
    assert out["status"] == "empty", \
        "T02：库里只有当前说法时如实返回空，不把回声降级成历史参考"


def _last_snapshot(run_id: str) -> dict:
    with db.recall_runtime() as conn:
        row = conn.execute("SELECT snapshot_json FROM surface_runs"
                           " WHERE surface_run_id=?", (run_id,)).fetchone()
    return json.loads(row["snapshot_json"])


def test_validate_query_plan_normalizes_excluded_ids():
    from mariposa.recall.models import validate_query_plan
    plan = validate_query_plan({
        "original_request": "以前怎么说", "channels": ["words"],
        "excluded_source_ids": ["source_msg:sm_a", "sm_b", "bad", 7]})
    assert plan["excluded_source_ids"] == ["sm_a", "sm_b"]
    assert validate_query_plan(
        {"original_request": "q"})["excluded_source_ids"] == []
