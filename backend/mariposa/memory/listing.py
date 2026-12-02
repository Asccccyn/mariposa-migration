"""记忆列表/结构化直达检索。

证据边界（冻结裁定 2026-10-05）：当时层=日期/分类/当下心情标签/
事件/我们的话/标题/原文；后来层=回忆（带作者与写入时间，不反向
篡改当时层）。meaning 层已随 v1.7 退役。
"""
from __future__ import annotations

from datetime import date, datetime, timezone

from .. import audit, db
from ..errors import Forbidden, NotFound
from ..retrieval import projection
from . import service as memory


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def list_memories(state: str | None = None, limit: int = 50,
                  cursor_date: str | None = None,
                  cursor_id: str | None = None) -> dict:
    """全部有效桶的稳定倒序列表；无日期区在最后，按 id 继续翻页。"""
    where = ["visibility='active'"]
    params = []
    if state:
        where.append("compression_state=?")
        params.append(state)
    if cursor_id is not None:
        if cursor_date is None:
            where.append("memory_date IS NULL AND memory_id < ?")
            params.append(cursor_id)
        else:
            where.append("(memory_date < ? OR (memory_date = ? AND"
                         " memory_id < ?) OR memory_date IS NULL)")
            params.extend([cursor_date, cursor_date, cursor_id])
    elif cursor_date is not None:
        # 旧 cursor_date 单字段调用仍表示该日期以前。
        where.append("(memory_date < ? OR memory_date IS NULL)")
        params.append(cursor_date)
    q = ("SELECT memory_id, memory_date FROM memories WHERE "
         + " AND ".join(where)
         + " ORDER BY memory_date DESC, memory_id DESC LIMIT ?")
    with db.formal() as conn:
        rows = conn.execute(q, (*params, limit + 1)).fetchall()
        items = [memory.get(conn, r["memory_id"]) for r in rows[:limit]]
    next_cursor = None
    if len(rows) > limit:
        last = rows[limit - 1]
        next_cursor = {"memory_date": last["memory_date"],
                       "memory_id": last["memory_id"]}
    return {"items": items, "count": len(items),
            "next_cursor": next_cursor}


_CALENDAR_ELIGIBLE_SQL = (
    "m.visibility='active'"
    " AND NOT EXISTS (SELECT 1 FROM memory_categories mc"
    " WHERE mc.memory_id=m.memory_id AND mc.category IN ('diary','plan'))"
    " AND COALESCE(m.origin_trigger, 'unknown') NOT IN ('heartbeat','autonomous')"
)
_NORMAL_ORIGIN_SQL = "COALESCE(m.origin_trigger, 'unknown') IN ('chat','direct')"
_UNVERIFIED_ORIGIN_SQL = "COALESCE(m.origin_trigger, 'unknown') = 'unknown'"


_EVENT_SOURCE_EXISTS_SQL = (
    "EXISTS (SELECT 1 FROM memory_source_bindings b"
    " JOIN memory_source_spans s ON s.binding_id=b.binding_id"
    " WHERE b.memory_id=m.memory_id)"
)
_EVENT_SOURCE_COUNT_SQL = (
    "(SELECT count(*) FROM memory_source_bindings b"
    " JOIN memory_source_spans s ON s.binding_id=b.binding_id"
    " WHERE b.memory_id=m.memory_id)"
)


def _calendar_spans(conn, period: str) -> list[dict]:
    """Explicit event intervals intersecting the month, including carry-in."""
    rows = conn.execute(
        "SELECT m.memory_id, m.memory_date AS anchor,"
        " substr(m.occurred_start,1,10) AS start, substr(m.occurred_end,1,10) AS end,"
        f" CASE WHEN {_NORMAL_ORIGIN_SQL} THEN 'normal' ELSE 'unverified' END AS origin_group"
        " FROM memories m JOIN memory_versions v"
        " ON v.memory_id=m.memory_id AND v.version_no=m.current_version_no"
        f" WHERE {_CALENDAR_ELIGIBLE_SQL} AND v.authored_by='jiaming'"
        f" AND ({_NORMAL_ORIGIN_SQL} OR {_UNVERIFIED_ORIGIN_SQL})"
        " AND substr(m.occurred_start,1,10) < substr(m.occurred_end,1,10)"
        " AND substr(m.occurred_start,1,10) <= ? AND substr(m.occurred_end,1,10) >= ?"
        " ORDER BY start, end, m.memory_id", (period + "-31", period + "-01"),
    )
    spans = []
    for row in rows:
        # The stored event endpoints may also be partial/free-form dates.
        # Only two actual calendar days define a drawable closed interval.
        try:
            if any(date.fromisoformat(row[k]).isoformat() != row[k] for k in ("start", "end")):
                continue
        except ValueError:
            continue
        spans.append(dict(row))
    return spans


