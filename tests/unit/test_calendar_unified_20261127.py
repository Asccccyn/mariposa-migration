"""2026-11-27 日历统一映射、Plan DDL、完整桶直读与日记作者验收测试（T01-T06, T10(M), T11）。"""
from __future__ import annotations

from datetime import date, datetime, timezone
from dataclasses import replace

import pytest

from mariposa import db
from mariposa.capabilities import registry
from mariposa.errors import Forbidden, NotFound
from mariposa.memory import detail as memory_detail, extras as memory_extras, listing, service as memory
from mariposa.plans import service as plans


def _chat_principal(actors, who="jiaming"):
    return replace(actors[who], entry_source="estomago_builtin", origin_trigger="chat")


def _hb_principal(actors, who="jiaming"):
    return replace(actors[who], entry_source="estomago_builtin", origin_trigger="heartbeat")


def _auto_principal(actors, who="jiaming"):
    return replace(actors[who], entry_source="estomago_builtin", origin_trigger="autonomous")


def _web_principal(actors, who="qiaosheng"):
    return replace(actors[who], entry_source="web", origin_trigger="direct")


def test_t01_memory_calendar_dates_exclusions_and_unlinked_plan_buckets(actors):
    p_chat = _chat_principal(actors)
    p_web = _web_principal(actors)
    p_hb = _hb_principal(actors)
    p_auto = _auto_principal(actors)

    # 1. 普通记忆（chat）按实际发生日入历
    m_normal = registry.invoke(p_chat, "memory.hold", {
        "original_title": "秋夜散步",
        "text": "11月20日一起散步",
        "categories": ["daily"],
        "creation_mode": "retrospective",
        "memory_date": "2026-11-20",
    }, None)["data"]

    # 2. 日记（diary）必须从日历月计数、缺原文数、日列表一并排除
    registry.invoke(p_web, "memory.diary.create", {
        "original_title": "11月20日日记",
        "text": "写给自己的日记",
    }, None)

    # 3. 含 plan 分类的混合桶（daily + plan）以计划归属优先，不按 memory_date 生成普通记忆卡
    m_plan_mix = registry.invoke(p_chat, "memory.hold", {
        "original_title": "周末去海边",
        "text": "约好28号去海边",
        "categories": ["daily", "plan"],
        "creation_mode": "contemporaneous",
        "memory_date": "2026-11-20",
        "plan_due_at": "2026-11-28",
    }, None)["data"]
    assert m_plan_mix["plan_ids"]

    # 4. 普通非 plan 记忆关联已有 Plan：不应被误排除
    linked_plan = m_plan_mix["plan_ids"][0]
    m_with_link = registry.invoke(p_chat, "memory.hold", {
        "original_title": "准备防晒霜",
        "text": "顺手买了防晒霜",
        "categories": ["daily"],
        "plan_ids": [linked_plan],
        "creation_mode": "retrospective",
        "memory_date": "2026-11-20",
    }, None)["data"]

    # 5. 心跳与自动唤醒来源的记忆在计数与分页前排除
    registry.invoke(p_hb, "memory.hold", {
        "original_title": "心跳笔记",
        "text": "心跳轮顺手记",
        "categories": ["daily"],
        "creation_mode": "retrospective",
        "memory_date": "2026-11-20",
    }, None)
    registry.invoke(p_auto, "memory.hold", {
        "original_title": "自动唤醒笔记",
        "text": "自主唤醒轮记",
        "categories": ["daily"],
        "creation_mode": "retrospective",
        "memory_date": "2026-11-20",
    }, None)

    # 6. 历史 unknown 来源记忆归入 unverified 组
    m_unknown = registry.invoke(actors["jiaming"], "memory.hold", {
        "original_title": "历史旧桶",
        "text": "来源不明的历史记忆",
        "categories": ["daily"],
        "creation_mode": "retrospective",
        "memory_date": "2026-11-20",
    }, None)["data"]

    month = registry.invoke(p_web, "memory.calendar", {"period": "2026-11"}, None)["data"]
    d20 = [d for d in month["days"] if d["date"] == "2026-11-20"][0]
    assert d20["total"] == 2  # m_normal + m_with_link
    assert d20["unbound"] == 2
    assert d20["unverified_total"] == 1  # m_unknown

    day_norm = registry.invoke(p_web, "memory.calendar", {"period": "2026-11-20"}, None)["data"]
    norm_ids = {it["memory_id"] for it in day_norm["items"]}
    assert norm_ids == {m_normal["memory_id"], m_with_link["memory_id"]}
    assert day_norm["unverified_count"] == 1

    day_unv = registry.invoke(p_web, "memory.calendar", {
        "period": "2026-11-20", "origin_group": "unverified",
    }, None)["data"]
    assert {it["memory_id"] for it in day_unv["items"]} == {m_unknown["memory_id"]}

    # 修订正文不改变原事件日；显式改 memory_date 才移动
    memory_extras.update_text("qiaosheng", m_normal["memory_id"], 1, text="修订后的散步正文")
    day_after_edit = registry.invoke(p_web, "memory.calendar", {"period": "2026-11-20"}, None)["data"]
    assert m_normal["memory_id"] in {it["memory_id"] for it in day_after_edit["items"]}

    memory_extras.update_text("qiaosheng", m_normal["memory_id"], 2, memory_date="2026-11-21")
    assert m_normal["memory_id"] not in {
        it["memory_id"] for it in registry.invoke(p_web, "memory.calendar", {"period": "2026-11-20"}, None)["data"]["items"]
    }
    assert m_normal["memory_id"] in {
        it["memory_id"] for it in registry.invoke(p_web, "memory.calendar", {"period": "2026-11-21"}, None)["data"]["items"]
    }

    # 解除 plan 桶的唯一 link 后成为“待补计划关联”孤儿桶，不回退为普通记忆卡
    with db.formal() as conn:
        link_row = conn.execute(
            "SELECT link_id FROM plan_memory_links WHERE memory_id=?",
            (m_plan_mix["memory_id"],),
        ).fetchone()
    plans.correct_memory_link("qiaosheng", link_row["link_id"], "remove_wrong_binding")
    unlinked = registry.invoke(p_web, "plan.unlinked_buckets", {}, None)["data"]
    assert unlinked["total"] == 1
    assert unlinked["items"][0]["memory_id"] == m_plan_mix["memory_id"]
    # 仍不回退到普通记忆日历
    assert m_plan_mix["memory_id"] not in {
        it["memory_id"] for it in registry.invoke(p_web, "memory.calendar", {"period": "2026-11-20"}, None)["data"]["items"]
    }


