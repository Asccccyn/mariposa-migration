"""SOL_RECALL_REFACTOR v5 端到端验收（registry 面）。

覆盖执行包 05 的关键风险：
1. words 路由真正接通：Sol plan(route=words) → our_words 检索 → JEV →
   validate/check，交付保留真实说话人与引语原文（不改写、不伪造 event）。
2. related 多赢家：同一用途下多个互补事件一起入选，不受旧"全局最多
   三条"约束（6 是可配置工程预算，不是业务硬门）。
3. purpose 贯穿：Sol 计划的 purpose 进入实际 JEV 请求（不是只进日志）。
4. 原文补查：我们的话真实零结果 → 按同一目的走原文专项（复用 round2
   检索器与权限前提）→ source-only 交付（无桶原文不伪造 memory_id）；
   Raw 关闭时如实记录原因、不触发兜底。
5. words 赢家定向来源展开：引语 + 有界来源上下文一起交付。
"""
from __future__ import annotations

import json

import pytest

from mariposa import config, db
from mariposa.capabilities import registry
from mariposa.identity import service as identity
from mariposa.memory import service as memory
from mariposa.recall import judge_policy
from mariposa.surfacing import judge as surface_judge
from tests.conftest import reset_all


@pytest.fixture()
def actors():
    reset_all()
    surface_judge.clear_transport_override()
    return {
        "qiaosheng": identity.Principal("qiaosheng", "宿主用户", "human",
                                        "web", "bq"),
        "jiaming": identity.Principal("jiaming", "char", "agent",
                                      "claude_chat", "bj"),
    }


def _policy_on(monkeypatch):
    monkeypatch.setattr(config, "SURFACE_ENABLED", True)
    monkeypatch.setattr(config, "SURFACE_DAILY_JUDGE_COST_CAP_USD", 5.0)
    monkeypatch.setattr(config, "RECALL_WORDS_ENABLED", True)
    judge_policy.update_policy(
        "qiaosheng", expected_revision=_rev(), enabled=True,
        provider="typesafe_jev", model_id="fake-model")
    with db.formal() as conn:
        conn.execute(
            "UPDATE recall_judge_policy SET allowed_data=? WHERE id=1",
            (json.dumps({"event_excerpt": True,
                         "word_excerpt": True,
                         "structured_metadata": True,
                         "current_dialogue": True,
                         "source_excerpt": True}),))


def _rev() -> int:
    with db.formal() as conn:
        row = conn.execute(
            "SELECT revision FROM recall_judge_policy WHERE id=1").fetchone()
        return (row["revision"] if row else 0) + 1


class PurposeTransport:
    """记录出站 payload；serves_purpose/relevant 答 value 值，
    same_occurrence（定位锚）答 anchor 值——泛找/关联场景锚应答低。"""

    def __init__(self, value=0.95, anchor=0.1, *, context_parts=()):
        self.value = value
        self.anchor = anchor
        self.context_parts = context_parts
        self.calls: list[dict] = []

    def __call__(self, payload):
        self.calls.append(payload)
        return {"model": "fake",
                "answers": {k: {"noul": self.anchor
                                if k.endswith("same_occurrence")
                                else (0.95 if int(k.rsplit("_", 1)[1]) in self.context_parts else 0.05)
                                if k.startswith("c0_context_") else self.value}
                            for k in payload["questions"]}}


def _hold(actors, i, **kw):
    base = dict(text=f"7月9日事件正文{i}", memory_date="2026-07-09",
                date_confidence="exact", original_title=f"标题{i}",
                categories=["daily"], creation_mode="contemporaneous",
                raw_pending=False)
    base.update(kw)
    return memory.hold(actors["jiaming"], **base)


def _prepare_args(text, plan, op="v5-prep"):
    return {
        "operation_id": op,
        "conversation_scope": "room-1",
        "source_input": {"message_id": "m1", "revision": 1, "sequence": 10,
                         "text": text, "body_hash": "a" * 64,
                         "occurred_at": None},
        "recent_dialogue": [],
        "plan": plan,
    }