def calendar(period: str, after: str | None = None, limit: int = 50,
             origin_group: str = "normal") -> dict:
    """月格与日卡共用 M 的统一日历筛选口径（§7.1 / §11.7）。

    - 排除 diary 分类与含 plan 分类的桶（混合分类同样以计划优先）；
    - 普通非 plan 记忆仅因存在 plan_memory_links 不被排除；
    - 在计数与分页前排除 heartbeat / autonomous；
    - 区分已确认正常来源（normal: chat/direct）与历史待核实（unverified: unknown）；
    - 缺原文仅按正式事件原文绑定（含 memory_source_spans）判定，不把旧引语绑定混算作事件原文。
    """
    try:
        datetime.strptime(period, "%Y-%m" if len(period) == 7 else "%Y-%m-%d")
    except ValueError:
        raise Forbidden("无效日历日期", code="INVALID_ARGUMENT")
    if origin_group not in ("normal", "unverified"):
        raise Forbidden("origin_group 必须是 normal 或 unverified",
                        code="INVALID_ARGUMENT")
    with db.formal() as conn:
        if len(period) == 7:
            # Counts and spans describe the same revision during concurrent edits.
            conn.execute("BEGIN")
            rows = conn.execute(
                "SELECT m.memory_date AS date,"
                f" sum(CASE WHEN {_NORMAL_ORIGIN_SQL} THEN 1 ELSE 0 END) AS total,"
                f" sum(CASE WHEN {_NORMAL_ORIGIN_SQL} AND NOT {_EVENT_SOURCE_EXISTS_SQL}"
                " THEN 1 ELSE 0 END) AS unbound,"
                f" sum(CASE WHEN {_UNVERIFIED_ORIGIN_SQL} THEN 1 ELSE 0 END) AS unverified_total,"
                f" sum(CASE WHEN {_UNVERIFIED_ORIGIN_SQL} AND NOT {_EVENT_SOURCE_EXISTS_SQL}"
                " THEN 1 ELSE 0 END) AS unverified_unbound,"
                f" sum(CASE WHEN v.authored_by='jiaming' AND {_NORMAL_ORIGIN_SQL}"
                " THEN 1 ELSE 0 END) AS jiaming_confirmed,"
                f" sum(CASE WHEN v.authored_by='jiaming' AND {_UNVERIFIED_ORIGIN_SQL}"
                " THEN 1 ELSE 0 END) AS jiaming_unverified"
                " FROM memories m LEFT JOIN memory_versions v"
                " ON v.memory_id=m.memory_id AND v.version_no=m.current_version_no"
                f" WHERE {_CALENDAR_ELIGIBLE_SQL}"
                " AND m.memory_date BETWEEN ? AND ?"
                " GROUP BY m.memory_date ORDER BY m.memory_date",
                (period + "-01", period + "-31"),
            ).fetchall()
            undated = conn.execute(
                f"SELECT count(*) FROM memories m WHERE {_CALENDAR_ELIGIBLE_SQL}"
                " AND m.memory_date IS NULL"
            ).fetchone()[0]
            days, jiaming_events = [], []
            for row in rows:
                day = dict(row)
                confirmed = day.pop("jiaming_confirmed")
                unverified = day.pop("jiaming_unverified")
                if confirmed or unverified:
                    jiaming_events.append({"date": day["date"], "confirmed": confirmed,
                                           "unverified": unverified})
                days.append(day)
            return {"days": days, "undated_count": undated, "jiaming_events": jiaming_events,
                    "jiaming_spans": _calendar_spans(conn, period)}

        origin_sql = _NORMAL_ORIGIN_SQL if origin_group == "normal" else _UNVERIFIED_ORIGIN_SQL
        rows = conn.execute(
            "SELECT m.memory_id, m.memory_date, v.original_title AS title,"
            " COALESCE(m.origin_trigger, 'unknown') AS origin_trigger,"
            f" {_EVENT_SOURCE_COUNT_SQL} AS source_count,"
            f" CASE WHEN {_EVENT_SOURCE_EXISTS_SQL} THEN 'bound' ELSE 'unbound' END AS event_source_status"
            " FROM memories m JOIN memory_versions v ON v.memory_id=m.memory_id"
            " AND v.version_no=m.current_version_no"
            f" WHERE {_CALENDAR_ELIGIBLE_SQL} AND {origin_sql}"
            " AND m.memory_date=? AND m.memory_id>?"
            " ORDER BY m.memory_id LIMIT ?",
            (period, after or "", limit + 1),
        ).fetchall()
        unverified_row = conn.execute(
            "SELECT count(*) AS cnt,"
            f" sum(NOT {_EVENT_SOURCE_EXISTS_SQL}) AS unbound"
            f" FROM memories m WHERE {_CALENDAR_ELIGIBLE_SQL}"
            f" AND {_UNVERIFIED_ORIGIN_SQL} AND m.memory_date=?",
            (period,),
        ).fetchone()
        items = [dict(row) for row in rows[:limit]]
        next_cursor = rows[limit - 1]["memory_id"] if len(rows) > limit else None
        return {
            "date": period,
            "origin_group": origin_group,
            "items": items,
            "next_cursor": next_cursor,
            "has_more": next_cursor is not None,
            "unverified_count": int(unverified_row["cnt"] or 0),
            "unverified_unbound": int(unverified_row["unbound"] or 0),
        }


