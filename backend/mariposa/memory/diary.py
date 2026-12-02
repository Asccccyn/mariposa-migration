"""双作者日记：复用正式记忆桶，写入日期、作者、心情、已读、pin 与对称删除由 Mari 管理。

日记不是召回候选；只有已 pin 的日记进入开窗（带标题、日期、心情、正文、我们的话）。
编辑沿用当前版本 CAS 原地覆写，不保留正文历史。
写完/修改对自己算已读、对对方算未读；删除自己写的直删，删除对方写的需原作者审批。
"""
from __future__ import annotations

import calendar as pycal
import re
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .. import audit, db
from ..errors import AlreadyDecided, DiaryDispatchPending, Forbidden, MemoryDispatchPending, NotFound, VersionConflict
from ..retrieval.eligibility import is_diary, remove_indexes

PIN_LIMIT = 10
OWNER_PIN_LIMIT = 5
MOOD_MAX_LEN = 200
_READERS = ("qiaosheng", "jiaming")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def require_diary(conn, memory_id: str) -> None:
    if not is_diary(conn, memory_id):
        raise NotFound("diary not found", memory_id=memory_id)


def dispatch_permission(principal, arguments: dict, capability: str) -> dict:
    """Serialize mutation with permission to give this exact version to the model transport."""
    if not host_authorized(principal, capability):
        raise Forbidden("只有获授权的聊天宿主可确认记忆派发")
    diary_source = capability == "memory.diary.get"
    code_prefix = "DIARY" if diary_source else "MEMORY"
    operation_id = arguments.get("operation_id")
    memory_id = arguments.get("memory_id")
    action = arguments.get("action")
    version = arguments.get("version")
    if (not isinstance(operation_id, str) or not re.fullmatch(r"[A-Za-z0-9_:-]{1,128}", operation_id)
            or not isinstance(memory_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", memory_id)
            or action not in ("acquire", "release") or (action == "acquire" and (type(version) is not int or version < 1))):
        raise Forbidden("派发许可参数无效", code="INVALID_ARGUMENT")
    with db.formal_write() as conn:
        prior = conn.execute("SELECT binding_id,memory_id,version,phase FROM diary_dispatch_permissions WHERE operation_id=?",
                             (operation_id,)).fetchone()
        if prior and (prior["binding_id"] != principal.binding_id or prior["memory_id"] != memory_id):
            raise Forbidden("派发许可不属于此调用方")
        if action == "release":
            # Retain the closed identity even when the release reached Mari before an earlier timed-out acquire.
            conn.execute("INSERT INTO diary_dispatch_permissions VALUES(?,?,?,NULL,'released')"
                         " ON CONFLICT(operation_id) DO UPDATE SET phase='released'",
                         (operation_id, principal.binding_id, memory_id))
            return {"operation_id": operation_id, "phase": "released"}
        if prior and (prior["phase"] != "active" or prior["version"] != version):
            raise VersionConflict("派发许可已终止", code=f"{code_prefix}_DISPATCH_CLOSED")
        if diary_source:
            require_diary(conn, memory_id)
        current = conn.execute("SELECT current_version_no FROM memories WHERE memory_id=? AND visibility='active'", (memory_id,)).fetchone()
        if not current or current["current_version_no"] != version or is_diary(conn, memory_id) != diary_source:
            raise VersionConflict("来源已经变化", code=f"{code_prefix}_DISPATCH_STALE")
        if not prior:
            conn.execute("INSERT INTO diary_dispatch_permissions VALUES(?,?,?,?,'active')",
                         (operation_id, principal.binding_id, memory_id, version))
        return {"operation_id": operation_id, "phase": "active"}


def require_no_active_dispatch(conn, memory_id: str, *, diary_source: bool = True) -> None:
    if conn.execute("SELECT 1 FROM diary_dispatch_permissions WHERE memory_id=? AND phase='active' LIMIT 1",
                    (memory_id,)).fetchone():
        error = DiaryDispatchPending if diary_source else MemoryDispatchPending
        label = "日记" if diary_source else "记忆"
        raise error(f"{label}的模型请求正在收口，请用原操作键重试。", memory_id=memory_id, retryable=True)


def deny_delete(conn, memory_id: str) -> None:
    if is_diary(conn, memory_id):
        raise Forbidden("日记删除请走专用日记删除流程（自删直删、删对方需审批）",
                        code="DIARY_DELETE_FORBIDDEN")


def written_date(created_at: str) -> str:
    stamp = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(ZoneInfo("Asia/Shanghai")).date().isoformat()


def normalize_mood(mood) -> str | None:
    if mood is None:
        return None
    if not isinstance(mood, str):
        raise Forbidden("日记心情必须是字符串或 null", code="INVALID_ARGUMENT")
    cleaned = mood.strip()
    if not cleaned:
        return None
    if len(cleaned) > MOOD_MAX_LEN:
        raise Forbidden(f"日记心情超长（{len(cleaned)} > {MOOD_MAX_LEN} 字符）",
                        code="DIARY_MOOD_TOO_LONG", length=len(cleaned))
    return cleaned


def read_mood(conn, memory_id: str) -> str | None:
    row = conn.execute(
        "SELECT mood FROM diary_moods WHERE memory_id=?", (memory_id,)
    ).fetchone()
    if row is not None:
        return row["mood"]
    # 历史日记仅延续原有文字字段。
    legacy = conn.execute(
        "SELECT mood_text FROM memory_moods WHERE memory_id=?", (memory_id,)
    ).fetchone()
    return legacy["mood_text"] if legacy else None


def set_mood(conn, memory_id: str, mood, actor: str, now: str) -> str | None:
    val = normalize_mood(mood)
    # Once explicitly edited, the diary's current text supersedes the legacy text.
    conn.execute("DELETE FROM memory_moods WHERE memory_id=?", (memory_id,))
    if val is None:
        conn.execute("DELETE FROM diary_moods WHERE memory_id=?", (memory_id,))
        return None
    conn.execute(
        "INSERT INTO diary_moods(memory_id, mood, updated_by, updated_at)"
        " VALUES(?,?,?,?)"
        " ON CONFLICT(memory_id) DO UPDATE SET mood=excluded.mood,"
        " updated_by=excluded.updated_by, updated_at=excluded.updated_at",
        (memory_id, val, actor, now),
    )
    return val


def mark_read(conn, memory_id: str, reader_principal: str | None, now: str | None = None) -> None:
    if reader_principal not in _READERS:
        return
    conn.execute(
        "INSERT INTO diary_reads(memory_id, reader_principal, read_at)"
        " VALUES(?,?,?)"
        " ON CONFLICT(memory_id, reader_principal) DO UPDATE SET read_at=excluded.read_at",
        (memory_id, reader_principal, now or _now()),
    )


def is_unread(conn, memory_id: str, reader_principal: str | None) -> bool:
    if reader_principal not in _READERS:
        return False
    row = conn.execute(
        "SELECT 1 FROM diary_reads WHERE memory_id=? AND reader_principal=?",
        (memory_id, reader_principal),
    ).fetchone()
    return row is None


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


def decorate(conn, item: dict, *, reader_principal: str | None = None) -> dict:
    """给日记直读增加可信写入日期、轻量心情、pin、最近修改人与未读状态。"""
    mid = item["memory_id"]
    row = conn.execute("SELECT pinned_at, pinned_by FROM diary_pins WHERE memory_id=?", (mid,)).fetchone()
    edited = conn.execute(
        "SELECT actor_principal, occurred_at FROM audit_events"
        " WHERE resource_id=? AND event_type='memory.updated'"
        " ORDER BY occurred_at DESC, rowid DESC LIMIT 1", (mid,),
    ).fetchone()
    out = {
        **item,
        "mood": read_mood(conn, mid),
        "pinned": row is not None,
        "pinned_at": row["pinned_at"] if row else None,
        "pinned_by": row["pinned_by"] if row else None,
        "edited_by": edited["actor_principal"] if edited else None,
        "edited_at": edited["occurred_at"] if edited else None,
    }
    if reader_principal in _READERS:
        out["unread"] = is_unread(conn, mid, reader_principal)
    return out


def get(memory_id: str, *, reader_principal: str | None = None,
        mark_read_flag: bool = True) -> dict:
    if mark_read_flag and reader_principal in _READERS:
        with db.formal_write() as conn:
            item = get_in_tx(conn, memory_id, reader_principal=reader_principal)
            mark_read(conn, memory_id, reader_principal)
            item["unread"] = False
            return item
    with db.formal() as conn:
        conn.execute("BEGIN")
        try:
            return get_in_tx(conn, memory_id, reader_principal=reader_principal)
        finally:
            conn.execute("COMMIT")


def get_in_tx(conn, memory_id: str, *, reader_principal: str | None = None) -> dict:
    from . import service as memory
    try:
        require_diary(conn, memory_id)
    except NotFound:
        if reader_principal in _READERS:
            deletion = conn.execute(
                "SELECT d.actor_principal,d.occurred_at,"
                " COALESCE(json_extract(d.payload,'$.author'),c.actor_principal) AS author,"
                " COALESCE(json_extract(d.payload,'$.created_at'),json_extract(c.payload,'$.created_at'),c.occurred_at) AS created_at"
                " FROM audit_events d LEFT JOIN audit_events c ON c.resource_id=d.resource_id AND c.event_type='diary.created'"
                " WHERE d.resource_id=? AND d.event_type='diary.deleted'"
                " ORDER BY d.occurred_at DESC, d.rowid DESC LIMIT 1", (memory_id,),
            ).fetchone()
            if deletion and deletion["actor_principal"] in _READERS:
                raise NotFound("diary deleted", code="DIARY_DELETED", http_status=410, memory_id=memory_id,
                               deleted_by=deletion["actor_principal"], deleted_at=deletion["occurred_at"],
                               created_at=deletion["created_at"], author=deletion["author"]) from None
        raise
    item = decorate(conn, memory.get_representation(conn, memory_id), reader_principal=reader_principal)
    item["our_words"] = [dict(row) for row in conn.execute(
        "SELECT word_id, ordinal, speaker, text, created_by, created_at"
        " FROM memory_our_words WHERE memory_id=? ORDER BY ordinal, word_id", (memory_id,))]
    item["pin_summary"] = pin_summary(conn)
    return item


def host_authorized(principal, capability: str) -> bool:
    return (principal.entry_source == "estomago_builtin"
            and bool(principal.capabilities_allowlist)
            and capability in principal.capabilities_allowlist)


def host_actor(principal, capability: str):
    """仅显式授权的 est 宿主 HTTP 能力可代表已登录用户读写。

    业务参数中没有 actor。普通模型能力始终使用自己的认证身份；
    此能力同时在 MCP 发现和执行面禁用。
    """
    if not host_authorized(principal, capability):
        raise Forbidden("该操作仅允许获授权的 est 用户页面", code="DIARY_OWNER_HOST_REQUIRED")
    return replace(principal, principal_id="qiaosheng", display_name="宿主用户",
                   kind="human", origin_trigger="direct")


def _actor_context(principal, host_principal=None) -> dict:
    return {"binding_id": principal.binding_id,
            "host_principal": host_principal.principal_id if host_principal else None}


def create(principal, original_title: str, text: str, our_words=None, *,
           mood=None, host_principal=None, conn=None) -> dict:
    from . import service as memory
    mood_val = normalize_mood(mood)
    with db.formal_write(conn) as conn:
        now = _now()
        out = memory.hold_in_tx(
            conn, principal, text, original_title=original_title,
            categories=["diary"], creation_mode="contemporaneous",
            entry_source=principal.entry_source, now=now, diary_entry=True)
        if our_words is not None:
            replace_words(conn, out["memory_id"], our_words, principal.principal_id, now)
        mark_read(conn, out["memory_id"], principal.principal_id, now)
        if mood_val is not None:
            set_mood(conn, out["memory_id"], mood_val, principal.principal_id, now)
        audit.record(conn, "diary.created", principal.principal_id,
                     resource_id=out["memory_id"], resource_version=out["version"],
                     entry_source=principal.entry_source,
                     payload={**_actor_context(principal, host_principal), "created_at": now})
        return get_in_tx(conn, out["memory_id"], reader_principal=principal.principal_id)


def update(principal, arguments: dict, *, host_principal=None, conn=None) -> dict:
    from . import extras
    mid = arguments["memory_id"]
    with db.formal_write(conn) as conn:
        result = extras.update_text(
            principal.principal_id, mid, arguments["expected_version"],
            text=arguments.get("text"),
            original_title=arguments.get("original_title", extras._UNSET),
            diary_only=True,
            diary_words=arguments.get("our_words", extras._UNSET),
            diary_mood=arguments.get("mood", extras._UNSET),
            audit_context=_actor_context(principal, host_principal), conn=conn)
        if arguments.get("notify_again") is True:
            audit.record(conn, "diary.remind_again", principal.principal_id, resource_id=mid,
                         resource_version=result["version"], entry_source=principal.entry_source)
        return result


def replace_words(conn, memory_id: str, words: list[dict], actor: str, now: str) -> None:
    """编辑整组日记话语，保留属于本篇的稳定 word_id。"""
    from .our_words import _validate_word
    if not isinstance(words, list):
        raise Forbidden("our_words must be an array", code="INVALID_ARGUMENT")
    # 先清派生引用，再删改话语；旧 words_fts/向量不能留下已移除 word_id。
    remove_indexes(conn, memory_id)
    previous = {row["word_id"] for row in conn.execute(
        "SELECT word_id FROM memory_our_words WHERE memory_id=?", (memory_id,))}
    # 两阶段排序：先释放全部正序号，编辑器删除首句或重排时不会撞
    # UNIQUE(memory_id, ordinal)。事务失败时旧顺序自动回滚。
    for index, wid in enumerate(previous, 1):
        conn.execute("UPDATE memory_our_words SET ordinal=? WHERE word_id=?", (-index, wid))
    keep: set[str] = set()
    for ordinal, spec in enumerate(words, 1):
        if isinstance(spec, dict) and "source_ref" in spec:
            raise Forbidden("日记话语不绑定原文", code="DIARY_SOURCE_FORBIDDEN")
        word = _validate_word(spec)
        wid = spec.get("word_id")
        if wid:
            if wid not in previous or wid in keep:
                raise Forbidden("话语 ID 不属于本篇日记或重复", code="INVALID_ARGUMENT")
            conn.execute(
                "UPDATE memory_our_words SET ordinal=?, speaker=?, text=? WHERE word_id=?",
                (ordinal, word["speaker"], word["text"], wid))
        else:
            wid = f"ow_{uuid.uuid4().hex[:12]}"
            conn.execute(
                "INSERT INTO memory_our_words(word_id,memory_id,ordinal,speaker,text,"
                "created_by,created_at) VALUES(?,?,?,?,?,?,?)",
                (wid, memory_id, ordinal, word["speaker"], word["text"], actor, now))
        keep.add(wid)
    for wid in previous - keep:
        conn.execute("DELETE FROM memory_our_words WHERE word_id=?", (wid,))


def pin(principal, memory_id: str, pinned: bool, *, host_principal=None, conn=None) -> dict:
    if not isinstance(pinned, bool):
        raise Forbidden("pinned must be a boolean", code="INVALID_ARGUMENT")
    with db.formal_write(conn) as conn:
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
                             (memory_id, _now(), principal.principal_id))
            else:
                conn.execute("DELETE FROM diary_pins WHERE memory_id=?", (memory_id,))
            audit.record(conn, "diary.pin_changed", principal.principal_id,
                         resource_id=memory_id, entry_source=principal.entry_source,
                         payload={"pinned": pinned, **_actor_context(principal, host_principal)})
        return {"memory_id": memory_id, "pinned": pinned, "pin_summary": pin_summary(conn)}


