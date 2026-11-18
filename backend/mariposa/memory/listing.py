"""记忆列表/结构化直达检索。

证据边界（冻结裁定 2026-10-05）：当时层=日期/分类/当下心情标签/
事件/我们的话/标题/原文；后来层=回忆（带作者与写入时间，不反向
篡改当时层）。meaning 层已随 v1.7 退役。
"""
from __future__ import annotations

from datetime import datetime, timezone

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


def calendar(period: str, after: str | None, limit: int) -> dict:
    """月格与日卡共用 M 的有效桶和现存来源；翻页游标为最后返回的桶号。"""
    try:
        datetime.strptime(period, "%Y-%m" if len(period) == 7 else "%Y-%m-%d")
    except ValueError:
        raise Forbidden("无效日历日期", code="INVALID_ARGUMENT")
    with db.formal() as conn:
        if len(period) == 7:
            rows = conn.execute(
                "SELECT m.memory_date AS date, count(*) AS total,"
                " sum(NOT EXISTS (SELECT 1 FROM memory_source_bindings b WHERE b.memory_id=m.memory_id)) AS unbound"
                " FROM memories m WHERE m.visibility='active' AND m.memory_date BETWEEN ? AND ?"
                " GROUP BY m.memory_date ORDER BY m.memory_date", (period + "-01", period + "-31"))
            return {"days": [dict(row) for row in rows]}
        rows = conn.execute(
            "SELECT m.memory_id, m.memory_date, v.original_title AS title,"
            " (SELECT count(*) FROM memory_source_bindings b WHERE b.memory_id=m.memory_id) AS source_count"
            " FROM memories m JOIN memory_versions v ON v.memory_id=m.memory_id AND v.version_no=m.current_version_no"
            " WHERE m.visibility='active' AND m.memory_date=? AND m.memory_id>? ORDER BY m.memory_id LIMIT ?",
            (period, after or "", limit + 1)).fetchall()
        return {"items": [dict(row) for row in rows[:limit]],
                "next_cursor": rows[limit - 1]["memory_id"] if len(rows) > limit else None}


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