def diary_list(author: str | None = None, limit: int = 50,
               cursor_date: str | None = None,
               cursor_id: str | None = None,
               pinned: bool | None = None,
               unread_only: bool | None = None,
               reader_principal: str | None = None,
               cursor_created_at: str | None = None, references_only: bool = False) -> dict:
    """日记按实际写入时间倒序；编辑不换日、不改作者、不打乱分页。"""
    from . import diary
    if author is not None and author not in ("jiaming", "qiaosheng", "unknown"):
        raise Forbidden("author 必须是 jiaming / qiaosheng / unknown",
                        code="INVALID_ARGUMENT")
    where = [
        "m.visibility='active'",
        "EXISTS (SELECT 1 FROM memory_categories mc WHERE mc.memory_id=m.memory_id AND mc.category='diary')",
    ]
    params: list = []
    if pinned is not None:
        where.append(("" if pinned else "NOT ") +
                     "EXISTS (SELECT 1 FROM diary_pins p WHERE p.memory_id=m.memory_id)")
    if unread_only is True and reader_principal in ("jiaming", "qiaosheng"):
        where.append(
            "NOT EXISTS (SELECT 1 FROM diary_reads dr"
            " WHERE dr.memory_id=m.memory_id AND dr.reader_principal=?)"
        )
        params.append(reader_principal)
    if references_only and author is None:
        author = "qiaosheng" if reader_principal == "jiaming" else "jiaming"
    if author in ("jiaming", "qiaosheng"):
        where.append("v.authored_by=?")
        params.append(author)
    elif author == "unknown":
        where.append("(v.authored_by IS NULL OR v.authored_by NOT IN ('jiaming','qiaosheng'))")
    if cursor_id is None and (cursor_date is not None or cursor_created_at is not None):
        raise Forbidden("日记游标缺少 memory_id", code="INVALID_ARGUMENT")
    if cursor_id is not None and cursor_created_at is None:
        # Legacy cursors carried the event date instead of the sort key.
        with db.formal() as conn:
            anchor = conn.execute("SELECT created_at FROM memories WHERE memory_id=?",
                                  (cursor_id,)).fetchone()
        if anchor is None:
            raise Forbidden("旧游标对应的日记已删除，请刷新目录", code="DIARY_CURSOR_STALE", http_status=409)
        cursor_created_at = anchor["created_at"]
    page_where = "WHERE (created_at, event_key) < (?, ?)" if cursor_id is not None else ""
    page_params = [cursor_created_at, cursor_id] if cursor_id is not None else []
    if references_only:
        if author == "unknown":
            # Unattributed legacy buckets can be browsed; they cannot target a peer.
            source_sql = ("SELECT m.memory_id,m.created_at,'unknown' AS author,"
                          " 'create' AS action,m.memory_id AS event_key FROM memories m"
                          " JOIN memory_versions v ON v.memory_id=m.memory_id AND v.version_no=m.current_version_no"
                          " WHERE " + " AND ".join(where))
            source_params = params
        else:
            source_sql = ("SELECT a.resource_id AS memory_id,"
                          " COALESCE(json_extract(a.payload,'$.created_at'),a.occurred_at) AS created_at,"
                          " a.actor_principal AS author,"
                          " CASE a.event_type WHEN 'diary.created' THEN 'create' ELSE 'remind_again' END AS action,"
                          " CASE a.event_type WHEN 'diary.created' THEN a.resource_id ELSE a.event_id END AS event_key"
                          " FROM audit_events a"
                          " LEFT JOIN memories m ON m.memory_id=a.resource_id"
                          " WHERE a.event_type IN ('diary.created','diary.remind_again') AND a.actor_principal=?"
                          " AND (m.visibility='active' OR m.memory_id IS NULL)")
            source_params = [author]
            if pinned is not None or unread_only is True:
                source_sql += " AND m.memory_id IS NOT NULL"
            if pinned is not None:
                source_sql += (" AND " + ("" if pinned else "NOT ") +
                               "EXISTS(SELECT 1 FROM diary_pins p WHERE p.memory_id=m.memory_id)")
            if unread_only is True and reader_principal in ("jiaming", "qiaosheng"):
                source_sql += " AND NOT EXISTS(SELECT 1 FROM diary_reads r WHERE r.memory_id=m.memory_id AND r.reader_principal=?)"
                source_params.append(reader_principal)
        with db.formal() as conn:
            rows = conn.execute(
                "WITH creations AS (" + source_sql + ") SELECT memory_id,created_at,author,action,event_key"
                ", (SELECT d.actor_principal FROM audit_events d WHERE d.resource_id=creations.memory_id"
                " AND d.event_type='diary.deleted' ORDER BY d.occurred_at DESC,d.rowid DESC LIMIT 1) AS deleted_by"
                " FROM creations " + page_where + " ORDER BY created_at DESC,event_key DESC LIMIT ?",
                (*source_params, *page_params, limit + 1),
            ).fetchall()
        items = [{"memory_id": row["memory_id"], "created_at": row["created_at"], "author": row["author"], "action": row["action"],
                  **({"action_id": row["event_key"]} if row["action"] == "remind_again" else {}),
                  **({"deleted_by": row["deleted_by"]} if row["deleted_by"] else {})} for row in rows[:limit]]
        cursor = ({"memory_id": rows[limit - 1]["event_key"], "created_at": rows[limit - 1]["created_at"]}
                  if len(rows) > limit else None)
        return {"items": items, "has_more": cursor is not None, "next_cursor": cursor}

    if cursor_id is not None:
        where.append("(m.created_at, m.memory_id) < (?, ?)")
        params.extend(page_params)
    read_select = (
        ", EXISTS (SELECT 1 FROM diary_reads dr"
        " WHERE dr.memory_id=m.memory_id AND dr.reader_principal=?) AS is_read"
        if reader_principal in ("jiaming", "qiaosheng")
        else ", 1 AS is_read"
    )
    select_params = [reader_principal] if reader_principal in ("jiaming", "qiaosheng") else []
    q = (
        "SELECT m.memory_id, m.memory_date, m.created_at, m.held_at, m.updated_at,"
        " m.current_version_no, v.original_title, v.authored_by, v.event_text, v.hold_text,"
        " EXISTS (SELECT 1 FROM diary_pins p WHERE p.memory_id=m.memory_id) AS pinned"
        + read_select +
        " FROM memories m JOIN memory_versions v ON v.memory_id=m.memory_id"
        " AND v.version_no=m.current_version_no"
        " WHERE " + " AND ".join(where) +
        " ORDER BY m.created_at DESC, m.memory_id DESC LIMIT ?"
    )
    with db.formal() as conn:
        rows = conn.execute(q, (*select_params, *params, limit + 1)).fetchall()
        pins = diary.pin_summary(conn)
        has_more = len(rows) > limit
        items = []
        for r in rows[:limit]:
            raw_author = r["authored_by"]
            known_author = raw_author if raw_author in ("jiaming", "qiaosheng") else "unknown"
            body = r["event_text"] if r["event_text"] is not None else (r["hold_text"] or "")
            entry = {
                "memory_id": r["memory_id"],
                "version": r["current_version_no"],
                "original_title": r["original_title"] or (body[:12] or "(无标题)"),
                "memory_date": r["memory_date"],
                "created_at": r["created_at"],
                "written_date": diary.written_date(r["created_at"]),
                "mood": diary.read_mood(conn, r["memory_id"]),
                "pinned": bool(r["pinned"]),
                "held_at": r["held_at"],
                "updated_at": r["updated_at"],
                "author": known_author,
                "authored_by": raw_author,
                "excerpt": body[:160],
            }
            if reader_principal in ("jiaming", "qiaosheng"):
                entry["unread"] = not bool(r["is_read"])
            items.append(entry)
    next_cursor = None
    if has_more and items:
        last = items[-1]
        next_cursor = {"memory_id": last["memory_id"], "created_at": last["created_at"],
                       "memory_date": last["memory_date"]}
    return {"author": author, "items": items, "count": len(items),
            "has_more": has_more, "next_cursor": next_cursor, "pin_summary": pins}


