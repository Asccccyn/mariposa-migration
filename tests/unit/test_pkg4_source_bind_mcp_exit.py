"""Binding retirement at the model transport, with the real domain paths kept."""
from __future__ import annotations

import json

from fastapi.testclient import TestClient

from mariposa import db
from mariposa.app import app
from scripts.update_estomago_builtin_allowlist import ALLOWLIST
from tests.integration.test_api import call
from tests.integration.test_mcp import rpc
from tests.unit.test_hold_domain_op import _hold_args, seeded  # noqa: F401 (fixture)


def test_model_mcp_cannot_write_memory_source_bindings(seeded):
    with db.formal() as conn:
        conn.execute("UPDATE client_bindings SET entry_source='estomago_builtin',"
                     " capabilities_allowlist=? WHERE binding_id='binding_jiaming'",
                     (json.dumps(ALLOWLIST),))

    with TestClient(app) as client:
        tools = rpc(client, "/mcp", "tools/list", "jiaming").json()["result"]["tools"]
        by_name = {tool["name"]: tool for tool in tools}
        assert not {"mariposa_source_binding_bind", "mariposa_source_binding_correct"} & by_name.keys()
        hold_fields = by_name["mariposa_memory_hold"]["inputSchema"]["properties"]
        assert not {"source_selections", "event_source_ranges"} & hold_fields.keys()
        assert "source_selections" in by_name["mariposa_episode_apply"]["inputSchema"]["properties"]

        def model(name, arguments):
            return rpc(client, "/mcp", "tools/call", "jiaming", {
                "name": name, "arguments": arguments,
            }).json()

        def result(name, arguments, *, error=False):
            out = model(name, arguments)["result"]
            assert out["isError"] is error, out
            return json.loads(out["content"][0]["text"])

        plain = _hold_args(seeded, op="mcp-plain")
        selections = plain.pop("source_selections")
        held = result("mariposa_memory_hold", plain)["data"]
        assert held["saved"] is True
        mid = held["memory_id"]
        [first] = seeded["members"](0)
        [second] = seeded["members"](1)
        manual = {"memory_id": mid, "conversation_id": seeded["conv_id"],
                  "start_message_id": first["source_message_id"],
                  "end_message_id": first["source_message_id"]}
        managed = call(client, "qiaosheng", "source.binding.bind", manual)
        assert managed.status_code == 200, managed.json()
        bid = managed.json()["data"]["binding_id"]

        other = {**manual, "start_message_id": second["source_message_id"],
                 "end_message_id": second["source_message_id"]}
        correction = {"binding_id": bid, "correction_action": "remove_wrong_binding",
                      "operation_id": "mcp-remove"}
        replace = {"binding_id": bid, "correction_action": "replace_wrong_binding",
                   "operation_id": "mcp-replace",
                   "replacement": {k: v for k, v in other.items() if k != "memory_id"}}
        assert model("mariposa_source_binding_bind", other)["error"]["code"] == -32002
        assert model("mariposa_source_binding_correct", correction)["error"]["code"] == -32002
        assert model("source.binding.correct", replace)["error"]["code"] == -32002
        for field in ("source_selections", "event_source_ranges"):
            attack = {**plain, "operation_id": f"mcp-{field}", field: selections}
            out = result("mariposa_memory_hold", attack, error=True)
            assert out["error"]["code"] == "MCP_HOLD_SOURCE_BINDING_RETIRED"

        with db.formal() as conn:
            assert conn.execute("SELECT count(*) FROM memories").fetchone()[0] == 1
            assert [row[0] for row in conn.execute("SELECT binding_id FROM memory_source_bindings")] == [bid]

        quoted = result("mariposa_memory_update", {
            "memory_id": mid, "expected_version": 1,
            "our_words_add": [{"text": "第一句", "source_ref": "source_msg:" + first["source_message_id"]}],
        })["data"]
        assert len(quoted["word_ids"]) == 1
        episode = result("mariposa_episode_apply", {
            "action": "start", "scope_id": "primary", "reason_code": "tracking_requested",
            "label": "合成事件线", "source_selections": selections,
        })["data"]
        assert episode["state"] == "OPEN"
        detail = result("mariposa_episode_get", {"episode_id": episode["episode_id"]})["data"]
        assert detail["source_selections"][0]["members"][0] == first

        removed = call(client, "qiaosheng", "source.binding.correct",
                       {**correction, "operation_id": "owner-remove"})
        assert removed.status_code == 200, removed.json()
        assert removed.json()["data"]["removed_binding_id"] == bid
        nightly = call(client, "jiaming", "source.binding.bind", {
            "memory_id": mid, "expected_memory_version": quoted["version"],
            "expected_binding_ids": [], "event_source_ranges": selections,
            "operation_id": "nightly-decision",
        })
        assert nightly.status_code == 200, nightly.json()
        [nightly_id] = nightly.json()["data"]["binding_ids"]
        assert nightly_id != bid
        with db.formal() as conn:
            assert [row[0] for row in conn.execute("SELECT binding_id FROM memory_source_bindings")] == [nightly_id]
            assert conn.execute("SELECT count(*) FROM memory_our_words").fetchone()[0] == 1