def _invoke(actors, name, args):
    return registry.invoke(actors["jiaming"], name, args, None)


def _seed_source(conv, rows):
    """rows: [(mid, sender, seq, text)]，全部 published。"""
    with db.formal() as conn:
        conn.execute(
            "INSERT INTO source_conversations(id, provider,"
            " provider_conversation_id, created_at, first_import_batch_id,"
            " last_import_batch_id)"
            " VALUES(?, 'claude', ?, datetime('now'), 'b1', 'b1')",
            (conv, conv))
        for mid, sender, seq, text in rows:
            conn.execute(
                "INSERT INTO source_messages(id, conversation_id, provider,"
                " provider_conversation_id, provider_message_id,"
                " normalized_sender, speaker, created_at, text, sequence,"
                " import_batch_id, published)"
                " VALUES(?, ?, 'claude', ?, ?, ?, ?, datetime('now'),"
                " ?, ?, 'b1', 1)",
                (mid, conv, conv, mid, sender,
                 "jiaming" if sender == "assistant" else "qiaosheng",
                 text, seq))
            # 与 ingest 同口径维护 source_fts（测试直插消息表时 FTS
            # 不会自动跟进——按 docs：FTS 只由写入路径维护）
            from mariposa.retrieval.projection import normalize_search_text
            conn.execute(
                "INSERT INTO source_fts(message_id, text_norm)"
                " VALUES(?, ?)", (mid, normalize_search_text(text)))


def _validate(actors, run_id, text, op="v5-val", **options):
    return _invoke(actors, "memory.surfacing.validate", {
        **options, "operation_id": op, "conversation_scope": "room-1",
        "candidate_snapshot_ref": run_id,
        "source_input_ref": {"message_id": "m1", "revision": 1},
        "target_input": {"message_id": "m1", "revision": 1, "sequence": 10,
                         "text": text, "body_hash": "a" * 64,
                         "occurred_at": None},
        "recent_dialogue": [], "window_id": "w1",
        "deadline_at": "2999-01-01T00:00:00+00:00"})["data"]


def _check(actors, receipt):
    return _invoke(actors, "memory.surfacing.check", {
        "validation_receipt": receipt, "conversation_scope": "room-1",
        "target_message_id": "m1", "target_revision": 1,
        "window_id": "w1"})["data"]


def test_words_route_delivers_real_speaker_and_quote(actors, monkeypatch):
    """route=words：引语原样交付（真实说话人），JEV 按用途判断。"""
    _policy_on(monkeypatch)
    _seed_source("conv-moon", [
        ("sm-j", "assistant", 1, "我是你的月亮"),
        ("sm-q", "human", 2, "你是我的月亮")])
    _hold(actors, 0, text="中秋事件正文",
          our_words=[{"speaker": "jiaming", "text": "我是你的月亮",
                      "source_ref": "source_msg:sm-j"},
                     {"speaker": "qiaosheng", "text": "你是我的月亮",
                      "source_ref": "source_msg:sm-q"}])
    transport = PurposeTransport(0.95)
    surface_judge.set_transport_for_tests(transport)
    plan = {"purpose": "找中秋那晚对方说过的月亮原话",
            "route": "words", "breadth": "single",
            "queries": [{"need_kind": "words", "need": "找到可追溯的原话", "time_hint": None, "speaker": "jiaming", "semantic": "中秋说过的月亮那句话",
                         "keywords": ["月亮"]}],
            }
    out = _invoke(actors, "memory.surfacing.prepare",
                  _prepare_args("中秋那天你说你是我的月亮", plan))
    assert out["data"]["status"] == "prepared", out["data"]
    # purpose 进入实际 JEV 请求（state.purpose），不是只进日志
    assert any(c["state"].get("purpose") == plan["purpose"]
               for c in transport.calls)
    vout = _validate(actors, out["data"]["candidate_snapshot_ref"],
                     "中秋那天你说你是我的月亮")
    assert vout["status"] == "ready", vout
    items = vout["items"]
    assert len(items) == 1
    item = items[0]
    assert item["kind"] == "words"
    # speaker 约束生效：交付的是 jiaming 的原句，不是 qiaosheng 的转述
    assert item["speaker"] == "jiaming"
    assert item["quote_text"] == "我是你的月亮"
    assert item["event_text"] == "我是你的月亮"
    cout = _check(actors, vout["validation_receipt"])
    assert cout["valid"] is True
    assert cout["accepted_detail_refs"] == [item["detail_ref"]]