# ---------------------------------------------------------------- 对称删除生命周期

def _verified_author(conn, memory_id: str) -> str:
    require_diary(conn, memory_id)
    row = conn.execute(
        "SELECT v.authored_by FROM memories m JOIN memory_versions v"
        " ON v.memory_id=m.memory_id AND v.version_no=m.current_version_no"
        " WHERE m.memory_id=?", (memory_id,),
    ).fetchone()
    if row is None or row["authored_by"] not in _READERS:
        raise Forbidden("这篇日记的作者待核实",
                        code="DIARY_AUTHOR_UNKNOWN", http_status=409, memory_id=memory_id)
    return row["authored_by"]


def _physical_delete_diary(conn, memory_id: str, actor: str, *,
                           host_principal=None, path: str = "self_delete") -> None:
    """同事务物理删除日记正本及全部附属/派生记录。"""
    require_no_active_dispatch(conn, memory_id)
    origin = conn.execute(
        "SELECT m.created_at,v.authored_by FROM memories m JOIN memory_versions v"
        " ON v.memory_id=m.memory_id AND v.version_no=m.current_version_no WHERE m.memory_id=?", (memory_id,),
    ).fetchone()
    remove_indexes(conn, memory_id)
    conn.execute("DELETE FROM memory_source_binding_members WHERE binding_id IN"
                 " (SELECT binding_id FROM memory_source_bindings WHERE memory_id=?)", (memory_id,))
    # Event spans cascade with their binding. Source messages remain independent.
    conn.execute("DELETE FROM memory_source_bindings WHERE memory_id=?", (memory_id,))
    conn.execute("DELETE FROM memory_relations WHERE from_memory=? OR to_memory=?",
                 (memory_id, memory_id))
    for table in ("diary_pins", "diary_reads", "diary_moods",
                  "memory_categories", "memory_moods", "memory_mood_tags",
                  "memory_our_words", "memory_recollections",
                  "memory_view_receipts", "memory_keeps",
                  "i_revision_memory_relations", "plan_memory_links",
                  "memory_versions"):
        conn.execute(f"DELETE FROM {table} WHERE memory_id=?", (memory_id,))
    conn.execute("DELETE FROM memories WHERE memory_id=?", (memory_id,))
    now = _now()
    conn.execute(
        "UPDATE diary_deletion_requests SET status='superseded', decided_at=?"
        " WHERE memory_id=? AND status='pending'",
        (now, memory_id),
    )
    conn.execute(
        "UPDATE deletion_requests SET status='superseded', decided_at=?"
        " WHERE memory_id=? AND status='pending'",
        (now, memory_id),
    )
    audit.record(conn, "diary.deleted", actor,
                 resource_id=memory_id, resource_version=0,
                 payload={"path": path,
                          "author": origin["authored_by"] if origin else None,
                          "created_at": origin["created_at"] if origin else None,
                          "host_principal": host_principal.principal_id if host_principal else None})


