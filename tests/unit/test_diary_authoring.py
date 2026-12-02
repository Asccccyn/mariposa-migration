"""双作者日记真实写链：临时 SQLite、能力分发、HTTP/MCP；无模型调用。"""
from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from mariposa import config, db
from mariposa.capabilities import mcp_adapter, registry
from mariposa.errors import MariposaError
from mariposa.identity import service as identity
from mariposa.memory import categories, diary, extras, service as memory
from tests.conftest import TOKENS


@pytest.fixture(autouse=True)
def no_embedding_provider(monkeypatch):
    monkeypatch.setattr(config, "SEMANTIC_PROVIDER", "disabled")


from uuid import uuid4


def call(actor, capability, arguments, key=None):
    return registry.invoke(actor, capability, arguments, key or uuid4().hex)["data"]


def create(actor, title="今天的日记", text="今天回忆过去", words=None, key=None):
    return call(actor, "memory.diary.create", {
        "original_title": title, "text": text,
        **({"our_words": words} if words is not None else {}),
    }, key)


def reject(actor, capability, arguments, code, key=None):
    with pytest.raises(MariposaError) as error:
        call(actor, capability, arguments, key)
    assert error.value.code == code


def word(spec):
    return {key: spec[key] for key in ("word_id", "speaker", "text") if key in spec}


def pin(actor, entry, pinned=True, key=None):
    return call(actor, "memory.diary.pin", {"memory_id": entry["memory_id"], "pinned": pinned}, key)


def test_both_authors_write_without_raw_and_cross_day_edit_keeps_identity_and_order(actors, monkeypatch):
    monkeypatch.setattr(diary, "_now", lambda: "2026-11-30T15:59:59+00:00")
    owner = create(actors["qiaosheng"], words=[{"speaker": "jiaming", "text": "不用原文也能留下的话"}])
    monkeypatch.setattr(diary, "_now", lambda: "2026-11-30T16:00:01+00:00")
    char = create(actors["jiaming"], title="过了午夜")
    assert owner["written_date"] == "2026-11-30"
    assert char["written_date"] == "2026-12-01"
    assert "source_ref" not in owner["our_words"][0]
    monkeypatch.setattr(extras, "_now", lambda: "2026-12-01T01:00:00+00:00")
    patch = {"memory_id": owner["memory_id"], "expected_version": owner["version"], "text": "宿主用户修订了这篇日记"}
    reject(actors["jiaming"], "memory.diary.update", patch, "OWNER_MISMATCH")
    edited = call(actors["qiaosheng"], "memory.diary.update", patch)
    assert (edited["author"], edited["created_at"], edited["written_date"], edited["memory_date"]) == (
        "qiaosheng", owner["created_at"], "2026-11-30", "2026-11-30")
    assert edited["edited_by"] == "qiaosheng"
    patch = {"memory_id": char["memory_id"], "expected_version": char["version"], "text": "char编辑自己的日记"}
    reject(actors["qiaosheng"], "memory.diary.update", patch, "OWNER_MISMATCH")
    call(actors["jiaming"], "memory.diary.update", patch)
    assert diary.get(char["memory_id"])["author"] == "jiaming"
    first = call(actors["jiaming"], "memory.diary.list", {"limit": 1})
    second = call(actors["jiaming"], "memory.diary.list", {"limit": 1, "cursor": first["next_cursor"]})
    assert [first["items"][0]["memory_id"], second["items"][0]["memory_id"]] == [char["memory_id"], owner["memory_id"]]
    with db.formal() as conn:
        assert conn.execute("SELECT COUNT(*) FROM memory_source_bindings").fetchone()[0] == 0
        assert conn.execute("SELECT actor_principal FROM audit_events WHERE event_type='memory.updated' AND resource_id=?",
                            (owner["memory_id"],)).fetchone()[0] == "qiaosheng"