def test_t02_direct_full_bucket_read_with_plan_links_and_pagination(actors):
    p_chat = _chat_principal(actors)
    p_web = _web_principal(actors)

    plan = registry.invoke(p_chat, "plan.create", {
        "title": "看海计划", "content": "带相机", "due_at": "2026-11-28",
    }, None)["data"]
    mem = registry.invoke(p_chat, "memory.hold", {
        "original_title": "看海前准备",
        "text": "长正文" * 2000,
        "categories": ["daily"],
        "plan_ids": [plan["plan_id"]],
        "creation_mode": "retrospective",
        "memory_date": "2026-11-20",
    }, None)["data"]

    # 直接读完整桶，无需 recall/surfacing detail_ref，不写 view_receipt
    page1 = registry.invoke(p_web, "memory.bucket.read", {
        "memory_id": mem["memory_id"], "page_bytes": 4096,
    }, None)["data"]
    assert page1["memory_id"] == mem["memory_id"]
    assert page1["complete"] is False
    assert page1["next_cursor"]

    all_relations = []
    cur = page1
    while True:
        if "relations" in cur["sections"] and cur["sections"]["relations"]:
            all_relations.extend(cur["sections"]["relations"])
        if cur["complete"]:
            break
        cur = registry.invoke(p_web, "memory.bucket.read", {
            "memory_id": mem["memory_id"],
            "cursor": cur["next_cursor"],
            "page_bytes": 4096,
        }, None)["data"]

    plan_edges = [e for e in all_relations if e.get("domain") == "plan_link"]
    assert len(plan_edges) == 1
    assert plan_edges[0]["other"]["plan_id"] == plan["plan_id"]
    assert plan_edges[0]["other"]["title"] == "看海计划"
    assert plan_edges[0]["other"]["deadline_date"] == "2026-11-28"

    # 翻页中途修订桶 → 返回 DETAIL_SNAPSHOT_STALE
    memory_extras.update_text("qiaosheng", mem["memory_id"], 1, text="更新后的短正文")
    with pytest.raises(Forbidden) as exc_info:
        registry.invoke(p_web, "memory.bucket.read", {
            "memory_id": mem["memory_id"],
            "cursor": page1["next_cursor"],
            "page_bytes": 4096,
        }, None)
    assert exc_info.value.code == "DETAIL_SNAPSHOT_STALE"

    # 验证纯只读：零 memory_view_receipts
    with db.formal() as conn:
        cnt = conn.execute(
            "SELECT count(*) FROM memory_view_receipts WHERE memory_id=?",
            (mem["memory_id"],),
        ).fetchone()[0]
    assert cnt == 0