def test_words_zero_falls_back_to_raw_source_delivery(actors, monkeypatch):
    """我们的话真实零结果 → 有界原文探查 → source-only 交付：
    真实说话人/日期/全文；无记忆桶不伪造 memory_id。"""
    _policy_on(monkeypatch)
    monkeypatch.setattr(config, "RECALL_RAW_FALLBACK_ENABLED", True)
    _seed_source("conv-raw", [
        ("sm-raw-1", "assistant", 1, "中秋那晚我说：我是你的月亮，一直都是。"),
        ("sm-raw-2", "human", 2, "嗯，我记住了。"),
    ])
    surface_judge.set_transport_for_tests(PurposeTransport(0.95))
    plan = {"purpose": "找中秋那晚说过的月亮原话", "route": "words",
            "breadth": "single",
            "queries": [{"need_kind": "words", "need": "找到可追溯的原话", "time_hint": None, "speaker": "jiaming", "semantic": "中秋说过的月亮原话",
                         "keywords": ["月亮"]}],
            }
    out = _invoke(actors, "memory.surfacing.prepare",
                  _prepare_args("中秋那天你说你是我的月亮", plan,
                                op="v5-raw-prep"))
    assert out["data"]["status"] == "prepared", out["data"]
    tiers = out["data"]["coverage"]["tiers"]["ev_1"]
    assert tiers["raw_probe"]["ran"] is True
    assert tiers["raw_probe"]["hits"] >= 1
    vout = _validate(actors, out["data"]["candidate_snapshot_ref"],
                     "中秋那天你说你是我的月亮", op="v5-raw-val")
    assert vout["status"] == "ready", vout
    item = vout["items"][0]
    assert item["kind"] == "source"
    assert item["memory_id"] is None            # 无桶原文不伪造桶身份
    assert item["speaker"] == "jiaming"
    assert "我是你的月亮" in item["event_text"]  # 全文交付，非仅摘录
    cout = _check(actors, vout["validation_receipt"])
    assert cout["valid"] is True


def test_raw_probe_not_triggered_when_disabled(actors, monkeypatch):
    """Raw 关闭=如实记录原因，不触发原文兜底；空结果如实为空。"""
    _policy_on(monkeypatch)
    monkeypatch.setattr(config, "RECALL_RAW_FALLBACK_ENABLED", False)
    _seed_source("conv-raw2", [
        ("sm-x", "assistant", 1, "月亮原话存在于原文层")])
    surface_judge.set_transport_for_tests(PurposeTransport(0.95))
    plan = {"purpose": "找原话", "route": "words", "breadth": "single",
            "queries": [{"need_kind": "words", "need": "找到可追溯的原话", "time_hint": None, "speaker": "jiaming", "semantic": "月亮原话", "keywords": ["月亮"]}],
            }
    out = _invoke(actors, "memory.surfacing.prepare",
                  _prepare_args("你说过月亮原话吗", plan, op="v5-raw2"))
    tiers = out["data"]["coverage"]["tiers"]["ev_1"]
    assert tiers["raw_probe"] == {"ran": False, "reason": "raw_disabled"}
    assert out["data"]["status"] == "blocked"
    assert out["data"]["reason_code"] == "SURFACE_SUPPLEMENT_BLOCKED"