def partner_memory_creations(arguments: dict) -> dict:
    """A counterpart reminder only needs the creation and deletion facts."""
    memory_id = arguments.get("memory_id")
    cursor = arguments.get("cursor")
    after_time = cursor.get("created_at") if isinstance(cursor, dict) else None
    after_id = cursor.get("memory_id") if isinstance(cursor, dict) else None
    with db.formal() as conn:
        rows = conn.execute(
            """SELECT a.resource_id AS memory_id,a.occurred_at AS created_at,
                (SELECT d.actor_principal FROM audit_events d WHERE d.event_type='memory.deleted'
                 AND d.resource_id=a.resource_id ORDER BY d.occurred_at DESC,d.rowid DESC LIMIT 1) AS deleted_by
                FROM audit_events a
                WHERE a.event_type='memory.created' AND a.actor_principal='jiaming'
                  AND (? IS NULL OR a.resource_id=?)
                  AND (? IS NULL OR (a.occurred_at,a.resource_id) < (?,?))
                  AND NOT EXISTS(SELECT 1 FROM audit_events diary WHERE diary.event_type='diary.created' AND diary.resource_id=a.resource_id)
                  AND NOT EXISTS(SELECT 1 FROM memory_categories c WHERE c.memory_id=a.resource_id AND c.category='diary')
                  AND (EXISTS(SELECT 1 FROM memories m WHERE m.memory_id=a.resource_id AND m.visibility='active')
                    OR EXISTS(SELECT 1 FROM audit_events d WHERE d.event_type='memory.deleted' AND d.resource_id=a.resource_id))
                ORDER BY a.occurred_at DESC,a.resource_id DESC LIMIT 201""",
            (memory_id,memory_id,after_time,after_time,after_id),
        ).fetchall()
    page = [dict(row) for row in rows[:200]]
    return {"items": page, "next_cursor": ({key: page[-1][key] for key in ("memory_id", "created_at")}
                                           if len(rows) > 200 else None)}