def test_t03_plan_ddl_precision_validation_and_aliases(actors):
    p_web = _web_principal(actors)

    # 1. 新建缺 DDL → 拒绝
    with pytest.raises(Forbidden) as exc:
        registry.invoke(p_web, "plan.create", {"title": "无日期计划"}, None)
    assert exc.value.code == "DUE_AT_REQUIRED"

    # 2. 无时区时刻 → 拒绝
    with pytest.raises(Forbidden) as exc:
        registry.invoke(p_web, "plan.create", {
            "title": "无时区", "due_at": "2026-11-28T18:00:00",
        }, None)
    assert exc.value.code == "INVALID_DUE_AT"

    # 3. 非法日历日期 → 拒绝
    with pytest.raises(Forbidden) as exc:
        registry.invoke(p_web, "plan.create", {
            "title": "二月三十", "due_at": "2026-02-30",
        }, None)
    assert exc.value.code == "INVALID_DUE_AT"

    # 4. 日期-only 全天有效（上海 11-28 23:30 仍未逾期，11-29 00:01 才逾期）
    d_only = registry.invoke(p_web, "plan.create", {
        "title": "全天计划", "due_at": "2026-11-28",
    }, None)["data"]
    with db.formal() as conn:
        g_same = plans.get(conn, d_only["plan_id"],
                           now_utc=datetime(2026, 11, 28, 15, 30, tzinfo=timezone.utc))  # 上海 23:30
        g_next = plans.get(conn, d_only["plan_id"],
                           now_utc=datetime(2026, 11, 28, 16, 1, tzinfo=timezone.utc))   # 上海 11-29 00:01
    assert g_same["deadline_date"] == "2026-11-28"
    assert g_same["due_precision"] == "date"
    assert g_same["all_day"] is True
    assert g_same["overdue"] is False
    assert g_next["overdue"] is True

    # 5. 带时区时刻：UTC 11-27T18:00:00Z = 上海 11-28 02:00
    dt_plan = registry.invoke(p_web, "plan.create", {
        "title": "跨日时刻", "due_at": "2026-11-27T18:00:00Z",
    }, None)["data"]
    assert dt_plan["deadline_date"] == "2026-11-28"
    assert dt_plan["due_precision"] == "datetime"
    with db.formal() as conn:
        g_before = plans.get(conn, dt_plan["plan_id"],
                             now_utc=datetime(2026, 11, 27, 17, 59, tzinfo=timezone.utc))
        g_after = plans.get(conn, dt_plan["plan_id"],
                            now_utc=datetime(2026, 11, 27, 18, 1, tzinfo=timezone.utc))
    assert g_before["overdue"] is False
    assert g_after["overdue"] is True

    # 6. date_end 与 due_at 冲突 → 拒绝；all_day 与精度冲突 → 拒绝；更新清空 DDL → 拒绝
    with pytest.raises(Forbidden) as exc:
        registry.invoke(p_web, "plan.create", {
            "title": "冲突别名", "due_at": "2026-11-28", "date_end": "2026-11-29",
        }, None)
    assert exc.value.code == "DUE_AT_CONFLICT"

    with pytest.raises(Forbidden) as exc:
        registry.invoke(p_web, "plan.create", {
            "title": "all_day冲突", "due_at": "2026-11-28", "all_day": False,
        }, None)
    assert exc.value.code == "ALL_DAY_CONFLICT"

    with pytest.raises(Forbidden) as exc:
        registry.invoke(p_web, "plan.update", {
            "plan_id": d_only["plan_id"], "expected_version": 1, "due_at": None,
        }, None)
    assert exc.value.code == "DUE_AT_REQUIRED"


def test_t04_memory_hold_auto_create_plan_and_idempotency(actors):
    p_chat = _chat_principal(actors)

    # 1. 自动建计划缺少 plan_due_at → 整笔拒绝，无孤儿桶
    with pytest.raises(Forbidden) as exc:
        registry.invoke(p_chat, "memory.hold", {
            "original_title": "漏填DDL的计划",
            "text": "约好了但是没传DDL",
            "categories": ["plan"],
            "creation_mode": "contemporaneous",
            "operation_id": "op-missing-ddl",
        }, None)
    assert exc.value.code == "PLAN_DUE_AT_REQUIRED"
    with db.formal() as conn:
        assert conn.execute("SELECT count(*) FROM memories").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM plans").fetchone()[0] == 0

    # 2. 带 plan_due_at + operation_id 同事务创建桶/Plan/link，同键重放不重复建 Plan
    r1 = registry.invoke(p_chat, "memory.hold", {
        "original_title": "看电影",
        "text": "28号去看电影",
        "categories": ["plan"],
        "plan_ids": [],
        "plan_due_at": "2026-11-28",
        "creation_mode": "contemporaneous",
        "operation_id": "op-movie-1",
    }, None)["data"]
    r2 = registry.invoke(p_chat, "memory.hold", {
        "original_title": "看电影",
        "text": "28号去看电影",
        "categories": ["plan"],
        "plan_ids": [],
        "plan_due_at": "2026-11-28",
        "creation_mode": "contemporaneous",
        "operation_id": "op-movie-1",
    }, None)["data"]
    assert r1["memory_id"] == r2["memory_id"]
    assert r1["plan_ids"] == r2["plan_ids"]
    with db.formal() as conn:
        assert conn.execute("SELECT count(*) FROM plans").fetchone()[0] == 1
        p = plans.get(conn, r1["plan_ids"][0])
        assert p["deadline_date"] == "2026-11-28"
        assert p["origin_trigger"] == "chat"

    # 3. 相同 operation_id 改 plan_due_at → 触发幂等冲突（指纹包含 plan_due_at）
    from mariposa.errors import IdempotencyConflict
    with pytest.raises(IdempotencyConflict):
        registry.invoke(p_chat, "memory.hold", {
            "original_title": "看电影",
            "text": "28号去看电影",
            "categories": ["plan"],
            "plan_ids": [],
            "plan_due_at": "2026-11-29",
            "creation_mode": "contemporaneous",
            "operation_id": "op-movie-1",
        }, None)

    # 4. 非空 plan_ids 含无效 ID → 整笔 PLAN_NOT_FOUND，不得自动建 Plan
    with pytest.raises(NotFound) as exc_nf:
        registry.invoke(p_chat, "memory.hold", {
            "original_title": "坏ID计划",
            "text": "绑定不存在的计划",
            "categories": ["plan"],
            "plan_ids": ["plan_does_not_exist"],
            "plan_due_at": "2026-11-28",
            "creation_mode": "contemporaneous",
        }, None)
    assert exc_nf.value.code == "PLAN_NOT_FOUND"

    # 5. 关联有效已有 plan_ids + 多带 plan_due_at → PLAN_DUE_AT_CONFLICT
    with pytest.raises(Forbidden) as exc_cf:
        registry.invoke(p_chat, "memory.hold", {
            "original_title": "关联冲突",
            "text": "已有计划又带 plan_due_at",
            "categories": ["plan"],
            "plan_ids": r1["plan_ids"],
            "plan_due_at": "2026-11-30",
            "creation_mode": "contemporaneous",
        }, None)
    assert exc_cf.value.code == "PLAN_DUE_AT_CONFLICT"

    # 6. 普通 daily 桶多带 plan_due_at → PLAN_DUE_AT_UNEXPECTED
    with pytest.raises(Forbidden) as exc_un:
        registry.invoke(p_chat, "memory.hold", {
            "original_title": "普通日常",
            "text": "不是计划却带了 plan_due_at",
            "categories": ["daily"],
            "plan_due_at": "2026-11-28",
            "creation_mode": "contemporaneous",
        }, None)
    assert exc_un.value.code == "PLAN_DUE_AT_UNEXPECTED"


