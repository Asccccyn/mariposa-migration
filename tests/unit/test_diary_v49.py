"""Diary remediation at the capability boundary and across historical schema upgrades."""

import json
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from mariposa import config, db, schema
from mariposa.bootstrap import service as bootstrap
from mariposa.capabilities import registry
from mariposa.errors import Forbidden, StaleOperation
from tests.conftest import TOKENS
from tests.unit.test_hold_domain_op import _hold_args, seeded


from uuid import uuid4


def call(actor, capability, args, key=None):
    return registry.invoke(actor, capability, args, key or uuid4().hex)["data"]


def hold_bound(data, key):
    msg = data["members"](0)[0]["source_message_id"]
    args = _hold_args(
        data,
        "hold-" + key,
        categories=["daily"],
        creation_mode="contemporaneous",
        our_words=[{"speaker": "qiaosheng", "text": "第一句", "source_ref": "source_msg:" + msg}],
    )
    args.pop("memory_date")
    args["event_source_ranges"] = args.pop("source_selections")
    return call(data["actors"]["jiaming"], "memory.hold", args)["memory_id"]


def binding_counts(conn, mid):
    return tuple(
        conn.execute(
            "SELECT COUNT(*) FROM memory_source_bindings b " + join + " WHERE b.memory_id=?", (mid,)
        ).fetchone()[0]
        for join in (
            "",
            "JOIN memory_source_binding_members x USING(binding_id)",
            "JOIN memory_source_spans x USING(binding_id)",
        )
    )