def test_public_and_generic_write_paths_cannot_forge_author_date_or_empty_diary(actors):
    actor = actors["jiaming"]
    for forged in ({"author": "qiaosheng"}, {"memory_date": "2026-01-01"}, {"written_date": "2026-01-01"}):
        reject(actor, "memory.diary.create", {"original_title": "不可伪造", "text": "正文", **forged}, "SCHEMA_VIOLATION")
    base = {"original_title": "通用入口的日记", "text": "正文", "categories": ["diary"], "creation_mode": "contemporaneous"}
    for override in ({}, {"creation_mode": "retrospective", "memory_date": "2026-01-01"}, {"memory_date": "2026-01-01"}, {"occurred_start": "2026-01-01T00:00:00Z"}):
        reject(actor, "memory.hold", {**base, **override}, "SCHEMA_VIOLATION")
    entry = create(actor)
    update = {"memory_id": entry["memory_id"], "expected_version": entry["version"]}
    reject(actor, "memory.diary.update", {**update, "author": "qiaosheng"}, "SCHEMA_VIOLATION")
    reject(actor, "memory.diary.update", {**update, "memory_date": "2026-01-01"}, "SCHEMA_VIOLATION")
    reject(actor, "memory.update", {**update, "memory_date": None}, "DIARY_WRITE_REQUIRED")
    reject(actor, "memory.diary.update", {**update, "text": "  \n "}, "DIARY_TEXT_REQUIRED")
    assert diary.get(entry["memory_id"])["version"] == entry["version"]


def test_editing_words_reorders_removes_adds_and_rolls_back_foreign_word_ids(actors):
    actor = actors["qiaosheng"]
    entry = create(actor, words=[{"speaker": "qiaosheng", "text": "第一句"}, {"speaker": "jiaming", "text": "第二句"}])
    first, second = map(word, entry["our_words"])
    reordered = call(actor, "memory.diary.update", {
        "memory_id": entry["memory_id"], "expected_version": entry["version"], "our_words": [second, first],
    })
    assert [w["word_id"] for w in reordered["our_words"]] == [second["word_id"], first["word_id"]]
    replaced = call(actor, "memory.diary.update", {
        "memory_id": entry["memory_id"], "expected_version": reordered["version"],
        "our_words": [first, {"speaker": "jiaming", "text": "新的一句"}],
    })
    assert [(w["ordinal"], w["text"]) for w in replaced["our_words"]] == [(1, "第一句"), (2, "新的一句")]
    other = create(actor, words=[{"speaker": "qiaosheng", "text": "另一篇的话"}])
    reject(actor, "memory.diary.update", {
        "memory_id": entry["memory_id"], "expected_version": replaced["version"],
        "text": "这段正文不得半次写入", "our_words": [word(other["our_words"][0])],
    }, "INVALID_ARGUMENT")
    after = diary.get(entry["memory_id"])
    assert (after["version"], after["text"], after["our_words"]) == (replaced["version"], replaced["text"], replaced["our_words"])


def test_shared_pin_limits_are_by_author_and_char_can_use_all_ten_slots(actors):
    owner_entries = [create(actors["qiaosheng"], title=f"宿主用户日记{i}") for i in range(6)]
    char_entries = [create(actors["jiaming"], title=f"char日记{i}") for i in range(11)]
    for entry in owner_entries[:5]:
        pin(actors["jiaming"], entry)
    reject(actors["jiaming"], "memory.diary.pin", {"memory_id": owner_entries[5]["memory_id"], "pinned": True}, "DIARY_OWNER_PIN_LIMIT")
    for entry in char_entries[:5]:
        pin(actors["qiaosheng"], entry)
    assert pin(actors["jiaming"], owner_entries[0])["pin_summary"] == {"total": 10, "qiaosheng": 5, "limit": 10, "qiaosheng_limit": 5}
    reject(actors["qiaosheng"], "memory.diary.pin", {"memory_id": char_entries[5]["memory_id"], "pinned": True}, "DIARY_PIN_LIMIT")
    for entry in owner_entries[:5]:
        pin(actors["jiaming"], entry, False)
    for entry in char_entries[5:10]:
        pin(actors["qiaosheng"], entry)
    assert pin(actors["qiaosheng"], owner_entries[0], False)["pin_summary"]["total"] == 10
    page = call(actors["jiaming"], "memory.diary.list", {"pinned": True})
    assert len(page["items"]) == 10 and {e["author"] for e in page["items"]} == {"jiaming"}
    assert page["pin_summary"]["qiaosheng"] == 0
    reject(actors["jiaming"], "memory.diary.pin", {"memory_id": char_entries[10]["memory_id"], "pinned": True}, "DIARY_PIN_LIMIT")
    assert len(call(actors["qiaosheng"], "memory.diary.list", {"limit": 200})["items"]) == 17


