"""公开输入校验单一正本（裁定 2026-10-06 她/林石见批准）：

V2_INPUT_SCHEMAS 是唯一运行时 schema 正本——历史 execution_pack v1.1
schema 不再参与 runtime validation（考古保留）。同步锁 F-J-22（hold
公开面 creation_mode 显式必填）与 F-J-24（append 开放 provenance 字段）。

根因级防回归（林的第 4 条）：**注册能力不得悄悄无 schema / 不得从历史包
获得 schema**——存量缺口进 SCHEMA_BACKLOG 白名单（只许收缩），新增能力
忘写 schema 测试直接红。
"""
from __future__ import annotations

import pytest

from mariposa.capabilities import registry
from mariposa.capabilities import input_schemas as sc
from mariposa.errors import Forbidden
from tests.conftest import reset_all

import re
import inspect

# 裁定（她 2026-10-06 终版"删门不删档案"）：**无 backlog**——所有注册
# 可调用能力必须在现行正本有 schema；历史包只是档案不是门卫。
# R13（复审 2026-10-07）：按**真实运行时 registry**断言（含 v1_compat 动态
# 注册），不再源码正则——正则漏数让 42 项（含 7 个真实可见入口）无 schema
# 存活；新增能力漏 schema 现在必被真实注册表捕获
def _registered() -> set[str]:
    return set(registry.REGISTRY.keys())


class TestSingleSource:
    def test_registered_coverage_no_new_schemaless(self):
        """根因锁：注册能力必须有现行 schema 或在显式收缩的 backlog 里。"""
        reg = _registered()
        v2 = set(sc.V2_INPUT_SCHEMAS)
        schemaless = reg - v2
        assert schemaless == set(), \
            f"注册能力缺现行 schema（写进 V2——没有 fallback，没有 backlog）: {sorted(schemaless)}"


class TestFJ22CreationModeRequired:
    def test_public_hold_without_creation_mode_rejected(self):
        with pytest.raises(Forbidden) as ei:
            sc.validate("memory.hold", {
                "text": "正文", "original_title": "标题",
                "categories": ["daily"]})
        assert ei.value.detail.get("code") == "SCHEMA_VIOLATION"

    @pytest.mark.parametrize("mode", ["contemporaneous", "retrospective"])
    def test_public_hold_with_explicit_mode_passes_schema(self, mode):
        args = {"text": "正文", "original_title": "标题",
                "categories": ["daily"], "creation_mode": mode}
        if mode == "retrospective":
            args["memory_date"] = "2026-09-01"
        sc.validate("memory.hold", args)  # 不抛即通过


class TestHandlerContractSchemas:
    def test_memory_get_memory_id_only(self):
        sc.validate("memory.get", {"memory_id": "00001"})
        with pytest.raises(Forbidden):
            sc.validate("memory.get",
                        {"memory_id": "00001", "version": 2})  # 非公开参数

class TestSchemaServedFromV2SingleSource:
    def test_schema_served_from_v2_single_source(self):
        """Codex 审计 P1 恢复：schema_for 对每个现行键返回 V2 正本（同一对象）——
        无 fallback、无第二来源（退役批曾整函数误删此在用断言）。"""
        for cap in sc.V2_INPUT_SCHEMAS:
            assert sc.schema_for(cap) is sc.V2_INPUT_SCHEMAS[cap], \
                f"{cap} 的 schema 不是 V2 正本"
        for cap in ("memory.hold", "memory.update", "source.range.open"):  # range.open 已随 Codex P0 修复恢复
            assert sc.schema_for(cap) is not None

    def test_registered_coverage_no_new_schemaless(self):
        reg = set(registry.REGISTRY.keys())
        v2 = set(sc.V2_INPUT_SCHEMAS)
        assert reg - v2 == set(), \
            f"注册能力缺现行 schema: {sorted(reg - v2)}"