def test_v49_detaches_only_diaries_and_backfills_only_known_authors(monkeypatch, tmp_path, request):
    monkeypatch.setattr(config, "FORMAL_DB", tmp_path / "prev.sqlite3")
    with monkeypatch.context() as old:
        old.setattr(schema, "FORMAL_MIGRATIONS", [m for m in schema.FORMAL_MIGRATIONS if m[0] <= 48])
        data = request.getfixturevalue("seeded")
        diary, regular = (hold_bound(data, c) for c in ("diary", "daily"))
        with db.formal_write() as conn:
            # Reproduce the v48 on-disk shape of a diary with a source binding.
            conn.execute("UPDATE memory_categories SET category='diary' WHERE memory_id=?", (diary,))
            conn.execute("UPDATE memories SET memory_date='2000-01-01',occurred_start='2000-01-01T00:00:00Z'"
                         " WHERE memory_id=?", (diary,))
            conn.execute("INSERT INTO memory_moods(memory_id,mood_text,author,captured_at,evidence_state)"
                         " VALUES(?,?,'jiaming','2026-11-30T08:00:00Z','contemporaneous')", (diary, "保留原心情文字"))
            conn.executemany("INSERT INTO memory_mood_tags(memory_id,tag) VALUES(?,?)",
                             [(diary, "旧日记标签"), (regular, "普通记忆标签")])
        jm, qs = data["actors"]["jiaming"], data["actors"]["qiaosheng"]
        other = call(qs, "memory.diary.create", {"original_title": "另一本", "text": "合成"})["memory_id"]
        call(qs, "memory.diary.pin", {"memory_id": diary, "pinned": True})
        original = call(jm, "memory.diary.get", {"memory_id": diary, "mark_read": False})
        call(qs, "memory.diary.get", {"memory_id": diary})
        with db.formal() as conn:
            # v46 diaries entered v48 with no author read row. A later real peer read must survive.
            conn.execute("DELETE FROM diary_reads WHERE memory_id=? AND reader_principal='jiaming'", (diary,))
            peer_read = conn.execute(
                "SELECT read_at FROM diary_reads WHERE memory_id=? AND reader_principal='qiaosheng'", (diary,)
            ).fetchone()[0]
            old_counts = binding_counts(conn, diary)
            assert min(old_counts) > 0 and old_counts == binding_counts(conn, regular)
            messages = [
                tuple(r) for r in conn.execute("SELECT id,text,content_hash FROM source_messages ORDER BY id")
            ]
    schema.migrate()
    schema.migrate()
    with db.formal() as conn:
        assert binding_counts(conn, diary) == (0, 0, 0)
        assert binding_counts(conn, regular) == old_counts
        assert messages == [
            tuple(r) for r in conn.execute("SELECT id,text,content_hash FROM source_messages ORDER BY id")
        ]
        assert (
            conn.execute(
                "SELECT source_binding_version FROM memory_our_words WHERE memory_id=?", (diary,)
            ).fetchone()[0]
            == 1
        )
        assert conn.execute(
            "SELECT source_ref FROM memory_our_words WHERE memory_id=?", (regular,)
        ).fetchone()[0]
        assert (
            conn.execute(
                "SELECT read_at FROM diary_reads WHERE memory_id=? AND reader_principal='qiaosheng'", (diary,)
            ).fetchone()[0]
            == peer_read
        )
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        assert tuple(conn.execute("SELECT memory_date,occurred_start FROM memories WHERE memory_id=?",
                                  (diary,)).fetchone()) == (original["written_date"], None)
        assert conn.execute("SELECT tag FROM memory_mood_tags WHERE memory_id=?", (diary,)).fetchone() is None
        assert conn.execute("SELECT tag FROM memory_mood_tags WHERE memory_id=?", (regular,)).fetchone()[0] == "普通记忆标签"
    current = call(jm, "memory.diary.get", {"memory_id": diary, "mark_read": False})
    assert current["unread"] is False and current["pinned"] is True
    assert current["mood"] == "保留原心情文字"
    for field in ("text", "author", "version", "created_at", "written_date"):
        assert current[field] == original[field]
    word = current["our_words"][0]
    assert "source_ref" not in word
    assert (word["word_id"], word["speaker"], word["text"]) == tuple(
        original["our_words"][0][k] for k in ("word_id", "speaker", "text")
    )
    assert call(jm, "memory.diary.get", {"memory_id": other, "mark_read": False})["unread"] is True
    # The old generic hold had no diary.created audit row. The newly backfilled
    # creation identity must still resolve after the canonical bucket is gone.
    ref_args = {"references_only": True, "author": "jiaming"}
    fact = next(r for r in call(qs, "memory.diary.list", ref_args)["items"] if r["memory_id"] == diary)
    call(jm, "memory.diary.delete", {"memory_id": diary})
    after = [r for r in call(qs, "memory.diary.list", ref_args)["items"] if r["memory_id"] == diary]
    assert after == [{**fact, "deleted_by": "jiaming"}] and fact["created_at"] == original["created_at"]