def test_t05_t06_plan_terminal_transitions_calendar_and_legacy(actors):
    p_web = _web_principal(actors)
    created = registry.invoke(p_web, "plan.create", {
        "title": "交论文", "due_at": "2026-11-28T18:00:00+08:00",
    }, None)["data"]
    pid = created["plan_id"]

    # 完成 → 记录 completed_at，清 abandoned_at；仍留在 2026-11-28
    u1 = registry.invoke(p_web, "plan.complete", {"plan_id": pid, "expected_version": 1}, None)["data"]
    assert u1["deadline_date"] == "2026-11-28"
    with db.formal() as conn:
        g1 = plans.get(conn, pid)
    assert g1["state"] == "done"
    assert g1["completed_at"] is not None
    assert g1["abandoned_at"] is None
    orig_completed = g1["completed_at"]

    # done → done 重复操作保留原完成时间与 terminal_revision
    registry.invoke(p_web, "plan.complete", {"plan_id": pid, "expected_version": 2}, None)
    with db.formal() as conn:
        g2 = plans.get(conn, pid)
    assert g2["completed_at"] == orig_completed
    assert g2["terminal_revision"] == g1["terminal_revision"]

    # done → cancelled 互换：清 completed_at，落 abandoned_at，推进 terminal_revision
    registry.invoke(p_web, "plan.cancel", {"plan_id": pid, "expected_version": 3}, None)
    with db.formal() as conn:
        g3 = plans.get(conn, pid)
    assert g3["state"] == "cancelled"
    assert g3["completed_at"] is None
    assert g3["abandoned_at"] is not None
    assert g3["terminal_revision"] == g2["terminal_revision"] + 1

    # cancelled → done 互换：清 abandoned_at，落新 completed_at
    registry.invoke(p_web, "plan.complete", {"plan_id": pid, "expected_version": 4}, None)
    with db.formal() as conn:
        g4 = plans.get(conn, pid)
    assert g4["state"] == "done"
    assert g4["abandoned_at"] is None
    assert g4["completed_at"] is not None

    # 终态计划在 plan.calendar 可见，在 bootstrap_plans 中排除
    cal = registry.invoke(p_web, "plan.calendar", {"period": "2026-11-28"}, None)["data"]
    assert any(p["plan_id"] == pid and p["state"] == "done" for p in cal["items"])
    boot = plans.bootstrap_plans(date(2026, 11, 27))
    assert not any(p["plan_id"] == pid for p in boot)

    # 历史无 DDL 计划：仍可访问、改正文、完成、取消，且计入 missing_due_count
    with db.formal() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO plans(id, current_version_no, state, created_at, updated_at, terminal_revision, origin_trigger)"
            " VALUES('plan_legacy_nodue', 1, 'planned', '2026-10-01T00:00:00Z', '2026-10-01T00:00:00Z', 0, 'direct')"
        )
        conn.execute(
            "INSERT INTO plan_versions(plan_id, version_no, title, content, state, starts_at, due_at, date_start, date_end,"
            " timezone, all_day, weight, payload_hash, created_by, created_at)"
            " VALUES('plan_legacy_nodue', 1, '旧无期计划', '正文', 'planned', '2026-11-25', NULL, NULL, NULL,"
            " 'Asia/Shanghai', 0, NULL, 'h', 'qiaosheng', '2026-10-01T00:00:00Z')"
        )
        conn.execute("COMMIT")

    leg = registry.invoke(p_web, "plan.get", {"plan_id": "plan_legacy_nodue"}, None)["data"]
    assert leg["deadline_missing"] is True
    assert leg["deadline_date"] is None
    # 可以完成而不被锁死
    registry.invoke(p_web, "plan.complete", {"plan_id": "plan_legacy_nodue", "expected_version": 1}, None)
    cal_m = registry.invoke(p_web, "plan.calendar", {"period": "2026-11"}, None)["data"]
    assert cal_m["missing_due_count"] == 1