def test_words_winner_carries_bounded_source_context(actors, monkeypatch):
    """R5（裁定 2026-11-03）：词条交付=记忆本体（引语+说话人+日期），
    原文展开窗不再随交付下发；相邻语境（含后文）只须到达复核侧。"""
    _policy_on(monkeypatch)
    _seed_source("conv-ctx", [
        ("sm-ctx-prev", "human", 1, "那晚月亮升起来了"),
        ("sm-ctx", "assistant", 2, "我是你的月亮"),
        ("sm-ctx-next", "human", 3, "我记住了这句话")])
    _hold(actors, 0, text="中秋事件正文",
          our_words=[{"speaker": "jiaming", "text": "我是你的月亮",
                      "source_ref": "source_msg:sm-ctx"}])
    transport = PurposeTransport(0.95)
    surface_judge.set_transport_for_tests(transport)
    plan = {"purpose": "找那句话", "route": "words", "breadth": "single",
            "queries": [{"need_kind": "words", "need": "找到可追溯的原话", "time_hint": None, "speaker": "jiaming", "semantic": "月亮那句话", "keywords": ["月亮"]}],
            }
    out = _invoke(actors, "memory.surfacing.prepare",
                  _prepare_args("那句话怎么说来着", plan, op="v5-ctx"))
    assert out["data"]["status"] == "prepared", out["data"]
    vout = _validate(actors, out["data"]["candidate_snapshot_ref"],
                     "那句话怎么说来着", op="v5-ctx-val")
    assert vout["status"] == "ready", vout
    item = vout["items"][0]
    assert item["kind"] == "words"
    assert item["quote_text"] == "我是你的月亮"
    assert item.get("source_context_text") is None, \
        "R5：词条交付不再携带原文展开窗（记忆本体即交付体）"
    judged = json.dumps(transport.calls, ensure_ascii=False)
    assert "我是你的月亮" in judged
    # R3 裁定③语义保留在复核侧：前后文（含续句/纠正）仍参与 JEV 核对
    assert "那晚月亮升起来了" in judged
    assert "我记住了这句话" in judged


def test_related_delivers_complementary_events_beyond_old_top3(
        actors, monkeypatch):
    """breadth=related：5 个互补合格事件全部入选——旧"全局最多三条"退役。"""
    _policy_on(monkeypatch)
    for i in range(5):
        _hold(actors, i, text=f"我们一起把项目做成的第{i}步",
              original_title=f"项目第{i}步")
    surface_judge.set_transport_for_tests(PurposeTransport(0.95))
    plan = {"purpose": "把这件事一路做过的经历串起来",
            "route": "event", "breadth": "related",
            "queries": [{"need_kind": "event", "need": "找到相关历史事件证据", "semantic": "项目做成的一路经历",
                         "keywords": ["项目"]}],
            }
    out = _invoke(actors, "memory.surfacing.prepare",
                  _prepare_args("把我们围绕这件事一路做过的那些都串起来看看吧",
                                plan))
    assert out["data"]["status"] == "prepared", out["data"]
    # 5 条互补证据 > 3（旧 RECALL_DELIVERY_LIMIT/全局 top-3 不再裁剪）
    assert out["data"]["selected_count"] == 5, out["data"]["coverage"]
    assert out["data"]["coverage"]["breadth"] == "related"


def test_related_budget_is_engineering_cap(actors, monkeypatch):
    """related 预算是工程上限（默认 6），不虚构"历史只有六件"。"""
    _policy_on(monkeypatch)
    monkeypatch.setattr(config, "SURFACE_RELATED_DELIVERY_BUDGET", 3)
    for i in range(8):
        _hold(actors, i, text=f"一起做的第{i}件合成往事",
              original_title=f"第{i}件")
    surface_judge.set_transport_for_tests(PurposeTransport(0.95))
    plan = {"purpose": "多条互补经历", "route": "event", "breadth": "related",
            "queries": [{"need_kind": "event", "need": "找到相关历史事件证据", "semantic": "一起做的往事", "keywords": ["往事"]}],
            }
    out = _invoke(actors, "memory.surfacing.prepare",
                  _prepare_args("把那些都拿来看看", plan))
    assert out["data"]["status"] == "prepared", out["data"]
    assert out["data"]["selected_count"] == 3