@pytest.mark.parametrize("approved", [False, True])
def test_diary_deletion_and_ordinary_bucket_relation_guard(seeded, approved):
    jm, qs = seeded["actors"]["jiaming"], seeded["actors"]["qiaosheng"]
    diary = call(jm, "memory.diary.create", {"original_title": "待删日记", "text": "合成"})["memory_id"]
    regular = hold_bound(seeded, "daily")
    from mariposa.source import binding
    with pytest.raises(Forbidden) as source:
        binding.bind(jm.principal_id, diary, "unused", "unused", "unused")
    assert source.value.code == "DIARY_SOURCE_FORBIDDEN"
    call(qs, "memory.diary.pin", {"memory_id": diary, "pinned": True})
    with pytest.raises(Forbidden) as guard:
        call(
            qs,
            "memory.deletion.request",
            {"memory_id": diary, "reason": "合成", "operation_id": "regular-route"},
        )
    assert guard.value.code == "DIARY_DELETE_FORBIDDEN"
    if approved:
        req = call(qs, "memory.diary.delete", {"memory_id": diary, "reason": "合成"}, "apply")
        result = call(
            jm,
            "memory.diary.delete.decide",
            {"request_id": req["request_id"], "decision": "approve"},
            "answer",
        )
        replay = call(qs, "memory.diary.delete", {"memory_id": diary, "reason": "合成"}, "apply")
        assert replay["status"] == replay["request"]["status"] == "approved" and replay["deleted"]
    else:
        result = call(jm, "memory.diary.delete", {"memory_id": diary}, "self")
    assert result["deleted"] and result["pin_summary"]["total"] == 0
    from mariposa.errors import DeleteBlocked

    with pytest.raises(DeleteBlocked):
        call(jm, "memory.deletion.direct", {"memory_id": regular})
    with db.formal() as conn:
        assert min(binding_counts(conn, regular)) > 0 and binding_counts(conn, diary) == (0, 0, 0)
        assert conn.execute("SELECT COUNT(*) FROM source_messages").fetchone()[0] == 3
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_unknown_legacy_author_cannot_be_treated_as_owner_or_approved_by_proxy(actors):
    qs, jm = actors["qiaosheng"], actors["jiaming"]
    mid = call(qs, "memory.diary.create", {"original_title": "历史", "text": "原稿"})["memory_id"]
    req = call(jm, "memory.diary.delete", {"memory_id": mid, "reason": "重复"}, "old-pending")
    # A v48 pending request could have qiaosheng recorded as the approver for an offline import.
    with db.formal() as conn:
        conn.execute("UPDATE memory_versions SET authored_by='offline_v17' WHERE memory_id=?", (mid,))
    for who, cap, args in (
        (qs, "delete", {"memory_id": mid}),
        (jm, "delete", {"memory_id": mid, "reason": "合成"}),
        (qs, "delete.decide", {"request_id": req["request_id"], "decision": "approve"}),
    ):
        with pytest.raises(Forbidden) as error:
            call(who, "memory.diary." + cap, args)
        assert error.value.code == "DIARY_AUTHOR_UNKNOWN"
    assert (
        call(jm, "memory.diary.delete.withdraw", {"request_id": req["request_id"]})["status"] == "withdrawn"
    )
    assert call(qs, "memory.diary.get", {"memory_id": mid})["author"] == "unknown"


def test_pagination_survives_deleted_anchor_and_calendar_requires_host(actors):
    qs = actors["qiaosheng"]
    for title in ("甲", "乙", "丙"):
        call(qs, "memory.diary.create", {"original_title": title, "text": title})
    first = call(qs, "memory.diary.list", {"limit": 1})
    legacy = {k: v for k, v in first["next_cursor"].items() if k != "created_at"}
    following = call(qs, "memory.diary.list", {"cursor": legacy})
    call(qs, "memory.diary.delete", {"memory_id": first["items"][0]["memory_id"]})
    assert call(qs, "memory.diary.list", {"cursor": first["next_cursor"]})["items"] == following["items"]
    cap = "memory.diary.calendar"
    for person in (
        qs,
        actors["jiaming"],
        replace(actors["jiaming"], entry_source="estomago_builtin", capabilities_allowlist=None),
    ):
        assert cap not in {c["name"] for c in registry.list_capabilities(person)}
        with pytest.raises(Forbidden):
            call(person, cap, {"period": "2026-11"})
    host = replace(
        actors["jiaming"], entry_source="estomago_builtin", capabilities_allowlist=frozenset({cap})
    )
    assert cap in {c["name"] for c in registry.list_capabilities(host)}
    assert "days" in call(host, cap, {"period": "2026-11"})