def test_t11_diary_author_preserved_across_in_place_updates(actors):
    p_jm = _chat_principal(actors, "jiaming")
    p_qs = _web_principal(actors, "qiaosheng")

    d_jm = registry.invoke(p_jm, "memory.diary.create", {
        "original_title": "char的日记",
        "text": "第一版正文",
    }, None)["data"]
    d_qs = registry.invoke(p_qs, "memory.diary.create", {
        "original_title": "宿主用户的日记",
        "text": "我的日记正文",
    }, None)["data"]

    with db.formal() as conn:
        orig_created_at = conn.execute(
            "SELECT created_at FROM memories WHERE memory_id=?", (d_jm["memory_id"],)
        ).fetchone()["created_at"]

    # 原作者在同一篇日记上连续修订。
    for version in (1, 2):
        registry.invoke(p_jm, "memory.diary.update", {
            "memory_id": d_jm["memory_id"], "expected_version": version, "text": "更新正文",
        }, None)
    with db.formal() as conn:
        v1 = conn.execute(
            "SELECT * FROM memory_versions WHERE memory_id=? AND version_no=1",
            (d_jm["memory_id"],),
        ).fetchone()
    assert v1 is None  # 确认 v1 行确实不存在

    got = registry.invoke(p_qs, "memory.diary.get", {"memory_id": d_jm["memory_id"]}, None)["data"]
    assert got["author"] == "jiaming"
    assert got["authored_by"] == "jiaming"
    assert got["created_at"] == orig_created_at

    # 模拟历史迁移 offline_v17 → 必须归 unknown
    with db.formal() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE memory_versions SET authored_by='offline_v17' WHERE memory_id=?",
            (d_qs["memory_id"],),
        )
        conn.execute("COMMIT")

    jm_list = registry.invoke(p_qs, "memory.diary.list", {"author": "jiaming"}, None)["data"]
    assert [it["memory_id"] for it in jm_list["items"]] == [d_jm["memory_id"]]
    unk_list = registry.invoke(p_qs, "memory.diary.list", {"author": "unknown"}, None)["data"]
    assert [it["memory_id"] for it in unk_list["items"]] == [d_qs["memory_id"]]


def test_audit_p0_2_mcp_surface_blocks_user_bucket_calendar_and_owner_diary(actors):
    """用户页能力继续关闭；11-30双方日记直接阅读开放，宿主代用户写面关闭。"""
    from mariposa.capabilities import mcp_adapter

    for pid in ("jiaming", "qiaosheng"):
        tools = mcp_adapter._tools_for(actors[pid])
        names = {t["name"] for t in tools}
        for blocked in (
            "mariposa_memory_bucket_read",
            "mariposa_memory_calendar",
            "mariposa_plan_calendar",
            "mariposa_plan_unlinked_buckets",
            "mariposa_memory_diary_owner_create",
            "mariposa_memory_diary_owner_update",
            "mariposa_memory_diary_owner_pin",
        ):
            assert blocked not in names, f"MCP tools/list 不得暴露 {blocked}"
            canonical = mcp_adapter._canonical_name(blocked)
            # sanity: _mcp_face_blocked 直接拦截执行
            assert mcp_adapter._mcp_face_blocked(actors[pid], canonical) is True


