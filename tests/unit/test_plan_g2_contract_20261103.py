"""G2（裁定 2026-11-03）：计划写入合同——create 接受操作身份、
create/update 经通用传输幂等真实执行（重放不二次副作用）。

- F06：plan.create schema 接受宿主必发的 operation_id（旧实现严格
  schema 直接 SCHEMA_VIOLATION，正常创建不可能成功）。
- F07：同一 operation 的传输重试（信封 idempotency_key / 调用键）经
  registry 通用幂等层 claim→执行→终态重放；重放不产生第二份计划、
  不二次推进版本。不是"字段收了没人执行"。
"""
from __future__ import annotations

import pytest

from mariposa import db
from mariposa.capabilities import registry
from mariposa.capabilities.input_schemas import schema_for, validate
from mariposa.identity import service as identity
from tests.conftest import reset_all


@pytest.fixture()
def actors():
    reset_all()
    return {
        "jiaming": identity.Principal("jiaming", "char", "agent",
                                      "claude_chat", "bj"),
    }


def test_f06_plan_create_schema_accepts_operation_id():
    a = {"title": "中秋去海边", "operation_id": "es-pw-test-1"}
    validate("plan.create", a)  # 不抛 SCHEMA_VIOLATION
    assert "operation_id" in schema_for("plan.create")["properties"]


def test_plan_create_idempotent_replay_no_duplicate(actors):
    args = {"title": "烤串节的准备", "due_at": "2026-12-20", "operation_id": "es-pw-create-1"}
    r1 = registry.invoke(actors["jiaming"], "plan.create", args,
                         "es-pw-create-1")
    assert "plan_id" in r1["data"]
    r2 = registry.invoke(actors["jiaming"], "plan.create", args,
                         "es-pw-create-1")
    assert r2.get("idempotent_replay") is True, "同 key 重放返回原结果"
    assert r2["data"]["plan_id"] == r1["data"]["plan_id"]
    with db.formal() as conn:
        n = conn.execute(
            "SELECT COUNT(*) AS c FROM plans p JOIN plan_versions v"
            " ON v.plan_id=p.id AND v.version_no=p.current_version_no"
            " WHERE v.title=?", ("烤串节的准备",)).fetchone()["c"]
    assert n == 1, "重放不得创建第二份计划"


def test_plan_update_idempotent_replay_version_advances_once(actors):
    created = registry.invoke(
        actors["jiaming"], "plan.create",
        {"title": "更新场景计划", "due_at": "2026-12-21", "operation_id": "es-pw-c-2"},
        "es-pw-c-2")["data"]
    pid, ver = created["plan_id"], created["version"]
    args = {"plan_id": pid, "expected_version": ver, "title": "改过的标题",
            "operation_id": "es-pw-u-2"}
    r1 = registry.invoke(actors["jiaming"], "plan.update", args,
                         "es-pw-u-2")
    assert r1["data"]["version"] == ver + 1
    r2 = registry.invoke(actors["jiaming"], "plan.update", args,
                         "es-pw-u-2")
    assert r2.get("idempotent_replay") is True
    assert r2["data"]["version"] == ver + 1, "重放不二次推进版本"
    with db.formal() as conn:
        row = conn.execute(
            "SELECT v.title FROM plans p JOIN plan_versions v"
            " ON v.plan_id=p.id AND v.version_no=p.current_version_no"
            " WHERE p.id=?", (pid,)).fetchone()
        n = conn.execute(
            "SELECT COUNT(*) AS c FROM plan_versions WHERE plan_id=?",
            (pid,)).fetchone()["c"]
    assert row["title"] == "改过的标题"
    assert n == 2, "一条创建+一次更新=2 个版本；重放不加第三份"


def test_plan_create_without_operation_id_still_allowed(actors):
    r = registry.invoke(actors["jiaming"], "plan.create",
                        {"title": "不带操作身份的旧调用", "due_at": "2026-12-22"}, None)
    assert "plan_id" in r["data"], "旧调用方（无 operation_id/键）不受影响"