_REQUEST_PROJECTION = """
    SELECT r.*, m.created_at AS diary_created_at, v.original_title, v.authored_by AS diary_author
    FROM diary_deletion_requests r
    LEFT JOIN memories m ON m.memory_id=r.memory_id
    LEFT JOIN memory_versions v ON v.memory_id=m.memory_id AND v.version_no=m.current_version_no
"""


def _request_item(row) -> dict:
    item = dict(row)
    created_at = item.pop("diary_created_at")
    author = item.pop("diary_author")
    item["deleted"] = created_at is None
    if created_at is None:
        item.pop("original_title")
    else:
        item["written_date"] = written_date(created_at)
        item["author"] = author if author in _READERS else "unknown"
    return item


def deletion_receipt(conn, request_id: str) -> dict:
    row = conn.execute(_REQUEST_PROJECTION + " WHERE r.request_id=?", (request_id,)).fetchone()
    if row is None:
        raise NotFound("diary deletion request not found", request_id=request_id)
    item = _request_item(row)
    return {
        "request_id": request_id, "memory_id": item["memory_id"],
        "status": "pending_approval" if item["status"] == "pending" else item["status"],
        "deleted": item["deleted"], "request": item, "pin_summary": pin_summary(conn),
    }


def delete(principal, memory_id: str, reason: str | None = None, *,
           host_principal=None, conn=None) -> dict:
    """对称日记删除：自己写的直接物理删除；删对方写的创建审批申请。"""
    with db.formal_write(conn) as conn:
        author = _verified_author(conn, memory_id)
        if author == principal.principal_id:
            _physical_delete_diary(conn, memory_id, principal.principal_id,
                                   host_principal=host_principal, path="self_delete")
            return {
                "memory_id": memory_id,
                "status": "deleted",
                "deleted": True, "author": author,
                "pin_summary": pin_summary(conn),
            }
        cleaned_reason = (reason or "").strip()
        if not cleaned_reason:
            raise Forbidden("删除对方的日记必须说明理由并经对方审批",
                            code="DIARY_DELETE_REASON_REQUIRED")
        pending = conn.execute(
            "SELECT request_id FROM diary_deletion_requests"
            " WHERE memory_id=? AND status='pending'",
            (memory_id,),
        ).fetchone()
        if pending is not None:
            raise Forbidden("这篇日记已有待审批的删除申请",
                            code="CONFLICT", http_status=409,
                            request_id=pending["request_id"])
        approver = author
        rid = f"ddr_{uuid.uuid4().hex[:14]}"
        now = _now()
        conn.execute(
            "INSERT INTO diary_deletion_requests(request_id, memory_id,"
            " requester_principal, approver_principal, reason, status, created_at)"
            " VALUES(?,?,?,?,?,'pending',?)",
            (rid, memory_id, principal.principal_id, approver, cleaned_reason, now),
        )
        audit.record(conn, "diary.deletion_requested", principal.principal_id,
                     resource_id=memory_id, entry_source=principal.entry_source,
                     payload={"request_id": rid, "approver": approver,
                              **_actor_context(principal, host_principal)})
        return deletion_receipt(conn, rid)