def test_audit_p1_1_bucket_read_cursor_detects_binding_change_and_page_bytes(actors):
    """独立复审 P1-1：分页中途新增原文绑定或改变 page_bytes，旧游标必须报 DETAIL_SNAPSHOT_STALE。"""
    p_web = _web_principal(actors, "qiaosheng")
    m = registry.invoke(p_web, "memory.hold", {
        "original_title": "长桶游标快照",
        "text": "这是一段足够触发多页分页的长正文内容。" * 260,
        "categories": ["daily"],
        "creation_mode": "contemporaneous",
        "memory_date": "2026-11-21",
    }, None)["data"]
    mid = m["memory_id"]

    page1 = registry.invoke(p_web, "memory.bucket.read", {
        "memory_id": mid, "page_bytes": 4096,
    }, None)["data"]
    assert page1["complete"] is False
    cursor = page1["next_cursor"]
    assert cursor

    # 改变 page_bytes 使用旧游标 → DETAIL_SNAPSHOT_STALE
    with pytest.raises(Forbidden) as e_budget:
        registry.invoke(p_web, "memory.bucket.read", {
            "memory_id": mid, "cursor": cursor, "page_bytes": 8192,
        }, None)
    assert e_budget.value.code == "DETAIL_SNAPSHOT_STALE"

    # 经正式 source.binding.bind 追加事件原文 → 旧游标必须失效
    with db.formal() as conn:
        conn.execute(
            "INSERT INTO source_conversations(id, provider, provider_conversation_id, message_count,"
            " first_import_batch_id, last_import_batch_id)"
            " VALUES ('sc_p1_1', 'estomago', 'room-p1-1', 1, 'b1', 'b1')"
        )
        conn.execute(
            "INSERT INTO source_messages(id, conversation_id, provider, provider_conversation_id,"
            " provider_message_id, normalized_sender, sequence, published, text, content_hash, import_batch_id)"
            " VALUES ('sm_p1_1', 'sc_p1_1', 'estomago', 'room-p1-1', 'pm1', 'human', 1, 1, '绑定原文测试', ?, 'b1')",
            ("h" * 64,),
        )
    registry.invoke(p_web, "source.binding.bind", {
        "memory_id": mid,
        "expected_memory_version": 1,
        "expected_binding_ids": [],
        "operation_id": "op-p1-1",
        "event_source_ranges": [{
            "conversation_id": "sc_p1_1",
            "members": [{"source_message_id": "sm_p1_1", "content_hash": "h" * 64}],
        }],
    }, None)

    with pytest.raises(Forbidden) as e_bind:
        registry.invoke(p_web, "memory.bucket.read", {
            "memory_id": mid, "cursor": cursor, "page_bytes": 4096,
        }, None)
    assert e_bind.value.code == "DETAIL_SNAPSHOT_STALE"


def test_audit_p1_2_legacy_quote_binding_not_counted_as_event_source(actors):
    """独立复审 P1-2：无 memory_source_spans 的旧引语绑定不得计为正式事件原文。"""
    p_web = _web_principal(actors, "qiaosheng")
    m = registry.invoke(p_web, "memory.hold", {
        "original_title": "旧引语绑定桶",
        "text": "只有旧引语绑定没有事件原文",
        "categories": ["daily"],
        "creation_mode": "contemporaneous",
        "memory_date": "2026-11-22",
    }, None)["data"]
    mid = m["memory_id"]

    with db.formal() as conn:
        conn.execute(
            "INSERT INTO source_conversations(id, provider, provider_conversation_id, message_count,"
            " first_import_batch_id, last_import_batch_id)"
            " VALUES ('sc_leg', 'estomago', 'room-leg', 1, 'b_leg', 'b_leg')"
        )
        conn.execute(
            "INSERT INTO source_messages(id, conversation_id, provider, provider_conversation_id,"
            " provider_message_id, normalized_sender, sequence, published, text, content_hash, import_batch_id)"
            " VALUES ('sm_leg', 'sc_leg', 'estomago', 'room-leg', 'pm_leg', 'human', 1, 1, '旧引语', ?, 'b_leg')",
            ("g" * 64,),
        )
        conn.execute(
            "INSERT INTO memory_source_bindings(binding_id, memory_id, conversation_id, start_message_id, end_message_id, created_at, created_by)"
            " VALUES('msb_legacy_quote_only', ?, 'sc_leg', 'sm_leg', 'sm_leg', '2026-11-22T00:00:00Z', 'jiaming')",
            (mid,),
        )

    day = registry.invoke(p_web, "memory.calendar", {"period": "2026-11-22"}, None)["data"]
    assert day["items"][0]["source_count"] == 0
    assert day["items"][0]["event_source_status"] == "unbound"

    month = registry.invoke(p_web, "memory.calendar", {"period": "2026-11"}, None)["data"]
    d22 = next(d for d in month["days"] if d["date"] == "2026-11-22")
    assert d22["unbound"] == 1

    bucket = registry.invoke(p_web, "memory.bucket.read", {"memory_id": mid}, None)["data"]
    assert bucket["source_count"] == 0
    assert bucket["event_source_status"] == "unbound"

    st = registry.invoke(p_web, "source.bindings.of_memory", {"memory_id": mid}, None)["data"]
    assert len(st["bindings"]) == 1
    assert st["bindings"][0]["is_event_source"] is False
    assert st["event_bindings"] == []
    assert st["event_source_status"] == "unbound"

    # 二轮复审 P1-1：持全量绑定快照（含旧引语 binding_id）提交正式事件原文应成功，且不复用旧引语行
    res_bind = registry.invoke(p_web, "source.binding.bind", {
        "memory_id": mid,
        "expected_memory_version": 1,
        "expected_binding_ids": ["msb_legacy_quote_only"],
        "operation_id": "op-bind-after-legacy",
        "event_source_ranges": [{
            "conversation_id": "sc_leg",
            "members": [{"source_message_id": "sm_leg", "content_hash": "g" * 64}],
        }],
    }, None)["data"]
    assert len(res_bind["binding_ids"]) == 1
    assert res_bind["binding_ids"][0] != "msb_legacy_quote_only"
    st_after = registry.invoke(p_web, "source.bindings.of_memory", {"memory_id": mid}, None)["data"]
    assert len(st_after["event_bindings"]) == 1
    assert st_after["event_source_status"] == "bound"


