"""Source Layer HTTP / MCP 传输层集成测试。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mariposa.app import app
from tests.conftest import TOKENS, reset_all

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "claude_export"


@pytest.fixture()
def c(actors):
    with TestClient(app) as client:
        yield client


def auth(pid: str) -> dict:
    return {"Authorization": f"Bearer {TOKENS[pid]}"}


def call(c, pid, capability, arguments=None):
    return c.post(f"/api/capability/{capability}",
                  json={"arguments": arguments or {}}, headers=auth(pid))


def upload(c, pid, name="standard.json") -> dict:
    data = (FIXTURES / name).read_bytes()
    r = c.put("/api/source/upload", content=data, headers=auth(pid))
    assert r.status_code == 200, r.text
    return r.json()["data"]


def test_upload_requires_auth(c):
    r = c.put("/api/source/upload", content=b"[]")
    assert r.status_code == 401


def test_upload_worker_forbidden(c):
    r = c.put("/api/source/upload", content=b"[]", headers=auth("worker"))
    assert r.status_code == 403


def test_worker_forbidden_on_source_search(c):
    upload(c, "jiaming")
    r = call(c, "worker", "source.search", {"query": "x"})
    assert r.status_code == 403
    r = call(c, "worker", "source.import", {"path": "/etc/hosts"})
    assert r.status_code == 403


def test_mcp_tools_expose_source(c):
    r = c.post("/mcp", headers=auth("jiaming"), json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    names = {t["name"] for t in r.json()["result"]["tools"]}
    assert "mariposa_source_search" in names
    assert "mariposa_source_import" in names
    assert "mariposa_source_memory_open" in names

    # MCP 调用同 Registry 同权限
    r = c.post("/mcp", headers=auth("jiaming"), json={
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "mariposa_source_search",
                   "arguments": {"query": "不存在词"}}})
    body = r.json()
    assert body["result"]["content"][0]["text"].startswith("{")

    # worker 的 MCP 工具列表只含 live ingest 两个窄能力（WP1 迁移 30
    # 起 source.ingest/status 属 worker；真调用还需 stream grant 绑定
    # 同一 binding）——owner 的其余 source 工具（import/search/绑定）
    # 仍不泄露给 worker
    r = c.post("/mcp/maintenance", headers=auth("worker"), json={
        "jsonrpc": "2.0", "id": 3, "method": "tools/list"})
    names = {t["name"] for t in r.json()["result"]["tools"]}
    worker_source = {n for n in names if n.startswith("mariposa_source_")}
    # attachments_sync（GLM_VOICE_UNIFICATION §4）：宿主归档 worker 的附属补同步能力
    assert worker_source == {"mariposa_source_ingest",
                             "mariposa_source_ingest_status",
                             "mariposa_source_attachments_sync"}