def delete_requests_list(principal, *, status: str | None = None,
                         memory_id: str | None = None,
                         role: str = "all", request_id: str | None = None,
                         cursor: dict | None = None, limit: int = 200) -> dict:
    if role not in ("all", "approver", "requester"):
        raise Forbidden("role 必须是 all / approver / requester", code="INVALID_ARGUMENT")
    where: list[str] = []
    params: list = []
    if role == "approver":
        where.append("r.approver_principal=?")
        params.append(principal.principal_id)
    elif role == "requester":
        where.append("r.requester_principal=?")
        params.append(principal.principal_id)
    else:
        where.append("(r.approver_principal=? OR r.requester_principal=?)")
        params.extend([principal.principal_id, principal.principal_id])
    if status:
        where.append("r.status=?")
        params.append(status)
    if memory_id:
        where.append("r.memory_id=?")
        params.append(memory_id)
    if request_id:
        where.append("r.request_id=?")
        params.append(request_id)
    if cursor:
        where.append("(r.created_at,r.request_id)<(?,?)")
        params.extend((cursor["created_at"], cursor["request_id"]))
    with db.formal() as conn:
        rows = conn.execute(
            _REQUEST_PROJECTION + " WHERE " + " AND ".join(where)
            + " ORDER BY r.created_at DESC,r.request_id DESC LIMIT ?", (*params, limit + 1),
        ).fetchall()
        items = [_request_item(row) for row in rows[:limit]]
    next_cursor = ({key: items[-1][key] for key in ("created_at", "request_id")}
                   if len(rows) > limit else None)
    return {"items": items, "count": len(items), "next_cursor": next_cursor, "has_more": next_cursor is not None}