def test_single_picks_one_unit_among_many_qualified(actors, monkeypatch):
    """single 是证据规模：多个合格事件取一份，不要求全库唯一。"""
    _policy_on(monkeypatch)
    for i in range(3):
        _hold(actors, i, text=f"开心的合成小事{i}", original_title=f"小事{i}")
    surface_judge.set_transport_for_tests(PurposeTransport(0.95))
    plan = {"purpose": "找一件我们一起开心的小事", "route": "event",
            "breadth": "single",
            "queries": [{"need_kind": "event", "need": "找到相关历史事件证据", "semantic": "一起开心的往事", "keywords": ["开心"]}],
            }
    out = _invoke(actors, "memory.surfacing.prepare",
                  _prepare_args("讲一件我们开心的小事吧", plan))
    assert out["data"]["status"] == "prepared", out["data"]
    assert out["data"]["selected_count"] == 1


class SelectiveTransport:
    """按候选正文选择性作答：reject_texts 中的候选 serves_purpose 答
    0.01（明确否定），其余答 value——验证"有候选但全不合用"的补查路径。"""

    def __init__(self, reject_texts: set[str], value: float = 0.95):
        self.reject = reject_texts
        self.value = value
        self.calls: list[dict] = []

    def __call__(self, payload):
        self.calls.append(payload)
        answers = {}
        for k, q in payload["questions"].items():
            view = payload["state"]["candidates"][0]
            noul = 0.01 if (k.endswith("serves_purpose")
                            and view.get("text") in self.reject) else self.value
            answers[k] = {"noul": noul}
        return {"model": "fake", "answers": answers}


def test_words_all_rejected_triggers_post_judgment_supplement(
        actors, monkeypatch):
    """R3 裁定①（月亮例）："我们的话"搜到了别场景的月亮引语、JEV 全
    拒绝——正确原话只在原文层。首轮正常完成后仍须补查原文并交付。"""
    _policy_on(monkeypatch)
    monkeypatch.setattr(config, "RECALL_RAW_FALLBACK_ENABLED", True)
    _seed_source("conv-moon2", [
        ("sm-wrong", "human", 1, "别的晚上聊到月亮很圆"),
        ("sm-right", "assistant", 2, "中秋那晚我说：我是你的月亮，一直都是。"),
    ])
    _hold(actors, 0, text="别的晚上的事件",
          our_words=[{"speaker": "jiaming", "text": "月亮很圆",
                      "source_ref": "source_msg:sm-wrong"}])
    transport = SelectiveTransport({"月亮很圆", "别的晚上聊到月亮很圆"})
    surface_judge.set_transport_for_tests(transport)
    plan = {"purpose": "找中秋那晚对方说过的月亮原话", "route": "words",
            "breadth": "single",
            "queries": [{"need_kind": "words", "need": "找到可追溯的原话", "time_hint": None, "speaker": "jiaming", "semantic": "中秋那晚的月亮原话",
                         "keywords": ["月亮"]}],
            }
    out = _invoke(actors, "memory.surfacing.prepare",
                  _prepare_args("中秋那天你说你是我的月亮", plan,
                                op="v5-sup1"))
    assert out["data"]["status"] == "prepared", out["data"]
    tiers = out["data"]["coverage"]["tiers"]["ev_1"]
    # words 有命中（检索层非零）→ 首轮前不探查；首轮 JEV 全拒绝后补查
    assert tiers["raw_probe"]["trigger"] == "post_judgment"
    stage = out["data"]["coverage"]["quote_supplement"]["ev_1"]
    assert stage["stage"] == "supplemented"
    vout = _validate(actors, out["data"]["candidate_snapshot_ref"],
                     "中秋那天你说你是我的月亮", op="v5-sup1-val")
    assert vout["status"] == "ready", vout
    item = vout["items"][0]
    assert item["kind"] == "source"
    assert "我是你的月亮" in item["event_text"]
    # 旧候选（words 引语）未被重复付费审：每问至多一次出站记录其文本
    judged_texts = [c["state"]["candidates"][0]["text"] for c in transport.calls]
    assert judged_texts.count("月亮很圆") <= 2   # 两问同批一次出站
    # JEV 核对视图带双向来源窗口（后文参与核对，R3 裁定③）
    assert any("context" in c["state"]["candidates"][0]
               for c in transport.calls)