def test_audit_p1_4_and_p1_5_ddl_validation_tz_and_date_end_migration(actors, monkeypatch):
    """独立复审 P1-4/P1-5：非法 offset、显式 due_at=None+date_end、非法时区、MARIPOSA_TZ=UTC、v45 date_end 归一。"""
    from mariposa import config as cfg
    p_web = _web_principal(actors, "qiaosheng")

    # +00:60 必须拒
    with pytest.raises(Forbidden) as e1:
        plans.normalize_due_at("2026-11-28T10:00:00+00:60", required=True)
    assert e1.value.code == "INVALID_DUE_AT"

    # due_at=None 同传 date_end 必须拒 DUE_AT_REQUIRED（不静默回退 date_end）
    with pytest.raises(Forbidden) as e2:
        plans.normalize_due_at(None, date_end="2026-11-28", required=True)
    assert e2.value.code == "DUE_AT_REQUIRED"

    # 非法 timezone 创建即拒，不留到 complete 才抛 ZoneInfoNotFoundError
    with pytest.raises(Forbidden) as e3:
        plans.create("qiaosheng", "错时区计划", due_at="2026-11-28", timezone_name="Mars/Olympus")
    assert e3.value.code == "INVALID_TIMEZONE"

    # 即使 MARIPOSA_TZ / config.RELATIONSHIP_TIMEZONE 改成 UTC，16:00Z 仍归上海次日 2026-11-28
    monkeypatch.setattr(cfg, "RELATIONSHIP_TIMEZONE", "UTC")
    parsed = plans.normalize_due_at("2026-11-27T16:00:00Z", required=True)
    assert parsed["deadline_date"] == "2026-11-28"

    # 模拟 v43 仅含 date_end 的旧行与仅含 starts_at 的旧行，验证 v45 SQL 逻辑
    with db.formal() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO plans(id, current_version_no, state, created_at, updated_at, terminal_revision, origin_trigger)"
            " VALUES('plan_v43_end', 1, 'planned', '2026-10-01T00:00:00Z', '2026-10-01T00:00:00Z', 0, 'direct')"
        )
        conn.execute(
            "INSERT INTO plan_versions(plan_id, version_no, title, content, state, starts_at, due_at, date_start, date_end,"
            " timezone, all_day, weight, payload_hash, created_by, created_at)"
            " VALUES('plan_v43_end', 1, '旧结束日计划', '', 'planned', NULL, NULL, NULL, '2026-11-28',"
            " 'Asia/Shanghai', 0, NULL, 'h1', 'qiaosheng', '2026-10-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO plans(id, current_version_no, state, created_at, updated_at, terminal_revision, origin_trigger)"
            " VALUES('plan_v43_start', 1, 'planned', '2026-10-01T00:00:00Z', '2026-10-01T00:00:00Z', 0, 'direct')"
        )
        conn.execute(
            "INSERT INTO plan_versions(plan_id, version_no, title, content, state, starts_at, due_at, date_start, date_end,"
            " timezone, all_day, weight, payload_hash, created_by, created_at)"
            " VALUES('plan_v43_start', 1, '旧开始日计划', '', 'planned', '2026-11-28', NULL, '2026-11-28', NULL,"
            " 'Asia/Shanghai', 0, NULL, 'h2', 'qiaosheng', '2026-10-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO plans(id, current_version_no, state, created_at, updated_at, terminal_revision, origin_trigger)"
            " VALUES('plan_v43_end_dt', 1, 'planned', '2026-10-01T00:00:00Z', '2026-10-01T00:00:00Z', 0, 'direct')"
        )
        conn.execute(
            "INSERT INTO plan_versions(plan_id, version_no, title, content, state, starts_at, due_at, date_start, date_end,"
            " timezone, all_day, weight, payload_hash, created_by, created_at)"
            " VALUES('plan_v43_end_dt', 1, '旧精确时刻计划', '', 'planned', NULL, NULL, NULL, '2026-11-27T16:30:00Z',"
            " 'Asia/Shanghai', 0, NULL, 'h3', 'qiaosheng', '2026-10-01T00:00:00Z')"
        )
        from mariposa.schema import FORMAL_MIGRATIONS
        v45_sql = dict(FORMAL_MIGRATIONS)[45]
        conn.execute("COMMIT")
        conn.executescript(v45_sql)
        # 二轮复审 P1-3（v46 逻辑）：对已跑过 v45 的库复用 parse_stored_due 补迁带时区 date_end
        conn.execute("BEGIN IMMEDIATE")
        plans.normalize_legacy_date_end_in_tx(conn)
        conn.execute("COMMIT")

    p_end = registry.invoke(p_web, "plan.get", {"plan_id": "plan_v43_end"}, None)["data"]
    assert p_end["deadline_missing"] is False
    assert p_end["due_at"] == "2026-11-28"
    assert p_end["deadline_date"] == "2026-11-28"
    p_end_dt = registry.invoke(p_web, "plan.get", {"plan_id": "plan_v43_end_dt"}, None)["data"]
    assert p_end_dt["deadline_missing"] is False
    assert p_end_dt["due_at"] == "2026-11-27T16:30:00Z"
    assert p_end_dt["deadline_date"] == "2026-11-28"
    assert p_end_dt["due_precision"] == "datetime"
    assert p_end_dt["all_day"] is False
    p_start = registry.invoke(p_web, "plan.get", {"plan_id": "plan_v43_start"}, None)["data"]
    assert p_start["deadline_missing"] is True

    # P1-7：plan.unlinked_buckets 支持 after 分页
    for i in range(3):
        m = registry.invoke(p_web, "memory.hold", {
            "original_title": f"未绑计划桶{i}",
            "text": "历史遗留未绑计划桶",
            "categories": ["daily"],
            "creation_mode": "contemporaneous",
            "memory_date": "2026-11-20",
        }, None)["data"]
        with db.formal() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE memory_categories SET category='plan' WHERE memory_id=?", (m["memory_id"],))
            conn.execute("COMMIT")
    u1 = registry.invoke(p_web, "plan.unlinked_buckets", {"limit": 2}, None)["data"]
    assert u1["total"] == 3 and len(u1["items"]) == 2 and u1["has_more"] is True and u1["next_cursor"]
    u2 = registry.invoke(p_web, "plan.unlinked_buckets", {"limit": 2, "after": u1["next_cursor"]}, None)["data"]
    assert len(u2["items"]) == 1 and u2["has_more"] is False