def delete_decide(principal, request_id: str, decision: str,
                  rejection_reason: str | None = None, *,
                  host_principal=None, conn=None) -> dict:
    decision = (decision or "").strip().lower()
    if decision not in ("approve", "reject"):
        raise Forbidden("decision 必须是 approve 或 reject", code="INVALID_ARGUMENT")
    cleaned_reject = (rejection_reason or "").strip()
    if decision == "reject" and not cleaned_reject:
        raise Forbidden("拒绝删除申请必须填写理由", code="INVALID_ARGUMENT")
    with db.formal_write(conn) as conn:
        row = conn.execute(
            "SELECT * FROM diary_deletion_requests WHERE request_id=?",
            (request_id,),
        ).fetchone()
        if row is None:
            raise NotFound("diary deletion request not found", request_id=request_id)
        if row["approver_principal"] != principal.principal_id:
            raise Forbidden("只有日记原作者可以审批该删除申请", code="OWNER_MISMATCH")
        if row["status"] != "pending":
            raise AlreadyDecided("该删除申请已处理", status=row["status"])
        now = _now()
        if decision == "reject":
            conn.execute(
                "UPDATE diary_deletion_requests SET status='rejected',"
                " rejection_reason=?, decided_at=? WHERE request_id=?",
                (cleaned_reject, now, request_id),
            )
            audit.record(conn, "diary.deletion_rejected", principal.principal_id,
                         resource_id=row["memory_id"], entry_source=principal.entry_source,
                         payload={"request_id": request_id,
                                  **_actor_context(principal, host_principal)})
        else:
            # 先将本申请标 approved，再执行物理删（避免被 _physical_delete_diary 误标 superseded）
            conn.execute(
                "UPDATE diary_deletion_requests SET status='approved', decided_at=?"
                " WHERE request_id=?",
                (now, request_id),
            )
            if _verified_author(conn, row["memory_id"]) != principal.principal_id:
                raise Forbidden("原作者需重新核实", code="OWNER_MISMATCH")
            _physical_delete_diary(conn, row["memory_id"], principal.principal_id,
                                   host_principal=host_principal, path="approved_delete")
            audit.record(conn, "diary.deletion_approved", principal.principal_id,
                         resource_id=row["memory_id"], entry_source=principal.entry_source,
                         payload={"request_id": request_id,
                                  **_actor_context(principal, host_principal)})
        return deletion_receipt(conn, request_id)


