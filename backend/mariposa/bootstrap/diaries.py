"""Pinned diary projection for the estomago bootstrap profile."""
from __future__ import annotations

from ..errors import Forbidden
from ..memory import diary
from .core import _memory_content, _pack_memory_rows, _section_body


def _item(conn, memory_id: str) -> dict:
    item, row = _memory_content(conn, memory_id, "estomago")
    author = row["authored_by"]
    written_date = diary.written_date(row["created_at"])
    mood = diary.read_mood(conn, memory_id)
    item["mood"] = None
    if mood:
        _section_body(item, memory_id, "mood", mood)
    return {**item, "author": author if author in ("qiaosheng", "jiaming") else "unknown",
            "authored_by": author, "created_at": row["created_at"],
            "memory_date": written_date, "written_date": written_date,
            "pinned": True}


def section(conn, offset: int = 0) -> dict:
    """Read one bounded list page in the caller's bootstrap snapshot."""
    summary = diary.pin_summary(conn)
    total = summary["total"]
    if offset > total:
        raise Forbidden("cursor.diaries_offset 超出已 pin 日记范围", code="INVALID_ARGUMENT")
    rows = conn.execute(
        "SELECT m.memory_id FROM memories m JOIN diary_pins p ON p.memory_id=m.memory_id"
        " WHERE m.visibility='active'"
        " AND EXISTS (SELECT 1 FROM memory_categories c WHERE c.memory_id=m.memory_id AND c.category='diary')"
        " ORDER BY m.created_at DESC, m.memory_id DESC LIMIT ? OFFSET ?",
        (diary.PIN_LIMIT, offset),
    ).fetchall()
    items, _ = _pack_memory_rows(conn, rows, item_builder=_item)
    next_offset = offset + len(items)
    return {"items": items, "count": len(items), "total": total,
            "limit": diary.PIN_LIMIT, "qiaosheng_limit": diary.OWNER_PIN_LIMIT,
            "next_cursor": {"diaries_offset": next_offset} if next_offset < total else None}
