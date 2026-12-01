"""Audit remediation tests: diary free mood, symmetric unread, symmetric delete, calendar, and legacy overwrite cleanup."""
from __future__ import annotations

from dataclasses import replace
import pytest

from mariposa import db
from mariposa.bootstrap import service as bootstrap
from mariposa.capabilities import mcp_adapter, registry
from mariposa.errors import AlreadyDecided, Forbidden, NotFound, StaleOperation
from mariposa.identity import service as identity
from mariposa.memory import diary
from tests.conftest import reset_all


@pytest.fixture()
def actors():
    reset_all()
    return {
        "qiaosheng": identity.Principal("qiaosheng", "宿主用户", "human", "web", "bq"),
        "jiaming": identity.Principal("jiaming", "char", "agent", "claude_chat", "bj"),
        "host": identity.Principal(
            "jiaming", "est", "agent", "estomago_builtin", "bh",
            capabilities_allowlist=frozenset({
                "memory.diary.list", "memory.diary.get", "memory.diary.calendar",
                "memory.diary.create", "memory.diary.update", "memory.diary.pin",
                "memory.diary.delete", "memory.diary.delete.list",
                "memory.diary.delete.decide", "memory.diary.delete.withdraw",
                "memory.diary.owner.list", "memory.diary.owner.get",
                "memory.diary.owner.create", "memory.diary.owner.update", "memory.diary.owner.pin",
                "memory.diary.owner.delete", "memory.diary.owner.delete.list",
                "memory.diary.owner.delete.decide", "memory.diary.owner.delete.withdraw",
            }),
        ),
    }


def call(actor, cap, args, key=None):
    return registry.invoke(actor, cap, args, key)["data"]


def test_free_mood_create_update_clear_and_pinned_bootstrap(actors):
    created = call(actors["qiaosheng"], "memory.diary.create", {
        "original_title": "下雨天", "text": "听雨声写日记", "mood": "微凉但安心",
    }, "mood-create")
    assert created["mood"] == "微凉但安心"

    # Pin into bootstrap -> pinned carry includes title, written_date, mood, text, our_words
    call(actors["qiaosheng"], "memory.diary.pin", {"memory_id": created["memory_id"], "pinned": True}, "mood-pin")
    boot1 = bootstrap.get("jiaming", "estomago", profile="estomago")
    assert boot1["diaries"]["items"][0]["mood"] == "微凉但安心"
    snap1 = boot1["snapshot_id"]

    # Edit without mood preserves mood; editing mood invalidates bootstrap snapshot
    kept = call(actors["jiaming"], "memory.diary.update", {
        "memory_id": created["memory_id"], "expected_version": created["version"], "text": "听雨声写日记·修订",
    }, "mood-keep")
    assert kept["mood"] == "微凉但安心"

    updated = call(actors["qiaosheng"], "memory.diary.update", {
        "memory_id": created["memory_id"], "expected_version": kept["version"], "mood": "暖起来了",
    }, "mood-update")
    assert updated["mood"] == "暖起来了"
    boot2 = bootstrap.get("jiaming", "estomago", profile="estomago")
    assert boot2["snapshot_id"] != snap1
    assert boot2["diaries"]["items"][0]["mood"] == "暖起来了"

    cleared = call(actors["qiaosheng"], "memory.diary.update", {
        "memory_id": created["memory_id"], "expected_version": updated["version"], "mood": None,
    }, "mood-clear")
    assert cleared["mood"] is None