def test_two_concurrent_pin_requests_cannot_both_take_the_tenth_slot(actors):
    entries = [create(actors["jiaming"], title=f"并发名额{i}") for i in range(11)]
    for entry in entries[:9]:
        pin(actors["qiaosheng"], entry)
    barrier = Barrier(2)

    def compete(entry):
        barrier.wait(timeout=5)
        try:
            pin(actors["qiaosheng"], entry)
            return "pinned"
        except MariposaError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = [future.result(timeout=10) for future in [executor.submit(compete, e) for e in entries[9:]]]
    assert sorted(results) == ["DIARY_PIN_LIMIT", "pinned"]
    assert call(actors["jiaming"], "memory.diary.list", {"pinned": True})["pin_summary"]["total"] == 10


def test_delete_pending_approval_and_category_changes_cannot_remove_a_diary(actors):
    # v46 allowed an ordinary bucket with a pending request to become a diary.
    # Obtain the request through its real API, then restore only the old classification.
    entry = call(actors["jiaming"], "memory.hold", {
        "original_title": "待处理的旧日记", "text": "日记正文", "categories": ["daily"],
        "creation_mode": "retrospective", "memory_date": "2026-01-01",
        "our_words": [{"speaker": "qiaosheng", "text": "日记里的话"}],
    })
    mid = entry["memory_id"]
    pending = call(actors["qiaosheng"], "memory.deletion.request", {
        "memory_id": mid, "reason": "升级前申请", "operation_id": "old-diary-request"})
    with db.formal() as conn:
        conn.execute("UPDATE memory_categories SET category='diary' WHERE memory_id=?", (mid,))
    entry = diary.get(mid)
    for selected in (True, False):
        pin(actors["qiaosheng"], entry, selected)
        reject(actors["jiaming"], "memory.deletion.direct", {"memory_id": mid}, "DIARY_DELETE_FORBIDDEN")
        reject(actors["qiaosheng"], "memory.deletion.request",
               {"memory_id": mid, "reason": "新申请", "operation_id": "new-diary-request"},
               "DIARY_DELETE_FORBIDDEN")
        reject(actors["jiaming"], "memory.deletion.decide",
               {"request_id": pending["request_id"], "decision": "approve"}, "DIARY_DELETE_FORBIDDEN")
        current = call(actors["qiaosheng"], "memory.diary.get", {"memory_id": mid})
        assert current["pinned"] is selected
        assert current["version"] == entry["version"] and current["our_words"] == entry["our_words"]
        assert current["text"] == entry["text"]
    for capability, args in (
        ("memory.categories.replace", {"memory_id": mid, "categories": ["daily"]}),
        ("memory.update", {"memory_id": mid, "expected_version": entry["version"], "categories": ["daily"]}),
    ):
        reject(actors["jiaming"], capability, args,
               "DIARY_WRITE_REQUIRED" if capability == "memory.update" else "DIARY_CATEGORY_IMMUTABLE")
    ordinary = call(actors["jiaming"], "memory.hold", {"original_title": "普通旧记忆", "text": "正文", "categories": ["daily"], "creation_mode": "retrospective", "memory_date": "2026-01-01"})
    reject(actors["jiaming"], "memory.categories.replace", {"memory_id": ordinary["memory_id"], "categories": ["diary"]}, "DIARY_CATEGORY_IMMUTABLE")
    with db.formal() as conn:
        with pytest.raises(MariposaError) as error:
            categories.remove(conn, mid, "diary", "jiaming")
        assert error.value.code == "DIARY_CATEGORY_IMMUTABLE"
    old_request = call(actors["qiaosheng"], "memory.deletion.get", {"request_id": pending["request_id"]})
    assert old_request["status"] == "pending"
    withdrawn = call(actors["qiaosheng"], "memory.deletion.withdraw", {"request_id": pending["request_id"]})
    assert withdrawn["status"] == "withdrawn" and diary.get(mid)["text"] == entry["text"]