def test_supplement_incomplete_when_budget_short(actors, monkeypatch):
    """R3 裁定①：预算不足 → 补查不执行，如实记"必要路径未完成"，
    不冒充完整检索后未找到。"""
    _policy_on(monkeypatch)
    monkeypatch.setattr(config, "RECALL_RAW_FALLBACK_ENABLED", True)
    monkeypatch.setattr(config, "SURFACE_SUPPLEMENT_MIN_BUDGET_MS", 10 ** 9)
    _hold(actors, 0, text="别的晚上的事件",
          our_words=[{"speaker": "jiaming", "text": "月亮很圆"}])
    surface_judge.set_transport_for_tests(
        SelectiveTransport({"月亮很圆"}))
    plan = {"purpose": "找原话", "route": "words", "breadth": "single",
            "queries": [{"need_kind": "words", "need": "找到可追溯的原话", "time_hint": None, "speaker": "jiaming", "semantic": "月亮原话", "keywords": ["月亮"]}],
            }
    out = _invoke(actors, "memory.surfacing.prepare",
                  _prepare_args("那句话怎么说来着", plan, op="v5-sup2"))
    assert out["data"]["status"] == "blocked"
    stage = out["data"]["coverage"]["quote_supplement"]["ev_1"]
    assert stage == {"stage": "incomplete", "reason": "budget"}
    assert out["data"]["reason_code"] == "SURFACE_SUPPLEMENT_INCOMPLETE"


def test_supplement_blocked_records_real_reason(actors, monkeypatch):
    """R3 裁定①：来源访问被阻断 → 不触发扩大检索，如实记阻断；
    空结果原因=补查被阻断，不是"查完未找到"。"""
    _policy_on(monkeypatch)
    monkeypatch.setattr(config, "RECALL_RAW_FALLBACK_ENABLED", False)
    _hold(actors, 0, text="别的晚上的事件",
          our_words=[{"speaker": "jiaming", "text": "月亮很圆"}])
    surface_judge.set_transport_for_tests(
        SelectiveTransport({"月亮很圆"}))
    plan = {"purpose": "找原话", "route": "words", "breadth": "single",
            "queries": [{"need_kind": "words", "need": "找到可追溯的原话", "time_hint": None, "speaker": "jiaming", "semantic": "月亮原话", "keywords": ["月亮"]}],
            }
    out = _invoke(actors, "memory.surfacing.prepare",
                  _prepare_args("那句话怎么说来着", plan, op="v5-sup3"))
    assert out["data"]["status"] == "blocked"
    stage = out["data"]["coverage"]["quote_supplement"]["ev_1"]
    assert stage["stage"] == "source_access_blocked"
    assert out["data"]["reason_code"] == "SURFACE_SUPPLEMENT_BLOCKED"