def test_symmetric_read_unread_and_owner_read_isolation(actors):
    # Qiaosheng writes -> read for qiaosheng, unread for jiaming
    qs_diary = call(actors["host"], "memory.diary.owner.create", {
        "original_title": "宿主用户新日记", "text": "今天去公园了",
    }, "ur-1")
    assert qs_diary["unread"] is False

    # Jiaming writes -> read for jiaming, unread for qiaosheng
    jm_diary = call(actors["jiaming"], "memory.diary.create", {
        "original_title": "char新日记", "text": "晚上散步",
    }, "ur-2")
    assert jm_diary["unread"] is False

    # Jiaming unread list sees only Qiaosheng's new diary
    jm_unread = call(actors["jiaming"], "memory.diary.list", {"unread_only": True})
    assert [it["memory_id"] for it in jm_unread["items"]] == [qs_diary["memory_id"]]

    # Qiaosheng (via owner.list) unread list sees only Jiaming's new diary
    qs_unread = call(actors["host"], "memory.diary.owner.list", {"unread_only": True})
    assert [it["memory_id"] for it in qs_unread["items"]] == [jm_diary["memory_id"]]

    notice = call(actors["jiaming"], "memory.diary.list", {"author": "qiaosheng", "references_only": True})["items"][0]
    assert notice["memory_id"] == qs_diary["memory_id"]
    assert set(notice) == {"memory_id", "version", "author", "created_at", "updated_at", "action"}
    assert notice["action"] == "create"
    assert len(call(actors["jiaming"], "memory.diary.list", {"unread_only": True})["items"]) == 1

    # Reading with mark_read=False (heartbeat bind) does NOT clear unread
    peek = call(actors["jiaming"], "memory.diary.get", {"memory_id": qs_diary["memory_id"], "mark_read": False})
    assert peek["unread"] is True
    assert len(call(actors["jiaming"], "memory.diary.list", {"unread_only": True})["items"]) == 1

    # Qiaosheng opening her own diary via owner.get does NOT mark it read for Jiaming!
    call(actors["host"], "memory.diary.owner.get", {"memory_id": qs_diary["memory_id"]})
    assert [it["memory_id"] for it in call(actors["jiaming"], "memory.diary.list", {"unread_only": True})["items"]] == [qs_diary["memory_id"]]

    # Jiaming reading Qiaosheng's diary marks it read for Jiaming
    got = call(actors["jiaming"], "memory.diary.get", {"memory_id": qs_diary["memory_id"]})
    assert got["unread"] is False
    assert call(actors["jiaming"], "memory.diary.list", {"unread_only": True})["items"] == []

    # Editing does NOT flip an already-read diary back to unread
    call(actors["host"], "memory.diary.owner.update", {
        "memory_id": qs_diary["memory_id"], "expected_version": got["version"], "text": "改了一句",
    }, "ur-edit")
    assert call(actors["jiaming"], "memory.diary.list", {"unread_only": True})["items"] == []

    # Qiaosheng reading Jiaming's diary via owner.get clears Qiaosheng's unread
    call(actors["host"], "memory.diary.owner.get", {"memory_id": jm_diary["memory_id"]})
    assert call(actors["host"], "memory.diary.owner.list", {"unread_only": True})["items"] == []

    notice = call(actors["jiaming"], "memory.diary.list", {"author": "qiaosheng", "references_only": True})["items"][0]
    assert notice["action"] == "update"
    call(actors["jiaming"], "memory.diary.update", {"memory_id": qs_diary["memory_id"],
         "expected_version": notice["version"], "text": "edited through the partner identity"}, "ref-edit")
    changes = call(actors["host"], "memory.diary.owner.list", {"author": "jiaming", "references_only": True})
    assert any(item["memory_id"] == qs_diary["memory_id"] and item["action"] == "update" for item in changes["items"])
    # Refreshing Jiaming's feed must not alert him to his own edit.
    assert call(actors["jiaming"], "memory.diary.list", {"author": "qiaosheng", "references_only": True})["items"][0] == notice


