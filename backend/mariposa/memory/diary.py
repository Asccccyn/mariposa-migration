"""双作者日记：复用正式记忆桶，写入日期、作者和 pin 由 Mari 管理。

日记不是召回候选；只有已 pin 的日记进入开窗。编辑沿用当前版本
CAS，不保留正文历史，不提供删除或改写历史日期的入口。
"""
from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from .. import audit, config, db
from ..errors import Forbidden, NotFound
from ..retrieval.eligibility import is_diary

PIN_LIMIT = 10
OWNER_PIN_LIMIT = 5


def require_diary(conn, memory_id: str) -> None:
    if not is_diary(conn, memory_id):
        raise NotFound("diary not found", memory_id=memory_id)


def deny_delete(conn, memory_id: str) -> None:
    if is_diary(conn, memory_id):
        raise Forbidden("日记可以编辑或取消 pin，但不能删除", code="DIARY_DELETE_FORBIDDEN")


def written_date(created_at: str) -> str:
    stamp = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(ZoneInfo(config.RELATIONSHIP_TIMEZONE)).date().isoformat()


def pin_summary(conn) -> dict:
    row = conn.execute(
        "SELECT COUNT(*) AS total,"
        " COALESCE(SUM(v.authored_by='qiaosheng'),0) AS qiaosheng"
        " FROM diary_pins p JOIN memories m ON m.memory_id=p.memory_id"
        " JOIN memory_versions v ON v.memory_id=m.memory_id"
        " AND v.version_no=m.current_version_no"
        " WHERE m.visibility='active'"
        " AND EXISTS (SELECT 1 FROM memory_categories c"
        " WHERE c.memory_id=m.memory_id AND c.category='diary')"
    ).fetchone()
    return {"total": row["total"], "qiaosheng": row["qiaosheng"],
            "limit": PIN_LIMIT, "qiaosheng_limit": OWNER_PIN_LIMIT}


def decorate(conn, item: dict) -> dict:
    """给日记直读增加可信写入日期、pin 与最近一次修改人。"""
    mid = item["memory_id"]
    row = conn.execute("SELECT pinned_at, pinned_by FROM diary_pins WHERE memory_id=?", (mid,)).fetchone()
    edited = conn.execute(
        "SELECT actor_principal, occurred_at FROM audit_events"
        " WHERE resource_id=? AND event_type='memory.updated'"
        " ORDER BY occurred_at DESC, rowid DESC LIMIT 1", (mid,),
    ).fetchone()
    return {**item, "pinned": row is not None,
            "pinned_at": row["pinned_at"] if row else None,
            "pinned_by": row["pinned_by"] if row else None,
            "written_date": written_date(item["created_at"]),
            "edited_by": edited["actor_principal"] if edited else None,
            "edited_at": edited["occurred_at"] if edited else None}


def get(memory_id: str) -> dict:
    with db.formal() as conn:
        conn.execute("BEGIN")
        try:
            return get_in_tx(conn, memory_id)
        finally:
            conn.execute("COMMIT")


def get_in_tx(conn, memory_id: str) -> dict:
    from . import service as memory
    require_diary(conn, memory_id)
    item = decorate(conn, memory.get(conn, memory_id))
    item["our_words"] = [dict(row) for row in conn.execute(
        "SELECT word_id, ordinal, speaker, text, source_ref, created_by, created_at"
        " FROM memory_our_words WHERE memory_id=? ORDER BY ordinal, word_id", (memory_id,))]
    item["pin_summary"] = pin_summary(conn)
    return item


def host_actor(principal, capability: str):
    """仅显式授权的 est 宿主 HTTP 能力可代表已登录用户写入。

    业务参数中没有 actor。普通模型能力始终使用自己的认证身份；
    此能力同时在 MCP 发现和执行面禁用。
    """
    if (principal.entry_source != "estomago_builtin"
            or not principal.capabilities_allowlist
            or capability not in principal.capabilities_allowlist):
        raise Forbidden("该操作仅允许获授权的 est 用户页面", code="DIARY_OWNER_HOST_REQUIRED")
    return replace(principal, principal_id="qiaosheng", display_name="宿主用户",
                   kind="human", origin_trigger="direct")


def _actor_context(principal, host_principal=None) -> dict:
    return {"binding_id": principal.binding_id,
            "host_principal": host_principal.principal_id if host_principal else None}


def create(principal, original_title: str, text: str, our_words=None, *,
           host_principal=None) -> dict:
    from . import service as memory
    with db.formal() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            out = memory.hold_in_tx(
                conn, principal, text, original_title=original_title,
                categories=["diary"], creation_mode="contemporaneous",
                entry_source=principal.entry_source, our_words=our_words)
            audit.record(conn, "diary.created", principal.principal_id,
                         resource_id=out["memory_id"], resource_version=out["version"],
                         entry_source=principal.entry_source,
                         payload=_actor_context(principal, host_principal))
            result = get_in_tx(conn, out["memory_id"])
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return result


