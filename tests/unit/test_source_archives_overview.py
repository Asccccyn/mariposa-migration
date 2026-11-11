"""R6 存档投影（复审 2026-11-08）：E 存档事实 observation 落附属元数据后——
①原文会话消息的 attachments_meta 携带该 observation（前端"已存档"标记数据源）；
②archives_overview 按 archive_id 归并为存档条目（无截图存档总览），跳转锚点=
成员中 sequence 最小的消息。全部合成数据。
"""
from __future__ import annotations

import hashlib

import pytest

from mariposa import db
from mariposa.identity import Principal
from mariposa.source import ingest as live
from mariposa.source import query as source_query
from tests.conftest import reset_all

STREAM = "stream_pri_1"
ROOM = "room-abc"
ARCHIVE_BINDING = "binding_archive_worker"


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
                (ARCHIVE_BINDING, "x" * 64, "worker", "estomago_archive",
                 '["source.ingest", "source.attachments.sync"]'))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    live.create_grant(ARCHIVE_BINDING, STREAM, "estomago", ROOM,
                      ["user", "assistant"], "private", "qiaosheng")
    return Principal("worker", "维护工具人", "agent", "estomago_archive",
                     ARCHIVE_BINDING,
                     capabilities_allowlist=frozenset(
                         ["source.ingest", "source.attachments.sync"]))


def _msg(omid: str, seq: int, text: str, sender="user",
         occurred="2026-11-09T01:00:00Z", pred=None):
    return {"origin_message_id": omid, "revision": 1,
            "conversation_sequence": seq, "predecessor": pred,
            "sender": sender, "published_kind": "chat_message",
            "occurred_at": occurred, "received_at": occurred,
            "published_at": occurred, "text": text, "assets": [],
            "content_hash": _text_hash(text)}


def _sync_archive(env, omid: str, archive_id: str, kind: str, count: int,
                  op_suffix: str):
    return live.attachments_sync(env, {
        "stream_id": STREAM, "origin_message_id": omid, "revision": 1,
        "kind": "observation",
        "payload": {"type": "conversation_archived",
                    "archive_id": archive_id, "archive_kind": kind,
                    "count": count, "by": "qiaosheng"},
        "operation_id": f"att-arc:{archive_id}:{op_suffix}",
    })


def test_archive_marker_in_conversation_and_overview(env):
    ack = live.ingest(env, {"operation_id": "op-arc-1", "stream_id": STREAM,
                            "origin_instance": "estomago",
                            "origin_conversation_id": ROOM, "messages": [
                                _msg("m1", 1, "你怎么又这样", sender="user"),
                                _msg("m2", 2, "是我不对，别气了",
                                     sender="assistant",
                                     pred={"origin_message_id": "m1",
                                           "revision": 1}),
                                _msg("m3", 3, "明天去看海吧", sender="user"),
                            ]})
    sm = {m["origin_message_id"]: m["source_message_id"]
          for m in ack["messages"]}
    conv_id = ack["messages"][0]["source_conversation_id"]

    r1 = _sync_archive(env, "m1", "arc-1", "quarrel", 2, "m1")
    assert r1["synced"] is True and r1["source_message_id"] == sm["m1"]
    _sync_archive(env, "m2", "arc-1", "quarrel", 2, "m2")
    # 幂等：同 operation_id 重放无新增副作用
    _sync_archive(env, "m1", "arc-1", "quarrel", 2, "m1")
    _sync_archive(env, "m3", "arc-2", "sweet", 1, "m3")

    # ① 原文消息的 attachments_meta 携带 observation（前端已存档标记数据源）
    conv = source_query.get_conversation(conv_id)
    msgs = {m["text"]: m for m in conv["messages"]}
    m1_meta = [x for x in msgs["你怎么又这样"]["attachments_meta"]
               if x.get("kind") == "observation"]
    assert len(m1_meta) == 1
    assert m1_meta[0]["payload"]["archive_id"] == "arc-1"
    assert m1_meta[0]["payload"]["archive_kind"] == "quarrel"
    # 未存档的消息不凭相邻关系被标记（m3 只带自己的甜蜜存档）
    m3_meta = [x for x in msgs["明天去看海吧"]["attachments_meta"]
               if x.get("kind") == "observation"]
    assert [x["payload"]["archive_id"] for x in m3_meta] == ["arc-2"]

    # ② 总览按 archive_id 归并；锚点=成员中 sequence 最小（m1）
    overview = source_query.archives_overview()
    by_id = {e["archive_id"]: e for e in overview["archives"]}
    assert set(by_id) == {"arc-1", "arc-2"}
    assert by_id["arc-1"]["archive_kind"] == "quarrel"
    assert by_id["arc-1"]["message_count"] == 2
    assert by_id["arc-1"]["anchor_message_id"] == sm["m1"]
    assert by_id["arc-1"]["conversation_id"] == conv_id
    assert by_id["arc-2"]["archive_kind"] == "sweet"
    assert overview["total"] == 2
    # 分页有界
    limited = source_query.archives_overview(limit=1)
    assert len(limited["archives"]) == 1 and limited["has_more"] is True


