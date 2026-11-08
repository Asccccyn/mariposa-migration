"""MCP JSON-RPC 适配层：与 HTTP 同一 Registry、同权限、传输名映射。"""
from __future__ import annotations

import json
import pytest
from fastapi.testclient import TestClient

from mariposa.app import app
from tests.conftest import TOKENS, reset_all


@pytest.fixture()
def c(actors):
    with TestClient(app) as client:
        yield client


def rpc(c, path, method, pid, params=None, msg_id=1):
    return c.post(path, json={"jsonrpc": "2.0", "id": msg_id, "method": method,
                              "params": params or {}},
                  headers={"Authorization": f"Bearer {TOKENS[pid]}"})


def test_initialize_and_tools_list(c):
    r = rpc(c, "/mcp", "initialize", "jiaming")
    body = r.json()
    assert body["result"]["serverInfo"]["name"] == "mariposa"
    r = rpc(c, "/mcp", "tools/list", "jiaming")
    names = {t["name"] for t in r.json()["result"]["tools"]}
    assert "mariposa_memory_recall" in names
    assert "mariposa_memory_search" not in names  # 2026-11-07 退役（上位=recall 族）
    assert "mariposa_memory_forgetting_decide" not in names  # v1.7 已退役
    assert "mariposa_workspace_proposals_submit" not in names


def test_tools_list_filtered_by_principal(c):
    r = rpc(c, "/mcp/maintenance", "tools/list", "worker")
    names = {t["name"] for t in r.json()["result"]["tools"]}
    assert "mariposa_memory_search" not in names  # 工具人无正式检索
    assert "mariposa_memory_forgetting_decide" not in names


def test_business_profile_rejects_worker_binding(c):
    r = rpc(c, "/mcp", "tools/list", "worker")
    assert r.json()["error"]["code"] == -32002


def test_maintenance_profile_rejects_owner_binding(c):
    r = rpc(c, "/mcp/maintenance", "tools/list", "qiaosheng")
    assert r.json()["error"]["code"] == -32002


def test_tools_call_same_handler_as_http(c):
    r = rpc(c, "/mcp", "tools/call", "jiaming", {
        "name": "mariposa_memory_hold",
        "arguments": {"text": "MCP 与 HTTP 共用 handler 的验证桶",
                      "original_title": "MCP 共用验证",
                      "memory_date": "2026-06-01", "date_confidence": "exact", "raw_pending": False,
                      "creation_mode": "retrospective",  # F-J-22：公开面显式声明
                      "categories": ["daily"]},
    })
    out = r.json()["result"]
    assert out["isError"] is False
    mem_id = json.loads(out["content"][0]["text"])["data"]["memory_id"]

    r = rpc(c, "/mcp", "tools/call", "jiaming", {
        "name": "mariposa_memory_recall",
        "arguments": {"query": "共用 handler"},
    })
    hits = json.loads(r.json()["result"]["content"][0]["text"])["data"].get("hits", [])
    assert any(h["memory_id"] == mem_id for h in hits)


def test_business_error_is_tool_error_not_protocol_error(c):
    r = rpc(c, "/mcp", "tools/call", "jiaming", {
        "name": "mariposa_memory_get", "arguments": {"memory_id": "mem_missing"},
    })
    result = r.json()["result"]
    assert result["isError"] is True
    assert "NOT_FOUND" in result["content"][0]["text"]


def test_unauthenticated(c):
    r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 401


def test_notification_returns_202(c):
    r = c.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"},
               headers={"Authorization": f"Bearer {TOKENS['jiaming']}"})
    assert r.status_code == 202


def test_paged_response_uses_same_portable_single_copy_as_other_results():
    from mariposa.capabilities.mcp_adapter import _tool_result
    payload = {"ok": True, "data": {"candidates": [{"text": "完整正文\n！！" * 100}],
               "pagination": {"result_set_id": "rps", "next_cursor": "p2"}}}
    result = _tool_result(payload)
    assert "structuredContent" not in result
    assert json.loads(result["content"][0]["text"]) == payload
    assert len(json.dumps(result, ensure_ascii=False).encode()) < 24576