def test_idempotent_writes_store_only_pointers_and_reject_old_content_or_pin_replay(actors):
    actor = actors["qiaosheng"]
    initial = {"original_title": "幂等日记", "text": "独特旧日记正文", "our_words": [{"speaker": "jiaming", "text": "独特旧话语"}]}
    entry = call(actor, "memory.diary.create", initial, "diary-create")
    assert call(actor, "memory.diary.create", initial, "diary-create")["memory_id"] == entry["memory_id"]
    update = {"memory_id": entry["memory_id"], "expected_version": 1, "text": "独特中间正文", "our_words": []}
    edited = call(actor, "memory.diary.update", update, "diary-edit")
    assert call(actor, "memory.diary.update", update, "diary-edit")["text"] == "独特中间正文"
    call(actor, "memory.diary.update", {"memory_id": entry["memory_id"], "expected_version": edited["version"], "text": "当前正本"}, "later-edit")
    reject(actor, "memory.diary.create", initial, "OPERATION_REPLAY_STALE", "diary-create")
    reject(actor, "memory.diary.update", update, "OPERATION_REPLAY_STALE", "diary-edit")
    pin(actor, entry, key="pin-then-cancel")
    pin(actors["jiaming"], entry, False)
    reject(actor, "memory.diary.pin", {"memory_id": entry["memory_id"], "pinned": True}, "OPERATION_REPLAY_STALE", "pin-then-cancel")
    with db.formal() as conn:
        receipts = [json.loads(row[0]) for row in conn.execute("SELECT result_ref FROM idempotency_records WHERE capability LIKE 'memory.diary.%' AND status='completed'")]
    assert receipts and all(set(receipt) <= {"memory_id", "version", "pinned"} for receipt in receipts)


def test_http_diary_receipt_can_confirm_after_shanghai_midnight(actors, monkeypatch):
    from mariposa.app import app
    path = "/api/capability/memory.diary.create"
    headers = {"Authorization": "Bearer " + TOKENS["qiaosheng"], "Idempotency-Key": "midnight-receipt"}
    args = {"original_title": "上海午夜", "text": "同一次保存"}
    with TestClient(app) as client:
        empty = client.post(path + "?diary_receipt=1", json={}, headers=headers)
        assert empty.json()["data"] == {"diary_operation_status": "unknown"}
        monkeypatch.setattr(diary, "_now", lambda: "2026-12-01T15:59:59+00:00")
        first = client.post(path, json={"arguments": args}, headers=headers)
        assert first.status_code == 200
        monkeypatch.setattr(diary, "_now", lambda: "2026-12-01T16:00:01+00:00")
        reply = client.post(path + "?diary_receipt=1", json={}, headers=headers)
        assert reply.status_code == 200
        assert reply.json()["data"] == first.json()["data"]
        assert reply.json()["data"]["written_date"] == "2026-12-01"
    assert len(call(actors["qiaosheng"], "memory.diary.list", {})["items"]) == 1


def test_rejected_update_key_cannot_commit_when_the_version_later_matches(actors):
    actor = actors["qiaosheng"]
    entry = create(actor)
    mid = entry["memory_id"]
    patch = {"memory_id": mid, "expected_version": 2, "text": "原操作正文"}
    reject(actor, "memory.diary.update", patch, "VERSION_CONFLICT", "rejected-version")
    call(actor, "memory.diary.update", {**patch, "expected_version": 1, "text": "另一笔修订"}, "independent-edit")
    with pytest.raises(MariposaError) as receipt:
        registry.diary_operation_receipt(actor, "memory.diary.update", "rejected-version")
    assert receipt.value.detail["diary_operation_status"] == "not_committed"
    reject(actor, "memory.diary.update", patch, "VERSION_CONFLICT", "rejected-version")
    assert diary.get(mid)["text"] == "另一笔修订"