def test_symmetric_delete_lifecycle_and_pin_cleanup(actors):
    qs = call(actors["host"], "memory.diary.owner.create", {
        "original_title": "宿主用户的日记", "text": "自写正文", "mood": "平静",
    }, "del-c1")
    jm = call(actors["jiaming"], "memory.diary.create", {
        "original_title": "char的日记", "text": "char正文", "mood": "开心",
    }, "del-c2")
    call(actors["jiaming"], "memory.diary.pin", {"memory_id": qs["memory_id"], "pinned": True}, "del-p1")
    call(actors["jiaming"], "memory.diary.pin", {"memory_id": jm["memory_id"], "pinned": True}, "del-p2")

    # 1) Self-delete: Jiaming deletes own diary directly -> physically removed + pin cleared
    res_self = call(actors["jiaming"], "memory.diary.delete", {"memory_id": jm["memory_id"]}, "del-self-jm")
    assert res_self["deleted"] is True and res_self["status"] == "deleted"
    assert res_self["pin_summary"]["total"] == 1
    with pytest.raises(NotFound):
        diary.get(jm["memory_id"])
    # Replaying old create key after deletion yields OPERATION_REPLAY_STALE (not crash)
    with pytest.raises(StaleOperation) as stale_err:
        call(actors["jiaming"], "memory.diary.create", {
            "original_title": "char的日记", "text": "char正文", "mood": "开心",
        }, "del-c2")
    assert stale_err.value.code == "OPERATION_REPLAY_STALE"

    # 2) Deleting the other's diary requires reason and peer approval
    with pytest.raises(Forbidden) as no_reason:
        call(actors["jiaming"], "memory.diary.delete", {"memory_id": qs["memory_id"]}, "del-other-noreason")
    assert no_reason.value.code == "DIARY_DELETE_REASON_REQUIRED"

    req_res = call(actors["jiaming"], "memory.diary.delete", {
        "memory_id": qs["memory_id"], "reason": "重复写了一篇",
    }, "del-other-req")
    assert req_res["deleted"] is False and req_res["status"] == "pending_approval"
    req_id = req_res["request_id"]

    # Jiaming cannot approve his own request for Qiaosheng's diary
    with pytest.raises(Forbidden) as mismatch:
        call(actors["jiaming"], "memory.diary.delete.decide", {
            "request_id": req_id, "decision": "approve",
        }, "del-wrong-approver")
    assert mismatch.value.code == "OWNER_MISMATCH"

    # Qiaosheng sees pending request via owner.delete.list and rejects first
    pending = call(actors["host"], "memory.diary.owner.delete.list", {"status": "pending", "role": "approver"})
    assert [r["request_id"] for r in pending["items"]] == [req_id]
    rejected = call(actors["host"], "memory.diary.owner.delete.decide", {
        "request_id": req_id, "decision": "reject", "rejection_reason": "这篇我想留着",
    }, "del-reject")
    assert rejected["deleted"] is False and rejected["status"] == "rejected"
    assert diary.get(qs["memory_id"])["original_title"] == "宿主用户的日记"

    # Re-request -> Qiaosheng approves -> physically deleted + pin cleared
    req2 = call(actors["jiaming"], "memory.diary.delete", {
        "memory_id": qs["memory_id"], "reason": "确认合并了",
    }, "del-other-req2")
    approved = call(actors["host"], "memory.diary.owner.delete.decide", {
        "request_id": req2["request_id"], "decision": "approve",
    }, "del-approve")
    assert approved["deleted"] is True and approved["status"] == "approved"
    assert approved["pin_summary"]["total"] == 0
    with pytest.raises(NotFound):
        diary.get(qs["memory_id"])
    with db.formal() as conn:
        assert conn.execute("SELECT COUNT(*) FROM diary_pins WHERE memory_id=?", (qs["memory_id"],)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM diary_moods WHERE memory_id=?", (qs["memory_id"],)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM diary_reads WHERE memory_id=?", (qs["memory_id"],)).fetchone()[0] == 0


def test_diary_calendar_and_mcp_block_and_legacy_version_cleanup(actors):
    # Heartbeat-origin diary MUST still appear on calendar!
    hb_actor = replace(actors["jiaming"], origin_trigger="heartbeat")
    entry = call(hb_actor, "memory.diary.create", {
        "original_title": "心跳夜记", "text": "半夜醒来写的", "mood": "静谧",
    }, "cal-hb")
    wd = entry["written_date"]
    month = wd[:7]

    cal_month = call(actors["host"], "memory.diary.calendar", {"period": month})
    assert any(d["date"] == wd and d["total"] == 1 and d["jiaming"] == 1 for d in cal_month["days"])
    cal_day = call(actors["host"], "memory.diary.calendar", {"period": wd})
    assert len(cal_day["items"]) == 1
    assert cal_day["items"][0]["mood"] == "静谧"
    assert cal_day["items"][0]["original_title"] == "心跳夜记"

    # Legacy multi-version rows are wiped on in-place update
    with db.formal_write() as conn:
        conn.execute(
            "INSERT INTO memory_versions(memory_id, version_no, representation, authored_by,"
            " origin_kind, payload_hash, created_at, original_title, event_text, schema_version)"
            " VALUES(?, 99, 'full', 'jiaming', 'initial_hold', 'h', '2026-01-01T00:00:00Z', 'old', 'old', 2)",
            (entry["memory_id"],),
        )
    call(actors["jiaming"], "memory.diary.update", {
        "memory_id": entry["memory_id"], "expected_version": entry["version"], "text": "最新正文",
    }, "wipe-old-ver")
    with db.formal() as conn:
        count = conn.execute("SELECT COUNT(*) FROM memory_versions WHERE memory_id=?", (entry["memory_id"],)).fetchone()[0]
        assert count == 1

    # Owner & calendar capabilities remain blocked on MCP surface
    names = {t["name"] for t in mcp_adapter._tools_for(actors["host"])}
    assert not any("memory_diary_owner" in n for n in names)
    assert "mariposa_memory_diary_calendar" not in names