def diary_get(memory_id: str, *, reader_principal: str | None = None,
              mark_read: bool = True) -> dict:
    """读取单篇日记完整正文、轻量心情与可信作者（仅限 diary 分类桶）。"""
    from . import diary
    return diary.get(memory_id, reader_principal=reader_principal,
                     mark_read_flag=mark_read)


def by_date(date_str: str, limit: int = 200) -> dict:
    """按事件发生日期直达（memory_date=真实发生日期，非写入日期）。

    2026-10-05 宿主用户裁定：直达入口标题优先——先给标题卡片清单
    （正文按需经 memory.get 取），单日默认全量、上限 200 条结构化
    截断（has_more 如实标注，不冒充完整）。
    """
    with db.formal() as conn:
        cards = _title_cards(
            conn, "m.memory_date=?", [date_str],
            order=" ORDER BY m.memory_date, m.memory_id", limit=limit)
    return {"date": date_str, "items": cards["items"],
            "has_more": cards["has_more"], "matched_by": "date"}


#: 直达卡片固定取数列（标题优先：标题 + 日期 + 分类 + 心情标签）
_CARD_COLS = ("m.memory_id, m.memory_date, m.compression_state,"
              " v.original_title, v.event_text, v.hold_text")


def _title_cards(conn, where: str, params: list, *, order: str,
                 limit: int) -> dict:
    """标题卡片清单（共同实现）：缺标题的 v1 旧行以正文前 12 字代替。"""
    rows = conn.execute(
        f"SELECT {_CARD_COLS} FROM memories m"
        " LEFT JOIN memory_versions v ON v.memory_id=m.memory_id"
        " AND v.version_no=m.current_version_no"
        f" WHERE m.visibility='active' AND ({where}){order}"
        " LIMIT ?", (*params, limit + 1)).fetchall()
    has_more = len(rows) > limit
    items = []
    for r in rows[:limit]:
        cats = [c["category"] for c in conn.execute(
            "SELECT category FROM memory_categories WHERE memory_id=?"
            " ORDER BY category", (r["memory_id"],))]
        moods = [t["tag"] for t in conn.execute(
            "SELECT tag FROM memory_mood_tags WHERE memory_id=?"
            " ORDER BY tag", (r["memory_id"],))]
        title = r["original_title"] or (
            (r["event_text"] or r["hold_text"] or "")[:12] or "(无标题)")
        items.append({"memory_id": r["memory_id"],
                      "original_title": title,
                      "memory_date": r["memory_date"],
                      "categories": cats, "mood_tags": moods,
                      "forgotten": r["compression_state"]
                      == "forgotten_summary"})
    return {"items": items, "has_more": has_more}