def test_overview_empty_without_archives(env):
    live.ingest(env, {"operation_id": "op-arc-2", "stream_id": STREAM,
                      "origin_instance": "estomago",
                      "origin_conversation_id": ROOM,
                      "messages": [_msg("m9", 1, "普通对话", sender="user")]})
    overview = source_query.archives_overview()
    assert overview["archives"] == [] and overview["total"] == 0


def test_archive_revoke_latest_wins(env):
    """RR3：E 删除存档后推 conversation_archived_revoked——总览整条撤下（latest-wins）。"""
    ack = live.ingest(env, {"operation_id": "op-arc-3", "stream_id": STREAM,
                            "origin_instance": "estomago",
                            "origin_conversation_id": ROOM, "messages": [
                                _msg("m1", 1, "撤销链消息", sender="user"),
                                _msg("m2", 2, "撤销链回复", sender="assistant",
                                     pred={"origin_message_id": "m1",
                                           "revision": 1}),
                            ]})
    sm = {m["origin_message_id"]: m["source_message_id"]
          for m in ack["messages"]}
    _sync_archive(env, "m1", "arc-rv", "quarrel", 2, "m1")
    _sync_archive(env, "m2", "arc-rv", "quarrel", 2, "m2")
    assert source_query.archives_overview()["total"] == 1
    # 撤销（E 删除存档后的逐条 revoked observation；operation_id 含类型后缀）
    for omid in ("m1", "m2"):
        live.attachments_sync(env, {
            "stream_id": STREAM, "origin_message_id": omid, "revision": 1,
            "kind": "observation",
            "payload": {"type": "conversation_archived_revoked",
                        "archive_id": "arc-rv", "archive_kind": "quarrel",
                        "count": 0, "by": "qiaosheng"},
            "operation_id": f"att-arc:arc-rv:{omid}:conversation_archived_revoked",
        })
    ov = source_query.archives_overview()
    assert ov["total"] == 0 and ov["archives"] == [], "撤销后总览撤下该条"