def delete_withdraw(principal, request_id: str, *,
                    host_principal=None, conn=None) -> dict:
    with db.formal_write(conn) as conn:
        row = conn.execute(
            "SELECT * FROM diary_deletion_requests WHERE request_id=?",
            (request_id,),
        ).fetchone()
        if row is None:
            raise NotFound("diary deletion request not found", request_id=request_id)
        if row["requester_principal"] != principal.principal_id:
            raise Forbidden("只能撤回自己发起的删除申请", code="OWNER_MISMATCH")
        if row["status"] != "pending":
            raise AlreadyDecided("只有待审批的申请可以撤回", status=row["status"])
        now = _now()
        conn.execute(
            "UPDATE diary_deletion_requests SET status='withdrawn', decided_at=?"
            " WHERE request_id=?",
            (now, request_id),
        )
        audit.record(conn, "diary.deletion_withdrawn", principal.principal_id,
                     resource_id=row["memory_id"], entry_source=principal.entry_source,
                     payload={"request_id": request_id,
                              **_actor_context(principal, host_principal)})
        return deletion_receipt(conn, request_id)


# ---------------------------------------------------------------- 日历同步

def calendar(period: str, after: str | None = None, limit: int = 50,
             reader_principal: str | None = None) -> dict:
    """按上海时区实际写入日（written_date）返回日记月计数或日列表。

    心跳/聊天/网页写的日记全部正常纳入日历显示。
    """
    tz = ZoneInfo("Asia/Shanghai")
    try:
        if len(period) == 7:
            dt = datetime.strptime(period, "%Y-%m")
            last_day = pycal.monthrange(dt.year, dt.month)[1]
            start_local = datetime(dt.year, dt.month, 1, 0, 0, 0, tzinfo=tz)
            end_local = datetime(dt.year, dt.month, last_day, 0, 0, 0, tzinfo=tz) + timedelta(days=1)
        elif len(period) == 10:
            dt = datetime.strptime(period, "%Y-%m-%d")
            start_local = datetime(dt.year, dt.month, dt.day, 0, 0, 0, tzinfo=tz)
            end_local = start_local + timedelta(days=1)
        else:
            raise ValueError("bad period")
    except ValueError:
        raise Forbidden("无效日历日期", code="INVALID_ARGUMENT")
    # 宽取前后 1 天 UTC 范围再按真实上海时区 written_date 精确筛选，规避混合时区后缀偏差
    wide_start = (start_local - timedelta(days=1)).astimezone(timezone.utc).isoformat()
    wide_end = (end_local + timedelta(days=1)).astimezone(timezone.utc).isoformat()
    with db.formal() as conn:
        rows = conn.execute(
            "SELECT m.memory_id, m.created_at, m.updated_at, m.current_version_no,"
            " v.original_title, v.authored_by, v.event_text, v.hold_text,"
            " EXISTS (SELECT 1 FROM diary_pins p WHERE p.memory_id=m.memory_id) AS pinned"
            " FROM memories m JOIN memory_versions v ON v.memory_id=m.memory_id"
            " AND v.version_no=m.current_version_no"
            " WHERE m.visibility='active'"
            " AND EXISTS (SELECT 1 FROM memory_categories mc"
            " WHERE mc.memory_id=m.memory_id AND mc.category='diary')"
            " AND m.created_at >= ? AND m.created_at <= ?"
            " ORDER BY m.created_at DESC, m.memory_id DESC",
            (wide_start, wide_end),
        ).fetchall()
        if len(period) == 7:
            buckets: dict[str, dict[str, int]] = {}
            for r in rows:
                wd = written_date(r["created_at"])
                if not wd.startswith(period + "-"):
                    continue
                entry = buckets.setdefault(wd, {"total": 0, "qiaosheng": 0, "jiaming": 0})
                entry["total"] += 1
                if r["authored_by"] == "qiaosheng":
                    entry["qiaosheng"] += 1
                elif r["authored_by"] == "jiaming":
                    entry["jiaming"] += 1
            days = [{"date": d, **buckets[d]} for d in sorted(buckets)]
            return {"days": days}

        matched = []
        for r in rows:
            wd = written_date(r["created_at"])
            if wd != period:
                continue
            matched.append(r)
        # 日视图按 memory_id 升序稳定翻页（与 memory.calendar 一致）
        matched.sort(key=lambda r: r["memory_id"])
        if after:
            matched = [r for r in matched if r["memory_id"] > after]
        page = matched[:limit]
        has_more = len(matched) > limit
        next_cursor = page[-1]["memory_id"] if has_more and page else None
        items = []
        for r in page:
            raw_author = r["authored_by"]
            known_author = raw_author if raw_author in _READERS else "unknown"
            body = r["event_text"] if r["event_text"] is not None else (r["hold_text"] or "")
            item = {
                "memory_id": r["memory_id"],
                "version": r["current_version_no"],
                "original_title": r["original_title"] or (body[:12] or "(无标题)"),
                "author": known_author,
                "written_date": period,
                "mood": read_mood(conn, r["memory_id"]),
                "pinned": bool(r["pinned"]),
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }
            if reader_principal in _READERS:
                item["unread"] = is_unread(conn, r["memory_id"], reader_principal)
            items.append(item)
        return {
            "date": period,
            "items": items,
            "next_cursor": next_cursor,
            "has_more": has_more,
        }