def test_owner_host_capabilities_require_explicit_binding_even_on_replay_and_stay_off_mcp(actors):
    owner_caps = {f"memory.diary.owner.{action}" for action in ("create", "update", "pin")}
    public = {f"memory.diary.{action}" for action in ("list", "get", "create", "update", "pin")}
    with db.formal() as conn:
        conn.execute("UPDATE client_bindings SET entry_source='estomago_builtin',capabilities_allowlist=? WHERE binding_id='binding_jiaming'", (json.dumps(sorted(owner_caps | public)),))
    host = identity.authenticate(TOKENS["jiaming"])
    args = {"original_title": "用户从est写日记", "text": "我的正文"}
    saved = call(host, "memory.diary.owner.create", args, "owner-host-op")
    assert saved["author"] == "qiaosheng"
    assert call(host, "memory.diary.owner.create", args, "owner-host-op")["author"] == "qiaosheng"
    for untrusted in (actors["jiaming"], replace(host, capabilities_allowlist=None), replace(host, entry_source="claude_chat")):
        reject(untrusted, "memory.diary.owner.create", args, "DIARY_OWNER_HOST_REQUIRED", "owner-host-op")
    reject(replace(host, capabilities_allowlist=frozenset(public)), "memory.diary.owner.create", args, "FORBIDDEN")
    names = {tool["name"] for tool in mcp_adapter._tools_for(host)}
    assert {"mariposa_" + name.replace(".", "_") for name in public} <= names
    assert not any("memory_diary_owner" in name for name in names)
    from mariposa.app import app
    with TestClient(app) as client:
        for name in ("memory.diary.owner.create", "mariposa_memory_diary_owner_create"):
            result = client.post("/mcp", headers={"Authorization": "Bearer " + TOKENS["jiaming"]}, json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args},
            })
            assert result.json()["error"]["code"] == -32002
    assert len(call(host, "memory.diary.list", {} )["items"]) == 1


@pytest.mark.parametrize("action", ["create", "update", "pin"])
def test_failed_diary_receipt_rolls_back_and_concurrent_retries_commit_once(actors, action):
    actor = actors["jiaming"]
    cap = "memory.diary." + action
    entry = create(actor) if action != "create" else None
    if action == "create":
        args = {"original_title": "重试", "text": "一次写入", "our_words": [{"speaker": "jiaming", "text": "一句话"}]}
    elif action == "update":
        args = {"memory_id": entry["memory_id"], "expected_version": 1, "text": "一次修订",
                "our_words": [{"speaker": "qiaosheng", "text": "一条新话语"}]}
    else:
        args = {"memory_id": entry["memory_id"], "pinned": True}
    with db.formal() as conn:
        for event in ("INSERT", "UPDATE"):
            conn.execute(f"CREATE TRIGGER fail_receipt_{event} BEFORE {event} ON idempotency_records"
                         f" WHEN NEW.capability='{cap}' AND NEW.status='completed'"
                         " BEGIN SELECT RAISE(ABORT, 'receipt disk fault'); END")
    try:
        with pytest.raises(sqlite3.IntegrityError, match="receipt disk fault"):
            call(actor, cap, args, "interrupted-save")
        if entry is None:
            assert call(actor, "memory.diary.list", {})["items"] == []
        else:
            assert call(actor, "memory.diary.get", {"memory_id": entry["memory_id"]}) == entry
        with db.formal() as conn:
            assert not conn.execute("SELECT 1 FROM idempotency_records WHERE idempotency_key='t:interrupted-save'").fetchone()
            assert conn.execute("SELECT COUNT(*) FROM memory_our_words").fetchone()[0] == 0
    finally:
        with db.formal() as conn:
            conn.execute("DROP TRIGGER fail_receipt_INSERT")
            conn.execute("DROP TRIGGER fail_receipt_UPDATE")

    barrier = Barrier(2)

    def confirm():
        barrier.wait(timeout=5)
        return registry.invoke(actor, cap, args, "interrupted-save")

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(confirm) for _ in range(2)]
        replies = [future.result(timeout=10) for future in futures]
    assert sum(bool(reply.get("idempotent_replay")) for reply in replies) == 1
    assert replies[0]["data"] == replies[1]["data"]
    current = diary.get(replies[0]["data"]["memory_id"])
    assert current["version"] == (2 if action == "update" else 1)
    assert current["pinned"] is (action == "pin")
    assert len(current["our_words"]) == (0 if action == "pin" else 1)
    assert len(call(actor, "memory.diary.list", {})["items"]) == 1


