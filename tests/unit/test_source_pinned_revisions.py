"""F2（复审 2026-11-09 二轮）：固定版本检索合同——文本投影保留历史修订；
显式 include_ids 集内已发布旧修订可见，普通检索仍只看当前版。

链路：真实 source.ingest（v1→v2 换代）→ source_fts/source_search_docs 保留 v1 →
source.search 三口径验证。全部合成数据。
"""
from __future__ import annotations

import hashlib

import pytest

from mariposa import db
from mariposa.identity import Principal
from mariposa.source import ingest as live
from mariposa.source import query as source_query
from tests.conftest import reset_all

STREAM = "stream_pin_1"
ROOM = "room-pin"
BINDING = "binding_pin_worker"


def _text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.fixture()
def env(actors):
    reset_all()
    with db.formal() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "INSERT INTO client_bindings(binding_id, token_hash,"
                " principal_id, entry_source, capabilities_allowlist,"
                " created_at) VALUES(?,?,?,?,?,datetime('now'))",
                (BINDING, "x" * 64, "worker", "estomago_archive",
                 '["source.ingest"]'))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    live.create_grant(BINDING, STREAM, "estomago", ROOM,
                      ["user", "assistant"], "private", "qiaosheng")
    return Principal("worker", "维护工具人", "agent", "estomago_archive",
                     BINDING,
                     capabilities_allowlist=frozenset(["source.ingest"]))


def _msg(omid: str, seq: int, text: str, revision=1, prev=None,
         sender="user", occurred="2026-11-09T02:00:00Z", pred=None):
    return {"origin_message_id": omid, "revision": revision,
            "previous_revision": prev, "conversation_sequence": seq,
            "predecessor": pred, "sender": sender,
            "published_kind": "chat_message", "occurred_at": occurred,
            "received_at": occurred, "published_at": occurred,
            "text": text, "assets": [], "content_hash": _text_hash(text)}


def test_superseded_revision_searchable_only_via_pinned_include(env):
    ack1 = live.ingest(env, {"operation_id": "op-pin-1", "stream_id": STREAM,
                             "origin_instance": "estomago",
                             "origin_conversation_id": ROOM,
                             "messages": [_msg("m1", 1, "月饼是我们中秋买的")]})
    sm1 = ack1["messages"][0]["source_message_id"]
    # 在线编辑出 v2（换代：v1 行 live_superseded=1）
    ack2 = live.ingest(env, {"operation_id": "op-pin-2", "stream_id": STREAM,
                             "origin_instance": "estomago",
                             "origin_conversation_id": ROOM,
                             "messages": [_msg("m1", 1, "绿豆糕是后来补买的",
                                               revision=2, prev=1)]})
    sm2 = ack2["messages"][0]["source_message_id"]
    assert sm1 != sm2, "修订换代是不同 source_messages 行"
    with db.formal() as conn:
        rows = conn.execute(
            "SELECT message_id FROM source_fts WHERE message_id IN (?,?)",
            (sm1, sm2)).fetchall()
    assert {r["message_id"] for r in rows} == {sm1, sm2}, (
        "F2：文本投影保留历史修订（旧实现 v2 落库即删 v1 的 FTS 行）")

    # 普通检索（无 include_ids）只看当前版：旧词 0 命中、新词命中 v2
    plain_old = source_query.search(query="月饼")
    assert plain_old["hits"] == [], "换代后旧词不进默认检索面"
    plain_new = source_query.search(query="绿豆糕")
    assert [h["message_id"] for h in plain_new["hits"]] == [sm2]

    # 显式固定集合（E 按存档钉住修订解析）：v1 在集内可被旧词精确命中
    pinned = source_query.search(query="月饼", include_ids=[sm1])
    assert [h["message_id"] for h in pinned["hits"]] == [sm1], (
        "存档钉住的旧修订在固定集合内可检索")
    # 固定集合内的新词不命中（v2 不在集内——不冒充存档版本）
    pinned_new = source_query.search(query="绿豆糕", include_ids=[sm1])
    assert pinned_new["hits"] == []
    # 空集=无候选（既有合同不变）
    assert source_query.search(query="月饼", include_ids=[])["hits"] == []