def test_event_all_rejected_ends_without_resupplement(actors, monkeypatch):
    """R3 裁定①：普通 event 全拒绝即结束，不强制重搜/原文兜底。"""
    _policy_on(monkeypatch)
    for i in range(2):
        _hold(actors, i, text=f"合成往事{i}")
    surface_judge.set_transport_for_tests(
        SelectiveTransport({"合成往事0", "合成往事1"}))
    plan = {"purpose": "找往事", "route": "event", "breadth": "single",
            "queries": [{"need_kind": "event", "need": "找到相关历史事件证据", "semantic": "往事", "keywords": ["往事"]}],
            }
    out = _invoke(actors, "memory.surfacing.prepare",
                  _prepare_args("讲件往事吧", plan, op="v5-sup4"))
    assert out["data"]["status"] == "empty"
    tiers = out["data"]["coverage"]["tiers"]["ev_1"]
    assert tiers["raw_probe"] == {"ran": False,
                                  "reason": "not_words_need"}
    assert "quote_supplement" not in out["data"]["coverage"]
    assert out["data"]["reason_code"] != "SURFACE_SUPPLEMENT_INCOMPLETE"


def test_related_items_carry_distinct_resource_refs(actors, monkeypatch):
    """F3：同分区两条 related 候选各自携带真实 resource_ref 与唯一
    detail_ref——查询分区 ev_1 不冒充事件身份，E 侧可分别引用/深读。"""
    _policy_on(monkeypatch)
    for i in range(2):
        _hold(actors, i, text=f"项目做到第{i}步的合成往事")
    surface_judge.set_transport_for_tests(PurposeTransport(0.95))
    plan = {"purpose": "项目一路的经历", "route": "event", "breadth": "related",
            "queries": [{"need_kind": "event", "need": "找到相关历史事件证据", "semantic": "项目经历", "keywords": ["项目"]}],
            }
    out = _invoke(actors, "memory.surfacing.prepare",
                  _prepare_args("把我们项目一路做的串起来", plan, op="v5-f3"))
    assert out["data"]["status"] == "prepared"
    run_id = out["data"]["candidate_snapshot_ref"]
    vout = _validate(actors, run_id, "把我们项目一路做的串起来", op="v5-f3-val")
    assert vout["status"] == "ready"
    items = vout["items"]
    assert len(items) == 2
    refs = {it["resource_ref"] for it in items}
    drefs = {it["detail_ref"] for it in items}
    assert len(refs) == 2 and len(drefs) == 2, "真实资源身份唯一，不共用分区 id"
    assert all(it["event_id"] == "ev_1" for it in items), "event_id 只是分区"


def test_source_only_deep_read_via_existing_reader(actors, monkeypatch):
    """F4d：source-only 深读——既有 detail reader 承接来源消息分页，
    前后文窗口一并给出；无记忆桶不伪造。"""
    _policy_on(monkeypatch)
    monkeypatch.setattr(config, "RECALL_RAW_FALLBACK_ENABLED", True)
    _seed_source("conv-dr", [
        ("sm-dr-prev", "human", 1, "上一条合成消息"),
        ("sm-dr", "assistant", 2, "中秋那晚我说：我就是你的月亮。"),
        ("sm-dr-next", "human", 3, "下一条合成消息"),
    ])
    surface_judge.set_transport_for_tests(PurposeTransport(0.95))
    plan = {"purpose": "找月亮原话", "route": "words", "breadth": "single",
            "queries": [{"need_kind": "words", "need": "找到可追溯的原话", "time_hint": None, "speaker": "jiaming", "semantic": "月亮原话", "keywords": ["月亮"]}],
            }
    out = _invoke(actors, "memory.surfacing.prepare",
                  _prepare_args("那句月亮原话", plan, op="v5-dr"))
    assert out["data"]["status"] == "prepared"
    vout = _validate(actors, out["data"]["candidate_snapshot_ref"],
                     "那句月亮原话", op="v5-dr-val")
    assert vout["status"] == "ready"
    item = vout["items"][0]
    assert item["kind"] == "source"
    # 深读：detail.read 承接 source-only（不再 DETAIL_NOT_FOUND）
    page = _invoke(actors, "memory.detail.read", {
        "detail_ref": item["detail_ref"], "view": "model"})
    data = page["data"]
    assert data["kind"] == "source"
    assert any("我就是你的月亮" in m["text"] for m in data["source"])
    speakers = [e["text"] for e in data.get("source") or []]
    assert any("上一条合成消息" in t for t in speakers)
    assert any("下一条合成消息" in t for t in speakers)