def by_category(category: str, limit: int = 50,
                cursor_date: str | None = None,
                cursor_id: str | None = None) -> dict:
    """按分类直达（2026-10-05 宿主用户裁定）：标题优先 + (日期,id)
    keyset 续页——char/网页想看"日常的全部"一条直达，不进召回。"""
    from . import categories as categories_mod
    cats = categories_mod.validate([category])
    where = ("m.memory_id IN (SELECT memory_id FROM memory_categories"
             " WHERE category=?)")
    params: list = [cats[0]]
    order = " ORDER BY m.memory_date DESC, m.memory_id DESC"
    # F-J-19（联合审计 2026-10-06）：NULL 日期三态游标——SQLite DESC 排序
    # NULL 区在最后；旧谓词在 NULL 区游标处恒假（NULL < date 为 NULL），
    # 翻页会漏掉全部无日期桶、且页尾为 NULL 时退回首页死循环。
    # 三态：无 cursor_id=首页；cursor_date 有值=日期区游标（并入 NULL 区）；
    # cursor_date 为 None 而 cursor_id 有值=已翻到 NULL 区的游标。
    if cursor_date is not None and cursor_id is None:
        raise Forbidden("游标不完整：有 memory_date 无 memory_id",
                        code="INVALID_ARGUMENT")
    if cursor_id is not None:
        if cursor_date is None:
            where += (" AND (m.memory_date IS NULL AND m.memory_id < ?)")
            params += [cursor_id]
        else:
            # keyset：同 (date,id) 复合游标，同日多桶不丢（CB-049 同口径）
            where += (" AND (m.memory_date < ? OR (m.memory_date = ?"
                      " AND m.memory_id < ?) OR m.memory_date IS NULL)")
            params += [cursor_date, cursor_date, cursor_id]
    with db.formal() as conn:
        cards = _title_cards(conn, where, params, order=order, limit=limit)
    out = {"category": cats[0], "items": cards["items"],
           "has_more": cards["has_more"]}
    if cards["items"]:
        last = cards["items"][-1]
        out["next_cursor"] = {"memory_date": last["memory_date"],
                              "memory_id": last["memory_id"]}
    return out