def test_archive_revoke_terminal_not_revived_by_late_creation(env):
    """F3（复审 2026-11-09 二轮）：撤销对 archive_id 是终态——迟到的创建投影
    observation 不按到达顺序复活（旧 latest-wins：撤销先到、创建事实后到时，
    总览为空而原文页显示"已存档"，两个读面规则不一致）。"""
    ack = live.ingest(env, {"operation_id": "op-arc-4", "stream_id": STREAM,
                            "origin_instance": "estomago",
                            "origin_conversation_id": ROOM,
                            "messages": [_msg("m1", 1, "迟到创建链", sender="user")]})
    sm = {m["origin_message_id"]: m["source_message_id"]
          for m in ack["messages"]}
    conv_id = ack["messages"][0]["source_conversation_id"]
    # 撤销先到（E 删除流先收口），创建 observation 后到（投影恢复链晚到）
    live.attachments_sync(env, {
        "stream_id": STREAM, "origin_message_id": "m1", "revision": 1,
        "kind": "observation",
        "payload": {"type": "conversation_archived_revoked",
                    "archive_id": "arc-late", "archive_kind": "sweet",
                    "count": 0, "by": "qiaosheng"},
        "operation_id": "att-arc:arc-late:m1:conversation_archived_revoked",
    })
    _sync_archive(env, "m1", "arc-late", "sweet", 1, "m1")
    ov = source_query.archives_overview()
    assert ov["total"] == 0 and ov["archives"] == [], "撤销终态：迟到创建不复活"
    conv = source_query.get_conversation(conv_id)
    assert conv["messages"][0]["archived_marks"] == [], "原文标记与总览同一规则"


def test_archived_marks_derived_per_message(env):
    """F3：消息级标记读后端派生 archived_marks（撤销终态折叠；不经 20 行展示截面）——
    前端不再自行按到达顺序折叠 attachments_meta。"""
    ack = live.ingest(env, {"operation_id": "op-arc-5", "stream_id": STREAM,
                            "origin_instance": "estomago",
                            "origin_conversation_id": ROOM, "messages": [
                                _msg("m1", 1, "标记链消息", sender="user"),
                                _msg("m2", 2, "标记链回复", sender="assistant",
                                     pred={"origin_message_id": "m1",
                                           "revision": 1}),
                            ]})
    sm = {m["origin_message_id"]: m["source_message_id"]
          for m in ack["messages"]}
    conv_id = ack["messages"][0]["source_conversation_id"]
    _sync_archive(env, "m1", "arc-mk", "quarrel", 2, "m1")
    _sync_archive(env, "m2", "arc-mk", "quarrel", 2, "m2")
    _sync_archive(env, "m2", "arc-mk2", "sweet", 1, "m2")
    conv = source_query.get_conversation(conv_id)
    by_text = {m["text"]: m for m in conv["messages"]}
    mk1 = by_text["标记链消息"]["archived_marks"]
    assert [x["archive_id"] for x in mk1] == ["arc-mk"]
    assert mk1[0]["archive_kind"] == "quarrel" and mk1[0]["count"] == 2
    mk2 = sorted(x["archive_id"] for x in
                 by_text["标记链回复"]["archived_marks"])
    assert mk2 == ["arc-mk", "arc-mk2"], "一条消息可属多个存档，各自独立标记"
    # 精确读同形：锚点消息也带派生标记
    opened = source_query.get_message(message_id=sm["m1"])
    assert [x["archive_id"] for x in opened["message"]["archived_marks"]] == ["arc-mk"]
    # 撤销 arc-mk2：只撤下它，arc-mk 标记不受影响
    live.attachments_sync(env, {
        "stream_id": STREAM, "origin_message_id": "m2", "revision": 1,
        "kind": "observation",
        "payload": {"type": "conversation_archived_revoked",
                    "archive_id": "arc-mk2", "archive_kind": "sweet",
                    "count": 0, "by": "qiaosheng"},
        "operation_id": "att-arc:arc-mk2:m2:conversation_archived_revoked",
    })
    conv2 = source_query.get_conversation(conv_id)
    by_text2 = {m["text"]: m for m in conv2["messages"]}
    assert sorted(x["archive_id"] for x in
                  by_text2["标记链回复"]["archived_marks"]) == ["arc-mk"]
    assert source_query.archives_overview()["total"] == 1, "总览同步只剩 arc-mk"


