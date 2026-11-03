"""R5/R1（裁定 2026-11-03）：记忆与原文分开交付 + E 剩余预算过线。

- 原文模式（kind=source）交付体=真实锚词命中处前后各 300 字的节选
  （〔原文节选〕前缀如实标识）；锚词定位失败不造裁切中心，保持全文
  逐字。body_hash 恒为全文 hash（节选不改变来源身份）。
- finalize_prepare 消费 E 下发的 delivery_budget_bytes：按序装完整
  条目，放不下整条 skipped（SURFACE_BUDGET_NO_ROOM），不占预算，
  更小的后续条目仍可入选；不截断/不缩样。
"""
from __future__ import annotations

import hashlib

from mariposa import config
from mariposa.surfacing import candidates as cand
from mariposa.surfacing import selection as sel


def _hit(text: str, excerpt: str = "excerpt", mid: str = "sm-r5"):
    return {"hits": [{
        "resource_ref": f"source_msg:{mid}",
        "provider_message_id": "p1", "provider_conversation_id": "c1",
        "speaker": "human", "excerpt": excerpt, "text": text,
        "created_at": "2026-09-29T20:24:00.000Z",
    }], "has_more": False}


def test_raw_candidate_delivers_anchor_excerpt(monkeypatch):
    long_text = ("无关的长篇工程讨论。" * 80
                 + "你一声明明哥哥再想想嘛，我才又回去改了方案。"
                 + "后续还有大段无关内容。" * 80)
    monkeypatch.setattr("mariposa.recall.pipeline.raw_deep_search",
                        lambda p, plan, limit=8, offset=0: _hit(long_text))
    out = cand.raw_source_candidates(
        {"semantic": "明明哥哥", "keywords": ["明明哥哥"]}, "ev_1")
    assert out["hits"] == 1
    c = out["candidates"][0]
    deliver = c["quote_text"]
    assert deliver.startswith("〔原文节选〕"), "节选必须如实标识"
    assert "明明哥哥再想想嘛" in deliver, "窗口必须覆盖真实命中处"
    assert len(deliver) < len(long_text), "长消息交付体必须是节选而非全文"
    # R5：±300 字为固定半径（窗口 ≈ 600 字 + 标识/省略号），不随预算缩放
    assert len(deliver) <= len("〔原文节选〕") + 2 * 300 + 40
    assert c["event_text"] == deliver, "JEV 复核视图=交付视图（同一版内容）"
    assert c["body_hash"] == hashlib.sha256(
        long_text.encode("utf-8")).hexdigest(), "来源身份恒为全文 hash"


def test_raw_candidate_short_message_delivered_verbatim(monkeypatch):
    short_text = "中秋那晚你说：我是你的月亮。"
    monkeypatch.setattr("mariposa.recall.pipeline.raw_deep_search",
                        lambda p, plan, limit=8, offset=0: _hit(short_text))
    out = cand.raw_source_candidates(
        {"semantic": "月亮", "keywords": ["月亮"]}, "ev_1")
    c = out["candidates"][0]
    assert c["quote_text"] == short_text, "短消息不标识节选、逐字交付"
    assert not c["quote_text"].startswith("〔原文节选〕")


def test_raw_candidate_anchor_miss_keeps_full_text(monkeypatch):
    long_text = "整条与锚词无关的长消息。" * 60
    monkeypatch.setattr("mariposa.recall.pipeline.raw_deep_search",
                        lambda p, plan, limit=8, offset=0: _hit(long_text))
    out = cand.raw_source_candidates(
        {"semantic": "语义方向", "keywords": ["语义方向不存在于正文"]}, "ev_1")
    c = out["candidates"][0]
    assert c["quote_text"] == long_text, \
        "锚词定位失败：不凭空指定裁切中心，保持全文逐字，交由体积门取舍"


def test_finalize_prepare_budget_skips_whole_items_in_order():
    small_a = {"kind": "words", "quote_text": "小条目甲", "memory_date": "2026-09-29",
               "speaker": "qiaosheng", "resource_ref": "our_word:ow_a"}
    huge_b = {"kind": "words", "quote_text": "大条目乙" * 2000,
              "memory_date": "2026-09-29", "speaker": "qiaosheng",
              "resource_ref": "our_word:ow_b"}
    small_c = {"kind": "words", "quote_text": "小条目丙", "memory_date": "2026-09-30",
               "speaker": "jiaming", "resource_ref": "our_word:ow_c"}
    winners = [dict(small_a), dict(huge_b), dict(small_c)]
    policy = {"max_event_body_bytes": config.SURFACE_MAX_EVENT_BODY_BYTES}

    out = sel.finalize_prepare(winners, policy, delivery_budget_bytes=1000)
    assert out[0]["skipped_reason"] is None, "首条小条目入选"
    assert out[1]["skipped_reason"] == "SURFACE_BUDGET_NO_ROOM", \
        "放不下的整条跳过（不截断/不缩样）"
    assert out[2]["skipped_reason"] is None, \
        "跳过不占预算：更小的后续条目仍可入选"

    # 无预算字段/非法值：行为与旧合同一致（仅体积门）
    out2 = sel.finalize_prepare(
        [dict(small_a), dict(huge_b)], policy, delivery_budget_bytes=None)
    assert all(w["skipped_reason"] is None for w in out2)
    out3 = sel.finalize_prepare(
        [dict(small_a)], policy, delivery_budget_bytes=-5)
    assert out3[0]["skipped_reason"] is None

    # 预算不足第一条：全部跳过但状态如实（SURFACE_BUDGET_NO_ROOM，
    # 与 SURFACE_BODY_TOO_LARGE 区分）
    out4 = sel.finalize_prepare([dict(huge_b)], policy,
                                delivery_budget_bytes=128)
    assert out4[0]["skipped_reason"] == "SURFACE_BUDGET_NO_ROOM"


def test_wire_estimate_matches_projection_shape():
    w = {"kind": "words", "quote_text": "我是你的月亮",
         "memory_date": "2026-09-29", "speaker": "jiaming"}
    n = sel._wire_estimate_bytes(w)
    assert 256 < n < 512, "短词条的投影估算应为百字节级（不含原文窗）"