# 2026-10-13 她裁定退役删除：by_tag / tags_add（自由标签面——九分类
# 平行多选后无前端/调用方，属死代码；memory_tags 表留待迁移批）


def by_emotion(tag: str, whose: str | None = None, limit: int = 50,
               cursor_date: str | None = None,
               cursor_id: str | None = None) -> dict:
    """按心情子分类直达（2026-10-05 裁定）：tag 为空=全量（不筛
    心情的全部有效桶）；给了=该子分类下。标题优先 + keyset 续页。

    RA-010 原语义（tag 必填按标签查）保留为给 tag 的路径。"""
    if whose and whose not in ("jiaming", "qiaosheng"):
        raise Forbidden("whose must be jiaming or qiaosheng")
    from .service import MOOD_CATEGORIES
    scope: str | None = None
    if tag:
        # 2026-10-05 冻结裁定（当晚修订）：标签槽只存大类——筛选
        # 也只按大类；子心情在 mood_note（自由文字，可写可不写，
        # 永不进检索），不做筛选键
        if tag not in MOOD_CATEGORIES:
            raise Forbidden(
                f"心情筛选只能按大类（固定 {len(MOOD_CATEGORIES)} 个）："
                + "、".join(MOOD_CATEGORIES),
                code="MOOD_CATEGORY_REQUIRED", got=tag)
        scope = f"大类·{tag}"
        where = ("m.memory_id IN (SELECT t.memory_id FROM memory_mood_tags"
                 " t WHERE t.tag=?"
                 + (" AND EXISTS(SELECT 1 FROM memory_moods mm WHERE"
                    " mm.memory_id=t.memory_id AND mm.author=?)" if whose
                    else "") + ")")
        params: list = [tag] + ([whose] if whose else [])
    else:
        where = "1=1"
        params = []
    order = " ORDER BY m.memory_date DESC, m.memory_id DESC"
    # F-J-19（联合审计 2026-10-06）：NULL 日期三态游标——SQLite DESC 排序
    # NULL 区在最后；旧谓词在 NULL 区游标处恒假（NULL < date 为 NULL），
    # 翻页会漏掉全部无日期桶、且页尾为 NULL 时退回首页死循环。
    # 三态：无 cursor_id=首页；cursor_date 有值=日期区游标（并入 NULL 区）；
    # cursor_date 为 None 而 cursor_id 有值=已翻到 NULL 区的游标。
    if cursor_date is not None and cursor_id is None:
        raise Forbidden("游标不完整：有 memory_date 无 memory_id",
                        code="INVALID_ARGUMENT")
    if cursor_id is not None:
        if cursor_date is None:
            where += (" AND (m.memory_date IS NULL AND m.memory_id < ?)")
            params += [cursor_id]
        else:
            # keyset：同 (date,id) 复合游标，同日多桶不丢（CB-049 同口径）
            where += (" AND (m.memory_date < ? OR (m.memory_date = ?"
                      " AND m.memory_id < ?) OR m.memory_date IS NULL)")
            params += [cursor_date, cursor_date, cursor_id]
    with db.formal() as conn:
        cards = _title_cards(conn, where, params, order=order, limit=limit)
    out = {"mood_tag": tag or None, "scope": scope,
           "items": cards["items"], "has_more": cards["has_more"]}
    if cards["items"]:
        last = cards["items"][-1]
        out["next_cursor"] = {"memory_date": last["memory_date"],
                              "memory_id": last["memory_id"]}
    return out