def test_legacy_mood_paging_and_dedicated_mood_edit(actors):
    jm = actors["jiaming"]
    args = {
        "original_title": "心情",
        "text": "日记",
    }
    with pytest.raises(Forbidden) as long:
        call(jm, "memory.diary.create", {**args, "mood": "晴" * 201})
    assert long.value.code == "SCHEMA_VIOLATION"
    mid = call(jm, "memory.diary.create", args)["memory_id"]
    with pytest.raises(Forbidden) as legacy_write:
        call(jm, "memory.mood.update", {"memory_id": mid, "mood": {"text": "晴"}})
    assert legacy_write.value.code == "DIARY_WRITE_REQUIRED"
    legacy = "🌦晴" * 5200
    with db.formal() as conn:
        conn.execute("INSERT INTO memory_moods(memory_id,mood_text,author,captured_at,evidence_state)"
                     " VALUES(?,?,'jiaming','2026-11-30T08:00:00Z','contemporaneous')", (mid, legacy))
    call(jm, "memory.diary.pin", {"memory_id": mid, "pinned": True})
    first = bootstrap.get("jiaming", "estomago", "estomago")
    section = first["diaries"]
    if not section["items"]:
        section = bootstrap.next_page(
            "jiaming", "estomago", first["snapshot_id"], section["next_cursor"], "diaries"
        )
    row = section["items"][0]
    text = row["mood"]
    cursor = row["mood_next"]
    while cursor:
        assert cursor["offset"] == len(text)
        page = bootstrap.next_page("jiaming", "estomago", first["snapshot_id"], cursor, "memory_item")
        text += page["content"]
        cursor = page["next_cursor"]
    assert text == legacy

    before = call(jm, "memory.diary.get", {"memory_id": mid})
    call(jm, "memory.diary.update", {"memory_id": mid, "expected_version": before["version"], "mood": "起风"})
    revised = call(jm, "memory.diary.get", {"memory_id": mid})
    assert revised["version"] == before["version"] + 1
    assert revised["mood"] == "起风"
    call(jm, "memory.diary.update", {"memory_id": mid, "expected_version": revised["version"], "mood": ""})
    assert not call(jm, "memory.diary.get", {"memory_id": mid}).get("mood")


def test_mcp_unread_projection_and_deleted_terminal_state(actors):
    from mariposa.app import app

    peer = call(
        actors["qiaosheng"],
        "memory.diary.create",
        {
            "original_title": "对方",
            "text": "选读正文",
            "mood": "晴",
            "our_words": [{"speaker": "jiaming", "text": "合成"}],
        },
    )
    with TestClient(app) as client:

        def rpc(action, args):
            result = client.post(
                "/mcp",
                headers={"Authorization": "Bearer " + TOKENS["jiaming"]},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "mariposa_memory_diary_" + action, "arguments": args},
                },
            )
            return json.loads(result.json()["result"]["content"][0]["text"])

        args = {"original_title": "自己的", "text": "合成", "idempotency_key": "mcp-save"}
        own = rpc("create", args)["data"]
        listed = rpc("list", {})["data"]
        assert [r["memory_id"] for r in listed["items"]] == [peer["memory_id"]]
        assert set(listed["items"][0]) == {"memory_id", "original_title", "written_date", "author"}
        opened = rpc("get", {"memory_id": peer["memory_id"]})["data"]
        assert set(opened) == {"memory_id", "version", "text", "mood", "our_words"}
        assert set(opened["our_words"][0]) == {"word_id", "speaker", "text"}
        assert rpc("list", {})["data"]["items"] == []
        assert len(rpc("list", {"unread_only": False})["data"]["items"]) == 2
        first_req = rpc(
            "delete",
            {"memory_id": peer["memory_id"], "reason": "重复申请检查", "idempotency_key": "mcp-req-1"},
        )["data"]
        dup_req = rpc(
            "delete",
            {"memory_id": peer["memory_id"], "reason": "第二次申请", "idempotency_key": "mcp-req-2"},
        )
        assert dup_req["ok"] is False
        assert dup_req["error"]["code"] == "CONFLICT"
        assert dup_req["error"]["detail"]["request_id"] == first_req["request_id"]
        rpc("delete", {"memory_id": own["memory_id"], "idempotency_key": "mcp-delete"})
        assert rpc("create", args)["error"]["detail"]["deleted"] is True