def test_retrieval_provider_error_is_blocked_not_empty(actors, monkeypatch):
    """F6：raw 检索技术失败（provider_error）且池空 → blocked 技术失败，
    不冒充"正常查完没有"。"""
    _policy_on(monkeypatch)
    monkeypatch.setattr(config, "RECALL_RAW_FALLBACK_ENABLED", True)
    from mariposa.surfacing import candidates as cand
    def broken_probe(query, hyp_id, speaker=None, excluded_ids=None):
        return {"hits": 0, "coverage": "provider_error", "candidates": []}
    monkeypatch.setattr(cand, "raw_source_candidates", broken_probe)
    surface_judge.set_transport_for_tests(PurposeTransport(0.95))
    plan = {"purpose": "找原话", "route": "words", "breadth": "single",
            "queries": [{"need_kind": "words", "need": "找到可追溯的原话", "time_hint": None, "speaker": "jiaming", "semantic": "唯一合成词xyz", "keywords": ["xyzzy"]}],
            }
    out = _invoke(actors, "memory.surfacing.prepare",
                  _prepare_args("那个xyzzy原话", plan, op="v5-f6"))
    assert out["data"]["status"] == "blocked", out["data"]
    assert out["data"]["reason_code"] == "SURFACE_UNKNOWN_OUTCOME"


def test_same_source_not_rejudged_across_representations(actors, monkeypatch):
    """F9：words 候选已绑定某来源消息时，补查的同消息 source 表示
    不再入池送审（同一材料不重复付费判断）。"""
    _policy_on(monkeypatch)
    monkeypatch.setattr(config, "RECALL_RAW_FALLBACK_ENABLED", True)
    _seed_source("conv-dup", [
        ("sm-dup", "assistant", 1, "月亮很亮"),
    ])
    with db.formal() as conn:
        conn.execute("UPDATE source_messages SET created_at='2026-07-09T00:00:00Z' WHERE id='sm-dup'")
    _hold(actors, 0, text="别处事件",
          our_words=[{"speaker": "jiaming", "text": "月亮很亮",
                      "source_ref": "source_msg:sm-dup"}])
    judged_texts: list[str] = []

    def transport(payload):
        judged_texts.append(payload["state"]["candidates"][0]["text"])
        answers = {}
        for k in payload["questions"]:
            view = payload["state"]["candidates"][0]
            noul = 0.01 if (k.endswith("serves_purpose")
                            and view.get("text") in {"月亮很亮", "别处的月亮很亮"}) \
                else (0.01 if k.endswith("same_occurrence") else 0.95)
            answers[k] = {"noul": noul}
        return {"model": "fake", "answers": answers}

    surface_judge.set_transport_for_tests(transport)
    plan = {"purpose": "找月亮原话", "route": "words", "breadth": "single",
            "queries": [{"need_kind": "words", "need": "找到可追溯的原话", "time_hint": None, "speaker": "jiaming", "semantic": "月亮", "keywords": ["月亮"]}],
            }
    out = _invoke(actors, "memory.surfacing.prepare",
                  _prepare_args("月亮那句", plan, op="v5-f9"))
    # words 候选被拒 → 补查命中同一条来源消息；其 source 表示与 words
    # 表示绑定同一 source_msg —— 跨表示去重后不重复送审
    assert judged_texts == ["月亮很亮"], "正文及上下文未变化时不重复送审"
    assert "月亮很亮" in judged_texts, "words 表示正常审查"
    stage = out["data"]["coverage"]["quote_supplement"]["ev_1"]
    assert stage["stage"] == "supplemented_no_match", stage
