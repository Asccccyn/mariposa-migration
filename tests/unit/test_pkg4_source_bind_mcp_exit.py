"""包4（裁定6，2026-11-18）：source.binding.bind 退出char直连 MCP 面。

E 侧模型工具（memory_source_bind / correct(binding)）已随 est 退役；本测试
钉住 M 侧边界：
  - MCP tools/list 不披露该能力（_MCP_FACE_BLOCKED，发现与执行双收口）；
  - 能力本体仍在 Registry 且 jiaming 主体保留——est 午夜后台绑定
    （sourceBindingDecision 走 HTTP /api/capability transport，不经 MCP 面）
    与宿主用户本人 HTTP/UI 管理不受影响（对照报告 C1 的事实钉）。
"""
from __future__ import annotations

import pytest

from mariposa.identity import service as identity
from mariposa.capabilities import mcp_adapter
from mariposa.capabilities.registry import REGISTRY
from tests.conftest import reset_all


@pytest.fixture()
def jiaming():
    reset_all()
    return identity.Principal("jiaming", "char", "agent", "claude_chat", "bj")


def test_source_binding_bind_blocked_on_mcp_face(jiaming):
    assert "source.binding.bind" in mcp_adapter._MCP_FACE_BLOCKED
    names = [t["name"] for t in mcp_adapter._tools_for(jiaming)]
    assert "mariposa_source_binding_bind" not in names, "MCP 面不披露手工绑定"


def test_source_binding_bind_still_registered_for_http_backend(jiaming):
    cap = REGISTRY["source.binding.bind"]
    assert "jiaming" in cap.allowed_principals, "E 后台凭据（午夜绑定）继续经 HTTP 可用"
    assert "qiaosheng" in cap.allowed_principals, "宿主用户本人管理保留"
