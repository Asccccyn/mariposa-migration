"""I：char自行维护的当前自我 + 可按需查阅的版本历史。

- 只有char能新增/修改/恢复 I；宿主用户只能提建议；
- 每个 I 条目只有最新 revision 生效；旧 revision 默认不注入、不进普通召回；
- 当前态只暴露 has_history/history_count，历史正文须显式读取；
- restore 也创建新 revision，绝不把 current 指针直接倒回旧版；
- 修改可带理由、参考旧 revision，并可绑定记忆桶供之后沿 relation 回看；
- 旧 Self/Home 不自动改名成 I；既有正式 I 只安全迁成 i_main 条目。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from .. import audit, db
from ..errors import Forbidden, NotFound, VersionConflict
from ..memory.service import canonical_hash
from ..relations.corrections import atomic_write


def _i_identity_payload(action: str, **fields) -> dict:
    """P4（四仓审计 20261106）：I 写链操作身份载荷。"""
    return {"action": action, **fields}


def create_payload_from_request(args: dict) -> dict:
    """RM01（复审 20261106）：I 操作身份载荷的**唯一实现**——业务写入
    （item_create 的 atomic_write）与 transport 崩溃恢复的 payload 比较
    共用这一份；content 的领域规范化（strip）只在这里发生。旧实现 transport
    侧用请求原文另拼载荷：领域已提交、外层回执前进程中断后，同请求重试被
    误判"另一次不同内容的操作"（IDEMPOTENCY_CONFLICT 409）。"""
    return _i_identity_payload(
        "create",
        content=_require_content(args.get("content")),
        change_reason=args.get("change_reason"),
        relations=args.get("relations"))


def revise_payload_from_request(args: dict) -> dict:
    """RM01：同 create——revise 身份载荷唯一实现（见 create_payload_from_request）。"""
    return _i_identity_payload(
        "revise",
        item_id=args.get("item_id"),
        content=_require_content(args.get("content")),
        expected_revision=args.get("expected_revision"),
        change_reason=args.get("change_reason"),
        informed_by_revision=args.get("informed_by_revision"),
        relations=args.get("relations"))


def restore_payload_from_request(args: dict) -> dict:
    """RM01：同 create——restore 身份载荷唯一实现（见 create_payload_from_request）。"""
    return _i_identity_payload(
        "restore",
        item_id=args.get("item_id"),
        restore_revision=args.get("restore_revision"),
        expected_revision=args.get("expected_revision"),
        change_reason=args.get("change_reason"),
        relations=args.get("relations"))

DOC_ID = "i_main"
_RELATION_TYPES = {'changed_because_of', 'clarified_by', 'informed_by', 'related_to'}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _require_jiaming(principal_id: str) -> None:
    if principal_id != "jiaming":
        raise Forbidden("only jiaming writes I", principal=principal_id)


def _require_content(content: str) -> str:
    text = str(content or "").strip()
    if not text:
        raise Forbidden("I content required", code="INVALID_ARGUMENT")
    return text


def _item_row(conn, item_id: str):
    row = conn.execute(
        "SELECT * FROM i_items WHERE item_id=?", (item_id,)
    ).fetchone()
    if row is None:
        raise NotFound("I item not found", item_id=item_id)
    return row


def _revision_row(conn, item_id: str, revision: int):
    row = conn.execute(
        "SELECT * FROM i_item_revisions WHERE item_id=? AND revision=?",
        (item_id, revision),
    ).fetchone()
    if row is None:
        raise NotFound("I revision not found", item_id=item_id,
                       revision=revision)
    return row


def _current_items(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT i.item_id, i.position, i.current_revision, i.updated_at,"
        " r.content, r.authored_by"
        " FROM i_items i JOIN i_item_revisions r"
        " ON r.item_id=i.item_id AND r.revision=i.current_revision"
        " ORDER BY i.position, i.item_id"
    ).fetchall()
    out = []
    for row in rows:
        rev = int(row["current_revision"])
        out.append({
            "item_id": row["item_id"],
            "position": row["position"],
            "content": row["content"],
            "revision": rev,
            "authored_by": row["authored_by"],
            "updated_at": row["updated_at"],
            "has_history": rev > 1,
            "history_count": max(0, rev - 1),
            "history_hint": (
                "有历史版本；需要时调用 i.item.history 主动查阅"
                if rev > 1 else None
            ),
        })
    return out


def _render_current(items: list[dict]) -> str | None:
    return "\n\n".join(i["content"] for i in items) if items else None


def _validate_relations(conn, relations: list[dict] | None) -> list[dict]:
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for rel in relations or []:
        if not isinstance(rel, dict):
            raise Forbidden("I relation must be an object",
                            code="INVALID_ARGUMENT")
        memory_id = str(rel.get("memory_id", "")).strip()
        relation_type = str(rel.get("relation_type", "related_to")).strip() or "related_to"
        if relation_type == "related":
            # v2.0 词名收口：I 侧同义词 related → related_to（§4）
            relation_type = "related_to"
        if not memory_id:
            raise Forbidden("memory_id required for I relation",
                            code="INVALID_ARGUMENT")
        if relation_type not in _RELATION_TYPES:
            raise Forbidden("invalid I relation_type", code="INVALID_ARGUMENT",
                            relation_type=relation_type)
        if conn.execute("SELECT 1 FROM memories WHERE memory_id=?",
                        (memory_id,)).fetchone() is None:
            raise NotFound("memory for I relation not found", memory_id=memory_id)
        key = (memory_id, relation_type)
        if key not in seen:
            seen.add(key)
            out.append({"memory_id": memory_id,
                        "relation_type": relation_type})
    return out


def _insert_relations(conn, item_id: str, revision: int,
                      relations: list[dict], now: str) -> None:
    for rel in relations:
        import uuid as _u
        conn.execute(
            "INSERT OR IGNORE INTO i_revision_memory_relations("
            " relation_id, item_id, revision, memory_id, relation_type,"
            " created_at) VALUES(?,?,?,?,?,?)",
            (f"irr_{_u.uuid4().hex[:16]}", item_id, revision,
             rel["memory_id"], rel["relation_type"], now),
        )


def _relations_for(conn, item_id: str, revision: int) -> list[dict]:
    rows = conn.execute(
        "SELECT relation_id, memory_id, relation_type, created_at"
        " FROM i_revision_memory_relations"
        " WHERE item_id=? AND revision=?"
        " ORDER BY relation_type, memory_id",
        (item_id, revision),
    ).fetchall()
    return [dict(r) for r in rows]


def _append_document_snapshot(conn, principal_id: str, now: str) -> int:
    """兼容旧 i.get/i.versions：条目变化后追加一份当前整体快照。"""
    content = _render_current(_current_items(conn))
    if content is None:
        raise Forbidden("cannot snapshot empty I", code="INVALID_ARGUMENT")
    doc = conn.execute("SELECT * FROM i_documents WHERE doc_id=?",
                       (DOC_ID,)).fetchone()
    if doc is None:
        version = 1
        conn.execute(
            "INSERT INTO i_documents(doc_id, current_version_no, updated_at)"
            " VALUES(?,?,?)", (DOC_ID, version, now))
    else:
        version = int(doc["current_version_no"]) + 1
        conn.execute(
            "UPDATE i_documents SET current_version_no=?, updated_at=?"
            " WHERE doc_id=?", (version, now, DOC_ID))
    payload = {"content": content, "authored_by": principal_id}
    conn.execute(
        "INSERT INTO i_versions(doc_id, version_no, content, authored_by,"
        " payload_hash, created_at) VALUES(?,?,?,?,?,?)",
        (DOC_ID, version, content, principal_id,
         canonical_hash(payload), now))
    return version


def get(conn=None) -> dict:
    # CB-044（2026-10-02 审计 P2）：items 与 document 同一读事务——
    # 此前两次 SELECT 之间可插入 item_revise，返回旧正文/revision1
    # 挂新 version2 的混合快照。BEGIN（DEFERRED）在首个读时定快照；
    # 调用方（Bootstrap 装配）可传 conn 共享同一读事务边界。
    if conn is not None:
        return _get_snapshot(conn)
    with db.formal() as c:
        c.execute("BEGIN")
        try:
            return _get_snapshot(c)
        finally:
            c.execute("COMMIT")


def _get_snapshot(conn) -> dict:
    items = _current_items(conn)
    doc = conn.execute("SELECT * FROM i_documents WHERE doc_id=?",
                       (DOC_ID,)).fetchone()
    if not items:
        return {"doc_id": DOC_ID, "content": None, "version": 0,
                "items": [], "item_count": 0,
                "note": "I 尚未落笔；由char写入"}
    return {
        "doc_id": DOC_ID,
        "content": _render_current(items),
        "version": int(doc["current_version_no"]) if doc else 0,
        "items": items,
        "item_count": len(items),
        "note": None,
    }


def write(principal_id: str, content: str,
          expected_version: int | None = None) -> dict:
    """旧整篇 I API：只在单条 i_main 模式保留兼容。"""
    _require_jiaming(principal_id)
    text = _require_content(content)
    now = _now()
    with db.formal() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            items = _current_items(conn)
            doc = conn.execute("SELECT * FROM i_documents WHERE doc_id=?",
                               (DOC_ID,)).fetchone()
            current_doc_version = int(doc["current_version_no"]) if doc else 0
            if expected_version is not None and \
                    int(expected_version) != current_doc_version:
                raise VersionConflict("I version moved",
                                      expected=expected_version,
                                      current=current_doc_version)
            if not items:
                conn.execute(
                    "INSERT INTO i_items(item_id, position, current_revision,"
                    " created_at, updated_at) VALUES(?,0,1,?,?)",
                    (DOC_ID, now, now))
                payload = {"content": text, "change_type": "create"}
                conn.execute(
                    "INSERT INTO i_item_revisions("
                    " item_id, revision, content, authored_by, change_type,"
                    " based_on_revision, restored_from_revision,"
                    " informed_by_revision, change_reason, payload_hash, created_at)"
                    " VALUES(?,1,?,?, 'create',NULL,NULL,NULL,NULL,?,?)",
                    (DOC_ID, text, principal_id,
                     canonical_hash(payload), now))
            else:
                if len(items) != 1 or items[0]["item_id"] != DOC_ID:
                    raise Forbidden(
                        "I is in item mode; use i.item.create/revise/restore",
                        code="I_ITEM_MODE_REQUIRED")
                current = int(items[0]["revision"])
                new_revision = current + 1
                payload = {"content": text, "change_type": "revise",
                           "based_on_revision": current}
                conn.execute(
                    "INSERT INTO i_item_revisions("
                    " item_id, revision, content, authored_by, change_type,"
                    " based_on_revision, restored_from_revision,"
                    " informed_by_revision, change_reason, payload_hash, created_at)"
                    " VALUES(?,?,?,?, 'revise', ?,NULL,NULL,?,?,?)",
                    (DOC_ID, new_revision, text, principal_id, current,
                     "compat i.write", canonical_hash(payload), now))
                conn.execute(
                    "UPDATE i_items SET current_revision=?, updated_at=?"
                    " WHERE item_id=?", (new_revision, now, DOC_ID))
            new_version = _append_document_snapshot(conn, principal_id, now)
            audit.record(conn, "i.written", principal_id, resource_id=DOC_ID,
                         resource_version=new_version,
                         payload={"bytes": len(text), "compat": True})
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return {"doc_id": DOC_ID, "version": new_version}


def versions_read() -> list[dict]:
    with db.formal() as conn:
        rows = conn.execute(
            "SELECT version_no, content, authored_by, payload_hash, created_at"
            " FROM i_versions WHERE doc_id=? ORDER BY version_no",
            (DOC_ID,)).fetchall()
    if not rows:
        raise NotFound("I document has no versions")
    return [dict(r) for r in rows]


def items_list() -> list[dict]:
    """列出当前生效 I 条目；不带任何旧 revision 正文。"""
    with db.formal() as conn:
        return _current_items(conn)


def item_get(item_id: str) -> dict:
    """读取单条当前 I；历史只以 has_history 指针存在。"""
    with db.formal() as conn:
        row = _item_row(conn, item_id)
        rev = _revision_row(conn, item_id, int(row["current_revision"]))
        current = int(row["current_revision"])
        return {
            "item_id": item_id,
            "position": row["position"],
            "content": rev["content"],
            "revision": current,
            "authored_by": rev["authored_by"],
            "updated_at": row["updated_at"],
            "has_history": current > 1,
            "history_count": max(0, current - 1),
            "history_hint": (
                "有历史版本；需要时调用 i.item.history 主动查阅"
                if current > 1 else None
            ),
        }


def item_create(principal_id: str, content: str,
                change_reason: str | None = None,
                relations: list[dict] | None = None,
                operation_id: str | None = None) -> dict:
    """新增是一条全新的 I_ITEM，不伪装成既有条目的修改。

    P4（四仓审计 20261106，T01/T03）：带 operation_id 时走领域原子幂等——
    回执/条目/关系/文档版本同一事务提交；同 key 同参=重放原结果（提交丢响应
    重试不重复建 I），同 key 异参=结构化冲突，失败零痕迹。
    """
    _require_jiaming(principal_id)
    text = _require_content(content)

    def _tx(conn) -> dict:
        item_id = f"i_{uuid.uuid4().hex[:10]}"
        now = _now()
        if True:
            safe_relations = _validate_relations(conn, relations)
            position = conn.execute(
                "SELECT COALESCE(MAX(position), -1) + 1 AS p FROM i_items"
            ).fetchone()["p"]
            conn.execute(
                "INSERT INTO i_items(item_id, position, current_revision,"
                " created_at, updated_at) VALUES(?,?,1,?,?)",
                (item_id, position, now, now))
            payload = {"content": text, "change_type": "create",
                       "change_reason": change_reason}
            conn.execute(
                "INSERT INTO i_item_revisions("
                " item_id, revision, content, authored_by, change_type,"
                " based_on_revision, restored_from_revision, informed_by_revision,"
                " change_reason, payload_hash, created_at)"
                " VALUES(?,1,?,?, 'create',NULL,NULL,NULL,?,?,?)",
                (item_id, text, principal_id, change_reason,
                 canonical_hash(payload), now))
            _insert_relations(conn, item_id, 1, safe_relations, now)
            doc_version = _append_document_snapshot(conn, principal_id, now)
        audit.record(
            conn, "i.item.created", principal_id,
            resource_id=item_id, resource_version=1,
            payload={"doc_version": doc_version,
                     "relation_count": len(safe_relations)})
        return {"item_id": item_id, "revision": 1,
                "doc_version": doc_version, "has_history": False}

    if operation_id:
        return atomic_write(
            principal_id, "i.item.create", operation_id,
            create_payload_from_request({
                "content": content, "change_reason": change_reason,
                "relations": relations}),
            _tx)
    with db.formal() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            out = _tx(conn)
            conn.execute("COMMIT")
            return out
        except Exception:
            conn.execute("ROLLBACK")
            raise


def item_history(item_id: str) -> dict:
    """显式读取历史；旧 I 正文只通过这个窄通道进入上下文。"""
    with db.formal() as conn:
        item = _item_row(conn, item_id)
        current = int(item["current_revision"])
        rows = conn.execute(
            "SELECT * FROM i_item_revisions WHERE item_id=? ORDER BY revision",
            (item_id,)).fetchall()
        revisions = []
        for row in rows:
            data = dict(row)
            data["is_current"] = int(row["revision"]) == current
            data["relations"] = _relations_for(
                conn, item_id, int(row["revision"]))
            revisions.append(data)
    return {"item_id": item_id, "current_revision": current,
            "revisions": revisions}


def item_revise(principal_id: str, item_id: str, content: str,
                expected_revision: int, change_reason: str | None = None,
                informed_by_revision: int | None = None,
                relations: list[dict] | None = None,
                operation_id: str | None = None) -> dict:
    """修改当前 I：生成新 revision，可注明由某个旧 revision 重新启发。

    P4（四仓审计 20261106）：operation_id 同 create——同事务回执，重放原结果；
    新操作照旧走 CAS（expected_revision 拒绝旧版本并发写）。
    """
    _require_jiaming(principal_id)
    text = _require_content(content)

    def _tx(conn) -> dict:
        now = _now()
        if True:
            item = _item_row(conn, item_id)
            current = int(item["current_revision"])
            if current != int(expected_revision):
                raise VersionConflict("I item revision moved",
                                      expected=expected_revision,
                                      current=current)
            informed = None
            if informed_by_revision is not None:
                informed = int(informed_by_revision)
                if informed >= current:
                    raise Forbidden(
                        "informed_by_revision must be an older revision",
                        code="INVALID_ARGUMENT")
                _revision_row(conn, item_id, informed)
            safe_relations = _validate_relations(conn, relations)
            new_revision = current + 1
            payload = {
                "content": text,
                "change_type": "revise",
                "based_on_revision": current,
                "informed_by_revision": informed,
                "change_reason": change_reason,
            }
            conn.execute(
                "INSERT INTO i_item_revisions("
                " item_id, revision, content, authored_by, change_type,"
                " based_on_revision, restored_from_revision, informed_by_revision,"
                " change_reason, payload_hash, created_at)"
                " VALUES(?,?,?,?, 'revise', ?,NULL,?,?,?,?)",
                (item_id, new_revision, text, principal_id, current,
                 informed, change_reason, canonical_hash(payload), now))
            _insert_relations(conn, item_id, new_revision, safe_relations, now)
            conn.execute(
                "UPDATE i_items SET current_revision=?, updated_at=?"
                " WHERE item_id=?", (new_revision, now, item_id))
            doc_version = _append_document_snapshot(conn, principal_id, now)
        audit.record(
            conn, "i.item.revised", principal_id,
            resource_id=item_id, resource_version=new_revision,
            payload={"based_on_revision": current,
                     "informed_by_revision": informed,
                     "doc_version": doc_version,
                     "relation_count": len(safe_relations)})
        return {"item_id": item_id, "revision": new_revision,
                "doc_version": doc_version, "has_history": True}

    if operation_id:
        return atomic_write(
            principal_id, "i.item.revise", operation_id,
            revise_payload_from_request({
                "item_id": item_id, "content": content,
                "expected_revision": expected_revision,
                "change_reason": change_reason,
                "informed_by_revision": informed_by_revision,
                "relations": relations}),
            _tx)
    with db.formal() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            out = _tx(conn)
            conn.execute("COMMIT")
            return out
        except Exception:
            conn.execute("ROLLBACK")
            raise


def item_restore(principal_id: str, item_id: str, restore_revision: int,
                 expected_revision: int, change_reason: str | None = None,
                 relations: list[dict] | None = None,
                 operation_id: str | None = None) -> dict:
    """重新认可旧 I：复制旧内容成为一个新的当前 revision。

    P4（四仓审计 20261106）：operation_id 同 create——同事务回执，重放原结果。
    """
    _require_jiaming(principal_id)

    def _tx(conn) -> dict:
        now = _now()
        if True:
            item = _item_row(conn, item_id)
            current = int(item["current_revision"])
            if current != int(expected_revision):
                raise VersionConflict("I item revision moved",
                                      expected=expected_revision,
                                      current=current)
            target_no = int(restore_revision)
            if target_no >= current:
                raise Forbidden("restore_revision must be an older revision",
                                code="INVALID_ARGUMENT")
            target = _revision_row(conn, item_id, target_no)
            safe_relations = _validate_relations(conn, relations)
            new_revision = current + 1
            payload = {
                "content": target["content"],
                "change_type": "restore",
                "based_on_revision": current,
                "restored_from_revision": target_no,
                "change_reason": change_reason,
            }
            conn.execute(
                "INSERT INTO i_item_revisions("
                " item_id, revision, content, authored_by, change_type,"
                " based_on_revision, restored_from_revision, informed_by_revision,"
                " change_reason, payload_hash, created_at)"
                " VALUES(?,?,?,?, 'restore', ?,?,NULL,?,?,?)",
                (item_id, new_revision, target["content"], principal_id,
                 current, target_no, change_reason,
                 canonical_hash(payload), now))
            _insert_relations(conn, item_id, new_revision, safe_relations, now)
            conn.execute(
                "UPDATE i_items SET current_revision=?, updated_at=?"
                " WHERE item_id=?", (new_revision, now, item_id))
            doc_version = _append_document_snapshot(conn, principal_id, now)
        audit.record(
            conn, "i.item.restored", principal_id,
            resource_id=item_id, resource_version=new_revision,
            payload={"based_on_revision": current,
                     "restored_from_revision": target_no,
                     "doc_version": doc_version,
                     "relation_count": len(safe_relations)})
        return {"item_id": item_id, "revision": new_revision,
                "restored_from_revision": target_no,
                "doc_version": doc_version, "has_history": True}

    if operation_id:
        return atomic_write(
            principal_id, "i.item.restore", operation_id,
            restore_payload_from_request({
                "item_id": item_id,
                "restore_revision": restore_revision,
                "expected_revision": expected_revision,
                "change_reason": change_reason,
                "relations": relations}),
            _tx)
    with db.formal() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            out = _tx(conn)
            conn.execute("COMMIT")
            return out
        except Exception:
            conn.execute("ROLLBACK")
            raise


def suggest(principal_id: str, content: str) -> dict:
    """宿主用户提建议：待提议材料，不改正本（V2-I-01）。"""
    if principal_id != "qiaosheng":
        raise Forbidden("only qiaosheng files I suggestions",
                        principal=principal_id)
    if not content or not str(content).strip():
        raise Forbidden("suggestion content required",
                        code="INVALID_ARGUMENT")
    sid = f"isg_{uuid.uuid4().hex[:10]}"
    with db.formal() as conn:
        # P3 清理（2026-10-02 接续复审）：suggestion 写入与审计/outbox
        # 同一显式事务——异常窗口下不再出现业务记录与审计不原子
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "INSERT INTO i_suggestions(suggestion_id, suggested_by,"
                " content, created_at) VALUES(?,?,?,?)",
                (sid, principal_id, str(content), _now()))
            audit.record(conn, "i.suggestion.filed", principal_id,
                         resource_id=sid, payload={"bytes": len(content)})
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return {"suggestion_id": sid, "status": "open",
            "note": "建议已登记；是否落笔由char决定"}


def suggestions_list(status: str | None = None) -> list[dict]:
    with db.formal() as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM i_suggestions WHERE status=? ORDER BY created_at",
                (status,)).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM i_suggestions ORDER BY created_at").fetchall()
    return [dict(r) for r in rows]


def correct_item_relation(principal_id: str, relation_id: str,
                          correction_action: str, note: str | None = None,
                          replacement: dict | None = None,
                          conn=None) -> dict:
    """I 修订↔Memory 关系纠错（§P-R02/§5.5 I）。

    只删除错误的关系行并入纠错历史——不改该修订的 I 正文、不制造
    新修订规避（§5.5）；restore 旧修订不会复活已纠正的绑定
    （restore 复制的是修订正文与 based_on 链，关系按新修订重声明）。
    """
    from .. import db as _db
    from ..errors import Forbidden, NotFound
    from ..relations.corrections import record_correction
    # 接线权（她裁定 2026-10-07"我也可以连线，不管是 relation 还是
    # episode"）：关系结构对 qiaosheng 开放——只删/换错误关系行，不改
    # I 正文，与"我不改 i"不冲突
    if principal_id not in ("jiaming", "qiaosheng"):
        raise Forbidden("I 修订关系仅两人可变更（§5.6 + 接线权裁定）",
                        code="OWNER_MISMATCH")
    if correction_action not in ("remove_wrong_binding",
                                 "replace_wrong_binding"):
        raise Forbidden("correction_action must be remove_wrong_binding/"
                        "replace_wrong_binding")
    # CB-006（2026-10-02 审计 P1）：replace 必带 replacement、remove 禁带
    if correction_action == "remove_wrong_binding" and replacement:
        raise Forbidden("remove_wrong_binding 不接受 replacement（移除"
                        "语义；改绑请用 replace_wrong_binding）",
                        code="INVALID_ARGUMENT")
    if correction_action == "replace_wrong_binding" and not replacement:
        raise Forbidden("replace_wrong_binding 必须携带完整 replacement"
                        "（memory_id/relation_type）——缺新关系的替换"
                        "即解绑", code="INVALID_ARGUMENT")

    def _do(conn):
        row = conn.execute(
            "SELECT * FROM i_revision_memory_relations WHERE relation_id=?",
            (relation_id,)).fetchone()
        if row is None:
            raise NotFound("I relation not found", relation_id=relation_id)
        # CB-006：先删旧实例再建新实例——同端点唯一键让位；旧实例命中
        # dup 时复用再删除会把替换变成解绑，回执指向不存在的 replacement
        conn.execute(
            "DELETE FROM i_revision_memory_relations WHERE relation_id=?",
            (relation_id,))
        replacement_id = None
        if replacement:
            rels = _validate_relations(conn, [replacement])
            import uuid as _u
            new_rid = f"irr_{_u.uuid4().hex[:16]}"
            conn.execute(
                "INSERT OR IGNORE INTO i_revision_memory_relations("
                " relation_id, item_id, revision, memory_id,"
                " relation_type, created_at) VALUES(?,?,?,?,?,?)",
                (new_rid, row["item_id"], row["revision"],
                 rels[0]["memory_id"], rels[0]["relation_type"],
                 datetime.now(timezone.utc).isoformat()))
            dup = conn.execute(
                "SELECT relation_id FROM i_revision_memory_relations"
                " WHERE item_id=? AND revision=? AND memory_id=? AND"
                " relation_type=? AND relation_id<>?",
                (row["item_id"], row["revision"], rels[0]["memory_id"],
                 rels[0]["relation_type"], new_rid)).fetchone()
            if dup:
                conn.execute(
                    "DELETE FROM i_revision_memory_relations WHERE"
                    " relation_id=?", (new_rid,))
                replacement_id = dup["relation_id"]
            else:
                replacement_id = new_rid
        cid = record_correction(
            conn, domain="i_revision_relation",
            original_instance_id=relation_id,
            endpoint_a=f"{row['item_id']}@{row['revision']}",
            endpoint_b=row["memory_id"],
            original_meta={"relation_type": row["relation_type"]},
            original_created_by=None,
            original_created_at=row["created_at"],
            corrected_by=principal_id, note=note,
            replacement_instance_id=replacement_id)
        return {"correction_id": cid, "removed_relation_id": relation_id,
                "replacement_relation_id": replacement_id,
                "action": correction_action}

    if conn is not None:
        return _do(conn)
    with _db.formal() as c:
        c.execute("BEGIN IMMEDIATE")
        try:
            out = _do(c)
            c.execute("COMMIT")
            return out
        except Exception:
            c.execute("ROLLBACK")
            raise