def test_pre_atomic_running_diary_key_never_recreates_a_committed_entry(actors):
    actor = actors["qiaosheng"]
    payload = {"original_title": "旧版本保存", "text": "回执未完成"}
    entry = call(actor, "memory.diary.create", payload)
    with db.formal() as conn:
        # Persisted v47 state after the old writer stopped between its two commits.
        conn.execute("INSERT INTO idempotency_records(principal_id,capability,idempotency_key,"
                     " payload_hash,status,result_ref,created_at)"
                     " VALUES(?, 'memory.diary.create', 't:old-save', ?, 'running', NULL, datetime('now','-5 minutes'))",
                     (actor.principal_id, memory.canonical_hash(payload)))
    reject(actor, "memory.diary.create", payload, "OUTCOME_UNKNOWN", "old-save")
    assert [item["memory_id"] for item in call(actor, "memory.diary.list", {})["items"]] == [entry["memory_id"]]


def test_mcp_diary_create_requires_a_key_and_replays_the_same_diary(actors):
    from mariposa.app import app
    cap = "mariposa_memory_diary_create"
    headers = {"Authorization": "Bearer " + TOKENS["jiaming"]}
    with TestClient(app) as client:
        def rpc(method, params):
            return client.post("/mcp", headers=headers, json={
                "jsonrpc": "2.0", "id": 1, "method": method, "params": params}).json()["result"]

        tool = next(t for t in rpc("tools/list", {})["tools"] if t["name"] == cap)
        assert tool["annotations"]["idempotentHint"] and "idempotency_key" in tool["inputSchema"]["required"]

        def create_mcp(args, **transport):
            result = rpc("tools/call", {"name": cap, "arguments": args, **transport})
            return json.loads(result["content"][0]["text"])

        payload = {"original_title": "直连日记", "text": "临时正文"}
        assert create_mcp(payload)["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"
        keyed = {**payload, "idempotency_key": "one-save"}
        first = create_mcp(keyed)["data"]
        assert create_mcp(keyed)["data"]["memory_id"] == first["memory_id"]
        assert create_mcp(payload, _client_idempotency_key="one-save")["data"]["memory_id"] == first["memory_id"]
        assert create_mcp({**keyed, "text": "不同内容"})["error"]["code"] == "IDEMPOTENCY_CONFLICT"
        assert create_mcp(keyed, _client_idempotency_key="different")["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    assert len(call(actors["jiaming"], "memory.diary.list", {})["items"]) == 1

def test_withdraw_and_self_delete_return_the_same_business_receipt_on_first_success_and_replay(actors):
    owner, peer = actors["qiaosheng"], actors["jiaming"]
    item = create(owner)
    request = call(peer, "memory.diary.delete", {"memory_id": item["memory_id"], "reason": "合成申请"}, "request")
    args = {"request_id": request["request_id"]}
    first = call(peer, "memory.diary.delete.withdraw", args, "withdraw")
    assert first["deleted"] is False and first["status"] == first["request"]["status"] == "withdrawn"
    assert registry.diary_operation_receipt(peer, "memory.diary.delete.withdraw", "withdraw")["data"] == first
    own = call(owner, "memory.diary.delete", {"memory_id": item["memory_id"]}, "self")
    assert own["author"] == "qiaosheng" and own["deleted"] is True
    assert registry.diary_operation_receipt(owner, "memory.diary.delete", "self")["data"] == own


def test_delete_request_pages_and_exact_lookup_follow_the_same_participant_scope(actors, monkeypatch):
    owner, other = actors["qiaosheng"], actors["jiaming"]
    mid = create(owner)["memory_id"]
    monkeypatch.setattr(diary, "_now", lambda: "2026-12-01T12:00:00+00:00")
    ids = []
    for i in range(3):
        req = call(other, "memory.diary.delete", {"memory_id": mid, "reason": str(i)})
        ids.append(req["request_id"])
        call(other, "memory.diary.delete.withdraw", {"request_id": req["request_id"]})
    first = call(owner, "memory.diary.delete.list", {"role": "approver", "limit": 2})
    last = call(owner, "memory.diary.delete.list", {"role": "approver", "limit": 2, "cursor": first["next_cursor"]})
    assert [item["request_id"] for item in first["items"] + last["items"]] == sorted(ids, reverse=True)
    assert last["next_cursor"] is None
    call(owner, "memory.diary.delete", {"memory_id": mid})
    exact = call(other, "memory.diary.delete.list", {"request_id": ids[0], "role": "requester"})
    assert [(item["status"], item["deleted"]) for item in exact["items"]] == [("withdrawn", True)]
    assert call(owner, "memory.diary.delete.list", {"request_id": ids[0], "role": "requester"})["items"] == []
