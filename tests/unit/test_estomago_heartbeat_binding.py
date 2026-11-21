"""The existing est service identity can page memories over HTTP for heartbeats."""
from __future__ import annotations

import json
import sys

from fastapi.testclient import TestClient

from mariposa import db
from mariposa.app import app
from mariposa.identity import service as identity
from scripts import issue_estomago_hold_token as issue
from scripts import update_estomago_builtin_allowlist as update
from tests.conftest import TOKENS
from tests.integration.test_api import call
from tests.integration.test_mcp import rpc


def test_issued_binding_grants_paged_read_without_mcp_expansion(actors, monkeypatch):
    credential = []

    def copy_fixture_token(command, *, input, check):
        assert command == ["pbcopy"]
        assert check
        credential.append(input.decode())

    with monkeypatch.context() as sandbox:
        sandbox.setattr(issue.subprocess, "run", copy_fixture_token)
        assert issue.main() == 0
    [token] = credential
    principal = identity.authenticate(token)
    assert principal.principal_id == "jiaming"
    assert principal.entry_source == "estomago_builtin"
    assert principal.capabilities_allowlist == frozenset(update.ALLOWLIST)

    with TestClient(app) as client:
        ids = set()
        for index in (1, 2):
            created = call(client, "jiaming", "memory.hold", {
                "text": f"心跳合成记忆 {index}",
                "original_title": f"候选 {index}",
                "categories": ["sweet"],
                "creation_mode": "retrospective",
                "memory_date": "2026-11-20",
            })
            assert created.status_code == 200
            ids.add(created.json()["data"]["memory_id"])

        auth = {"Authorization": f"Bearer {token}"}
        with db.formal() as conn:
            view_receipts = conn.execute("SELECT count(*) FROM memory_view_receipts").fetchone()[0]
        first = client.post("/api/capability/memory.list", headers=auth, json={"arguments": {"limit": 1}})
        assert first.status_code == 200
        page = first.json()["data"]
        cursor = page["next_cursor"]
        assert set(cursor) == {"memory_date", "memory_id"}
        second = client.post("/api/capability/memory.list", headers=auth,
                             json={"arguments": {"limit": 1, "cursor": cursor}})
        assert second.status_code == 200
        last_page = second.json()["data"]
        assert last_page["next_cursor"] is None
        assert {item["memory_id"] for item in page["items"] + last_page["items"]} == ids
        assert all(item["version"] == 1 for item in page["items"] + last_page["items"])
        with db.formal() as conn:
            assert conn.execute("SELECT count(*) FROM memory_view_receipts").fetchone()[0] == view_receipts

        result = client.post("/mcp", headers=auth, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).json()
        assert "mariposa_memory_list" not in {tool["name"] for tool in result["result"]["tools"]}
        for name in ("mariposa_memory_list", "memory.list"):
            rejected = client.post("/mcp", headers=auth, json={
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": name, "arguments": {"limit": 1}},
            })
            assert rejected.json()["error"]["code"] == -32002

        other = rpc(client, "/mcp", "tools/list", "jiaming").json()
        assert "mariposa_memory_list" in {tool["name"] for tool in other["result"]["tools"]}


def test_update_grants_only_active_jiaming_builtins(actors, monkeypatch, tmp_path):
    previous = json.dumps([name for name in update.ALLOWLIST if name != "memory.list"])
    excluded = (
        ("surface-fixture", "jiaming", "estomago_surface", 0),
        ("revoked-fixture", "jiaming", "estomago_builtin", 1),
        ("another-principal-fixture", "qiaosheng", "estomago_builtin", 0),
    )
    with db.formal() as conn:
        conn.execute("UPDATE client_bindings SET entry_source=?,capabilities_allowlist=? WHERE binding_id='binding_jiaming'",
                     ("estomago_builtin", previous))
        for binding_id, principal, entry_source, revoked in excluded:
            conn.execute(
                "INSERT INTO client_bindings(binding_id,token_hash,principal_id,entry_source,revoked,capabilities_allowlist,created_at)"
                " VALUES(?,?,?,?,?,?,datetime('now'))",
                (binding_id, identity._hash_token("only-fixture:" + binding_id), principal, entry_source, revoked, previous),
            )

    monkeypatch.setattr(update, "__file__", str(tmp_path / "update_estomago_builtin_allowlist.py"))
    monkeypatch.setattr(sys, "argv", ["update_estomago_builtin_allowlist.py"])
    assert "memory.list" not in identity.authenticate(TOKENS["jiaming"]).capabilities_allowlist
    assert update.main() == 0
    assert "memory.list" in identity.authenticate(TOKENS["jiaming"]).capabilities_allowlist
    with db.formal() as conn:
        for binding_id, *_ in excluded:
            row = conn.execute("SELECT capabilities_allowlist FROM client_bindings WHERE binding_id=?", (binding_id,)).fetchone()
            assert row[0] == previous
    [backup] = tmp_path.glob("allowlist-backup-*.json")
    assert json.loads(backup.read_text()) == {"binding_jiaming": previous}