def test_overview_folds_all_observations_before_pagination(env):
    """F3：先按存档归并**全部** observation 再分页——撤销事实不因任何预截断面丢失。"""
    ack = live.ingest(env, {"operation_id": "op-arc-6", "stream_id": STREAM,
                            "origin_instance": "estomago",
                            "origin_conversation_id": ROOM,
                            "messages": [_msg("m1", 1, "分页折叠链", sender="user")]})
    for i in range(3):
        _sync_archive(env, "m1", f"arc-pg{i}", "sweet", 1, "m1")
    assert source_query.archives_overview()["total"] == 3
    # 撤销最早的一条（旧实现按 created_at DESC 预截 400 行——本量级不触发，
    # 但折叠先行保证任何撤销事实都计入状态，不依赖行序）
    live.attachments_sync(env, {
        "stream_id": STREAM, "origin_message_id": "m1", "revision": 1,
        "kind": "observation",
        "payload": {"type": "conversation_archived_revoked",
                    "archive_id": "arc-pg0", "archive_kind": "sweet",
                    "count": 0, "by": "qiaosheng"},
        "operation_id": "att-arc:arc-pg0:m1:conversation_archived_revoked",
    })
    pg = source_query.archives_overview(limit=1)
    assert pg["total"] == 2 and pg["has_more"] is True
    assert {e["archive_id"] for e in pg["archives"]} <= {"arc-pg1", "arc-pg2"}


def test_revoke_fact_is_archive_scoped_across_pages(env):
    """RR4-W4：撤销事实按存档粒度对全部成员生效——撤销行只落在 m2 时，
    只含 m1 的分页也不显示"已存档"（旧实现只看本页消息的行：翻页改变标记）。"""
    ack = live.ingest(env, {"operation_id": "op-arc-w4", "stream_id": STREAM,
                            "origin_instance": "estomago",
                            "origin_conversation_id": ROOM, "messages": [
                                _msg("m1", 1, "跨页撤销甲", sender="user"),
                                _msg("m2", 2, "跨页撤销乙", sender="assistant",
                                     pred={"origin_message_id": "m1",
                                           "revision": 1}),
                            ]})
    sm = {m["origin_message_id"]: m["source_message_id"]
          for m in ack["messages"]}
    conv_id = ack["messages"][0]["source_conversation_id"]
    _sync_archive(env, "m1", "arc-xpg", "sweet", 2, "m1")
    _sync_archive(env, "m2", "arc-xpg", "sweet", 2, "m2")
    full = source_query.get_conversation(conv_id)
    assert all(m["archived_marks"] for m in full["messages"]), "前提：两成员都有标记"
    # 撤销 observation 只落在 m2（E 逐条推送首败即停的部分送达形态）
    live.attachments_sync(env, {
        "stream_id": STREAM, "origin_message_id": "m2", "revision": 1,
        "kind": "observation",
        "payload": {"type": "conversation_archived_revoked",
                    "archive_id": "arc-xpg", "archive_kind": "sweet",
                    "count": 0, "by": "qiaosheng"},
        "operation_id": "att-arc:arc-xpg:m2:conversation_archived_revoked",
    })
    # 只含 m1 的分页（page=1, limit=1）：撤销事实在 m2 上，m1 也必须撤下
    page1 = source_query.get_conversation(conv_id, page=1, limit=1)
    assert [m["message_id"] for m in page1["messages"]] == [sm["m1"]]
    assert page1["messages"][0]["archived_marks"] == [], \
        "撤销按存档粒度生效——页码只决定展示谁，不改变该档状态"
    page2 = source_query.get_conversation(conv_id, page=2, limit=1)
    assert page2["messages"][0]["archived_marks"] == []
    # 总览同口径：整档撤下
    ov = source_query.archives_overview()
    assert all(e["archive_id"] != "arc-xpg" for e in ov["archives"])
    # 精确读锚点（m1）同样不带标记
    opened = source_query.get_message(message_id=sm["m1"])
    assert opened["message"]["archived_marks"] == []