def test_calendar_scene_uses_event_date_and_keeps_origin_groups(actors, monkeypatch):
    owner, model = _web_principal(actors), _chat_principal(actors)
    payload = {"original_title": "补记", "text": "旧事", "categories": ["daily"],
               "creation_mode": "retrospective", "memory_date": "2026-04-11"}
    monkeypatch.setattr(memory, "_now", lambda: "2026-11-01T13:00:00+00:00")
    def hold(who, **changes):
        args = {k: v for k, v in {**payload, **changes}.items() if v is not None}
        return registry.invoke(who, "memory.hold", args, None)["data"]
    def month(period):
        return registry.invoke(owner, "memory.calendar", {"period": period}, None)["data"]

    edited = hold(model)
    historical = hold(actors["jiaming"])
    hold(owner)
    hold(_hb_principal(actors))
    hold(_auto_principal(actors))
    hold(model, categories=["plan"], plan_due_at="2026-11-20")
    undated = hold(model)
    memory_extras.update_text("jiaming", undated["memory_id"], 1, memory_date=None)
    memory_extras.update_text("qiaosheng", edited["memory_id"], 1, text="之后编辑")
    april = month("2026-04")
    assert april["jiaming_events"] == [{"date": "2026-04-11", "confirmed": 1, "unverified": 1}]
    assert april["days"][0]["total"] == 2 and april["days"][0]["unverified_total"] == 1
    assert month("2026-11")["jiaming_events"] == []
    memory_extras.update_text("jiaming", historical["memory_id"], 1, memory_date="2026-05-02")
    assert month("2026-04")["jiaming_events"][0]["unverified"] == 0
    assert month("2026-05")["jiaming_events"] == [{"date": "2026-05-02", "confirmed": 0, "unverified": 1}]


def test_calendar_spans_overlap_month_without_multiplying_daily_counts(actors):
    owner, model = _web_principal(actors), _chat_principal(actors)
    def hold(who, start, end, **extra):
        args = dict(original_title="春游", text="沿溪散步", categories=["daily"],
                    creation_mode="retrospective", memory_date="2026-04-30",
                    occurred_start=start, occurred_end=end)
        return registry.invoke(who, "memory.hold", {**args, **extra}, None)["data"]["memory_id"]
    def month(period):
        return registry.invoke(owner, "memory.calendar", {"period": period}, None)["data"]

    bridge = hold(model, "2026-04-30", "2026-05-01")
    fence = hold(actors["jiaming"], "2026-04-29", "2026-05-04")
    hold(model, "2026-04-30", "2026-04-30")
    hold(owner, "2026-04-30", "2026-05-01")
    hold(_hb_principal(actors), "2026-04-30", "2026-05-01")
    hold(model, "2026-04-30", "2026-05-01", categories=["plan"], plan_due_at="2026-05-31")
    spans = [
        {"memory_id": fence, "start": "2026-04-29", "end": "2026-05-04",
         "anchor": "2026-04-30", "origin_group": "unverified"},
        {"memory_id": bridge, "start": "2026-04-30", "end": "2026-05-01",
         "anchor": "2026-04-30", "origin_group": "normal"},
    ]
    assert month("2026-04")["jiaming_spans"] == month("2026-05")["jiaming_spans"] == spans
    assert month("2026-04")["jiaming_events"] == [{"date": "2026-04-30", "confirmed": 2, "unverified": 1}]
    assert month("2026-05")["jiaming_events"] == month("2026-06")["jiaming_spans"] == []