def update(principal, arguments: dict, *, host_principal=None) -> dict:
    from . import extras
    mid = arguments["memory_id"]
    return extras.update_text(
        principal.principal_id, mid, arguments["expected_version"],
        text=arguments.get("text"),
        original_title=arguments.get("original_title", extras._UNSET),
        diary_only=True,
        diary_words=arguments.get("our_words", extras._UNSET),
        audit_context=_actor_context(principal, host_principal))


def replace_words(conn, memory_id: str, words: list[dict], actor: str, now: str) -> None:
    """日记内的可选话语不强制绑定原文；保留未改引语已有的来源。

    word_id 仅允许属于当前日记，编辑整组与正文 CAS 同事务。改写过的
    引语清除旧 source_ref，避免把新文字伪装成旧来源的逐字摘录。
    """
    from .our_words import _validate_word
    if not isinstance(words, list):
        raise Forbidden("our_words must be an array", code="INVALID_ARGUMENT")
    # 先清派生引用，再删改话语；旧 words_fts/向量不能留下已移除 word_id。
    from ..retrieval.eligibility import remove_indexes
    remove_indexes(conn, memory_id)
    previous = {r["word_id"]: r for r in conn.execute(
        "SELECT * FROM memory_our_words WHERE memory_id=?", (memory_id,))}
    # 两阶段排序：先释放全部正序号，编辑器删除首句或重排时不会撞
    # UNIQUE(memory_id, ordinal)。事务失败时旧顺序自动回滚。
    for index, wid in enumerate(previous, 1):
        conn.execute("UPDATE memory_our_words SET ordinal=? WHERE word_id=?", (-index, wid))
    keep: set[str] = set()
    for ordinal, spec in enumerate(words, 1):
        word = _validate_word(spec)
        wid = spec.get("word_id")
        if wid:
            if wid not in previous or wid in keep:
                raise Forbidden("话语 ID 不属于本篇日记或重复", code="INVALID_ARGUMENT")
            old = previous[wid]
            changed = old["speaker"] != word["speaker"] or old["text"] != word["text"]
            conn.execute(
                "UPDATE memory_our_words SET ordinal=?, speaker=?, text=?, source_ref=?,"
                " source_binding_version=source_binding_version+? WHERE word_id=?",
                (ordinal, word["speaker"], word["text"],
                 None if changed else old["source_ref"], int(changed), wid))
        else:
            wid = f"ow_{uuid.uuid4().hex[:12]}"
            conn.execute(
                "INSERT INTO memory_our_words(word_id,memory_id,ordinal,speaker,text,"
                "source_ref,created_by,created_at) VALUES(?,?,?,?,?,NULL,?,?)",
                (wid, memory_id, ordinal, word["speaker"], word["text"], actor, now))
        keep.add(wid)
    for wid in previous.keys() - keep:
        conn.execute("DELETE FROM memory_our_words WHERE word_id=?", (wid,))


def pin(principal, memory_id: str, pinned: bool, *, host_principal=None) -> dict:
    if not isinstance(pinned, bool):
        raise Forbidden("pinned must be a boolean", code="INVALID_ARGUMENT")
    with db.formal() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            require_diary(conn, memory_id)
            row = conn.execute(
                "SELECT m.visibility, v.authored_by, p.memory_id AS pin_id FROM memories m"
                " JOIN memory_versions v ON v.memory_id=m.memory_id"
                " AND v.version_no=m.current_version_no"
                " LEFT JOIN diary_pins p ON p.memory_id=m.memory_id WHERE m.memory_id=?", (memory_id,)
            ).fetchone()
            summary = pin_summary(conn)
            if pinned and row["pin_id"] is None:
                if row["visibility"] != "active":
                    raise Forbidden("不可 pin 不可见的日记", code="DIARY_NOT_ACTIVE")
                if summary["total"] >= PIN_LIMIT:
                    raise Forbidden("已 pin 10 篇，请先取消一篇 pin", code="DIARY_PIN_LIMIT",
                                    http_status=409, pin_summary=summary)
                if row["authored_by"] == "qiaosheng" and summary["qiaosheng"] >= OWNER_PIN_LIMIT:
                    raise Forbidden("宿主用户的日记最多 pin 5 篇，请先取消一篇 pin",
                                    code="DIARY_OWNER_PIN_LIMIT", http_status=409,
                                    pin_summary=summary)
            if (row["pin_id"] is not None) != pinned:
                # pin 不伪装成正文编辑；bootstrap 指纹直接覆盖 pin 集合。
                if pinned:
                    conn.execute("INSERT INTO diary_pins(memory_id,pinned_at,pinned_by) VALUES(?,?,?)",
                                 (memory_id, datetime.now(timezone.utc).isoformat(), principal.principal_id))
                else:
                    conn.execute("DELETE FROM diary_pins WHERE memory_id=?", (memory_id,))
                audit.record(conn, "diary.pin_changed", principal.principal_id,
                             resource_id=memory_id, entry_source=principal.entry_source,
                             payload={"pinned": pinned, **_actor_context(principal, host_principal)})
            out = {"memory_id": memory_id, "pinned": pinned, "pin_summary": pin_summary(conn)}
            conn.execute("COMMIT")
            return out
        except Exception:
            conn.execute("ROLLBACK")
            raise
