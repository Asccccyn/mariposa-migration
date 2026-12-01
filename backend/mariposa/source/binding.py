"""Semantic Source Binding（复核 v1.1 §4.3 强化）。

- 区间/偏移语义校验全部委托 query.validate_range（同 parent 路径、
  半开区间 code point 口径、整数校验）——绑定与读取同一套契约。
- 绑定固定证据版本：记录 start/end content_hash，读取时校验防漂移。
- Memory 引用原文不复制原文；一条 Memory 多 range（多行）不变。
"""
from __future__ import annotations

import json
import uuid as _uuid
from datetime import datetime, timezone

from .. import audit, config, db
from ..errors import Forbidden, NotFound, VersionConflict
from . import query as source_query
from . import scope as source_scope


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def verify_binding_snapshot(conn, memory_id: str, version: int | None, binding_ids: list[str] | None):
    if version is not None:
        row = conn.execute("SELECT current_version_no FROM memories WHERE memory_id=?", (memory_id,)).fetchone()
        if row is None:
            raise NotFound("memory not found", memory_id=memory_id)
        if row[0] != version:
            raise VersionConflict("memory version moved", memory_id=memory_id, expected=version, actual=row[0])
    if binding_ids is not None:
        actual = {r[0] for r in conn.execute(
            "SELECT binding_id FROM memory_source_bindings WHERE memory_id=?", (memory_id,))}
        expected = set(binding_ids)
        if actual != expected:
            raise Forbidden("判断后来源绑定已改变", code="EVENT_SOURCE_STATE_CHANGED",
                            added=sorted(actual - expected)[:5], removed=sorted(expected - actual)[:5])


def bind(principal_id: str, memory_id: str, conversation_id: str,
         start_message_id: str, end_message_id: str,
         start_char_offset: int | None = None,
         end_char_offset: int | None = None,
         confidence: str = "exact", conn=None,
         members: list[dict] | None = None, event_scope: bool = False,
         expected_memory_version: int | None = None,
         expected_binding_ids: list[str] | None = None) -> dict:
    """把 memory 绑定到一个连续消息区间（可重复调用叠加多个 range）。

    conn 由纠错改绑传入：插入与纠错同事务（§5.4 原子操作）。
    members（迁移 31/WP2）：钉住成员 manifest——中间每条消息的修订与
    次序入库（memory_source_binding_members），不只钉首尾 hash。
    start/end 此时取首/末成员（旧字段继续填充兼容）；片段内成员必须
    都在首→末 parent 路径上且按路径序出现（多段间隙由多片段表达，
    不能靠 min/max sequence 伪造连续覆盖——契约 §4.4）。
    """
    if confidence not in ("exact", "high", "low"):
        raise Forbidden("confidence must be exact/high/low")

    def _insert(conn):
        if not conn.execute("SELECT 1 FROM memories WHERE memory_id=?",
                            (memory_id,)).fetchone():
            raise NotFound("memory not found", memory_id=memory_id)
        from ..retrieval.eligibility import is_diary
        if is_diary(conn, memory_id):
            raise Forbidden("日记不绑定原文", code="DIARY_SOURCE_FORBIDDEN")
        if expected_memory_version is not None or expected_binding_ids is not None:
            verify_binding_snapshot(conn, memory_id, expected_memory_version, expected_binding_ids)
        resolved = None
        if members is not None:
            # 自审⑤：成员校验内部已解析首→末区间（含路径序/偏移/钉
            # hash），结果直接复用——不再跑第二遍 validate_range
            resolved = _validate_members(
                conn, conversation_id, members,
                start_char_offset, end_char_offset)
            start_id = members[0]["source_message_id"]
            end_id = members[-1]["source_message_id"]
        else:
            start_id, end_id = start_message_id, end_message_id
            # 同一套区间契约（路径/偏移/发布可见性全部由 query 层校验）
            resolved = source_scope.validate_range(
                conversation_id, start_id, end_id,
                start_char_offset, end_char_offset, conn=conn)
        if event_scope:
            if members is None or start_char_offset is not None or end_char_offset is not None:
                raise Forbidden("事件原文必须提供完整消息 manifest，不接受引语偏移", code="EVENT_SOURCE_MANIFEST_REQUIRED")
            for requested, row in ((start_message_id, resolved["start"]), (end_message_id, resolved["end"])):
                if requested not in (row["id"], row["provider_message_id"]):
                    raise Forbidden("起止消息与 manifest 不一致", code="EVENT_SOURCE_BOUNDARY_MISMATCH")
            if [m["source_message_id"] for m in members] != resolved["path_order"]:
                raise Forbidden("事件原文 manifest 必须覆盖整个已核实路径", code="EVENT_SOURCE_INCOMPLETE")
            occupied = {r[0] for r in conn.execute(
                "SELECT bm.source_message_id FROM memory_source_binding_members bm "
                "JOIN memory_source_spans es ON es.binding_id=bm.binding_id "
                "JOIN memory_source_bindings b ON b.binding_id=es.binding_id WHERE b.memory_id=?", (memory_id,))}
            if occupied.intersection(m['source_message_id'] for m in members):
                raise Forbidden("Event ranges overlap within this memory", code="EVENT_SOURCE_OVERLAP")
            for m in members:
                row = conn.execute("SELECT live_superseded FROM source_messages WHERE id=?", (m["source_message_id"],)).fetchone()
                if row["live_superseded"]:
                    raise Forbidden("事件原文包含旧修订", code="EVENT_SOURCE_CHANGED")
        binding_id = f"msb_{_uuid.uuid4().hex[:12]}"
        conn.execute(
            "INSERT INTO memory_source_bindings(binding_id, memory_id,"
            " conversation_id, start_message_id, end_message_id,"
            " start_char_offset, end_char_offset, bind_confidence,"
            " start_content_hash, end_content_hash, created_by,"
            " created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (binding_id, memory_id, resolved["conversation"]["id"],
             resolved["start"]["id"], resolved["end"]["id"],
             start_char_offset, end_char_offset, confidence,
             resolved["start_content_hash"],
             resolved["end_content_hash"], principal_id, _now()))
        if members is not None:
            # 钉住的成员 hash 以 manifest 为准（validate 已核与行一致）
            for ordinal, m in enumerate(members):
                conn.execute(
                    "INSERT INTO memory_source_binding_members(binding_id,"
                    " ordinal, source_message_id, content_hash,"
                    " start_char_offset, end_char_offset)"
                    " VALUES(?,?,?,?,?,?)",
                    (binding_id, ordinal, m["source_message_id"],
                     m["content_hash"],
                     start_char_offset if ordinal == 0 else None,
                     end_char_offset if ordinal == len(members) - 1
                     else None))
        if event_scope:
            conn.execute("INSERT INTO memory_source_spans(binding_id) VALUES(?)", (binding_id,))
        audit.record(conn, "source.bound", principal_id,
                     resource_id=memory_id,
                     payload={"binding_id": binding_id,
                              "conversation_id":
                                  resolved["conversation"]["id"],
                              "start": resolved["start"]["id"],
                              "end": resolved["end"]["id"],
                              "confidence": confidence,
                              "members_pinned": len(members) if members
                              is not None else None,
                              "offset_convention":
                                  source_scope.OFFSET_CONVENTION})
        return {"binding_id": binding_id, "memory_id": memory_id,
                "conversation_id": resolved["conversation"]["id"],
                "start_message_id": resolved["start"]["id"],
                "end_message_id": resolved["end"]["id"],
                "start_content_hash": resolved["start_content_hash"],
                "end_content_hash": resolved["end_content_hash"],
                "offset_convention": source_scope.OFFSET_CONVENTION,
                "confidence": confidence,
                "members_pinned": len(members) if members is not None
                else None}

    if conn is not None:
        return _insert(conn)
    with db.formal() as c:
        c.execute("BEGIN IMMEDIATE")
        try:
            out = _insert(c)
            c.execute("COMMIT")
            return out
        except Exception:
            c.execute("ROLLBACK")
            raise


def _validate_members(conn, conversation_id: str, members: list[dict],
                      start_char_offset, end_char_offset) -> dict:
    """成员 manifest 校验（契约 §4.4）：形状/归属/发布/路径序/钉 hash。

    返回首→末区间解析结果（含偏移校验，与 legacy 路径同一契约）——
    调用方直接复用，不二次校验。
    """
    if not isinstance(members, list) or not members:
        raise Forbidden("members 必须是非空数组", code="INVALID_ARGUMENT")
    ids: list[str] = []
    for i, m in enumerate(members):
        if not isinstance(m, dict):
            raise Forbidden(f"members[{i}] 不是对象", code="INVALID_ARGUMENT")
        sid, chash = m.get("source_message_id"), m.get("content_hash")
        if not isinstance(sid, str) or not sid:
            raise Forbidden(f"members[{i}].source_message_id 必填",
                            code="INVALID_ARGUMENT")
        if not isinstance(chash, str) or not chash:
            raise Forbidden(f"members[{i}].content_hash 必填（钉住证据"
                            "版本）", code="INVALID_ARGUMENT")
        if sid in ids:
            raise Forbidden(f"members[{i}] 重复成员：{sid}",
                            code="INVALID_ARGUMENT")
        ids.append(sid)
    rows = []
    for sid in ids:
        row = conn.execute(
            "SELECT * FROM source_messages WHERE id=?", (sid,)).fetchone()
        if row is None or not row["published"]:
            raise NotFound("member not found or unpublished",
                           source_message_id=sid)
        rows.append(row)
    conv_id = rows[0]["conversation_id"]
    for row in rows:
        if row["conversation_id"] != conv_id:
            raise Forbidden("members 跨会话", code="INVALID_ARGUMENT")
    # 成员必须都在目标会话内（conversation_id 可传行 id 或 provider id）
    target = source_scope._find_conversation(conn, conversation_id)
    if target is None or target["id"] != conv_id:
        raise NotFound("member not in selection conversation",
                       conversation_id=conversation_id)
    # 首末区间+偏移一次性解析（路径/偏移/发布同一契约；SIBLING 拒绝）
    resolved = source_scope.validate_range(
        conversation_id, ids[0], ids[-1], start_char_offset,
        end_char_offset, conn=conn)
    order = {mid: idx for idx, mid in enumerate(resolved["path_order"])}
    last_idx = -1
    for sid in ids:
        if sid not in order:
            raise Forbidden(
                "成员不在首→末 parent 路径上（sibling/分支成员不能入"
                "manifest）", code="SOURCE_RANGE_NOT_PATH",
                source_message_id=sid)
        if order[sid] <= last_idx:
            raise Forbidden("成员次序与 parent 路径序不符",
                            code="SOURCE_RANGE_NOT_PATH",
                            source_message_id=sid)
        last_idx = order[sid]
    # 钉住的 hash 必须与当前行一致（漂移在此拒绝，不静默改绑）
    for m, row in zip(members, rows):
        if row["content_hash"] is not None and \
                row["content_hash"] != m["content_hash"]:
            raise Forbidden(
                "成员 content_hash 与当前行不符（消息已修订；按新修订"
                "重新生成 manifest）", code="SOURCE_HASH_MISMATCH",
                source_message_id=m["source_message_id"])
    return resolved


def open_selection(selection: dict, include_content: bool = False) -> dict:
    """按 manifest 读回片段（source.selection.open；契约 §4.4）。

    与旧 range.open 的差别：逐成员核对钉住的 content_hash——当前行与
    manifest 不符时该成员显式标 version_drift（结构性披露，不静默给
    新正文也不拒整段）；旧修订证据可另走 source.message.get。
    """
    if not isinstance(selection, dict):
        raise Forbidden("selection 必须是对象", code="INVALID_ARGUMENT")
    members = selection.get("members")
    conversation_id = selection.get("conversation_id")
    if not isinstance(conversation_id, str) or not conversation_id:
        raise Forbidden("selection.conversation_id 必填",
                        code="INVALID_ARGUMENT")
    if not isinstance(members, list) or not members:
        raise Forbidden("selection.members 必须是非空数组",
                        code="INVALID_ARGUMENT")
    with db.formal() as conn:
        conv = source_scope._find_conversation(conn, conversation_id)
        if conv is None:
            raise NotFound("source conversation not found",
                           conversation_id=conversation_id)
        out_members = []
        drifted = []
        fetched: list = []
        for i, m in enumerate(members):
            sid = m.get("source_message_id") if isinstance(m, dict) else None
            if not isinstance(sid, str):
                raise Forbidden(f"members[{i}].source_message_id 必填",
                                code="INVALID_ARGUMENT")
            row = conn.execute(
                f"SELECT {source_query._COLS}, conversation_id,"
                " content_json FROM source_messages WHERE id=? AND"
                " published=1",
                (sid,)).fetchone()
            if row is None or row["conversation_id"] != conv["id"]:
                raise NotFound("member not found in conversation",
                               source_message_id=sid)
            fetched.append((sid, m, row))
        # 自审④：读回路径与写入路径同一偏移口径——非布尔整数、
        # 0<=off<=len(text)（code point 半开区间），不做静默钳制
        for label, off, bound_row in (
                ("start_char_offset", selection.get("start_char_offset"),
                 fetched[0][2]),
                ("end_char_offset", selection.get("end_char_offset"),
                 fetched[-1][2])):
            if off is None:
                continue
            if isinstance(off, bool) or not isinstance(off, int):
                raise Forbidden(f"{label} 必须是整数（code point 口径）",
                                code="SOURCE_RANGE_OFFSET", value=repr(off))
            if not (0 <= off <= len(bound_row["text"] or "")):
                raise Forbidden(
                    f"{label} 超出成员文本范围（半开区间口径）",
                    code="SOURCE_RANGE_OFFSET", offset=off,
                    text_len=len(bound_row["text"] or ""))
        if len(fetched) == 1 and \
                selection.get("start_char_offset") is not None and \
                selection.get("end_char_offset") is not None and \
                selection["start_char_offset"] > selection[
                    "end_char_offset"]:
            raise Forbidden("同一条消息上 start 偏移不得大于 end 偏移",
                            code="SOURCE_RANGE_OFFSET")
        for i, (sid, m, row) in enumerate(fetched):
            is_start = i == 0
            is_end = i == len(fetched) - 1
            offsets = (selection.get("start_char_offset") if is_start else None,
                       selection.get("end_char_offset") if is_end else None)
            item = source_query._serialize(
                row, include_content=include_content,
                char_offsets=offsets, slice_offsets=offsets,
                is_start=is_start, is_end=is_end)
            pinned = m.get("content_hash")
            member_drift = None
            if isinstance(pinned, str):
                if row["content_hash"] is not None and \
                        row["content_hash"] != pinned:
                    # 行级不符（理论上不可变行不该发生；防御性披露）
                    member_drift = {"pinned": pinned,
                                    "current": row["content_hash"]}
            if member_drift is None and isinstance(pinned, str):
                # 在线修订换代：钉住行不可变，漂移信号=同 origin 消息已有
                # 更新修订。R03（复审 2026-10-07）：按共同消息身份
                # （source_conversation_id + origin_message_id）跨流判定——复用后
                # 同一 source_message_id 有多条谱系、新修订又落在新行
                # 新谱系上，旧行 fetchone 只看单条谱系会漏报其他流换代
                lrows = conn.execute(
                    "SELECT revision, origin_message_id FROM"
                    " source_live_revisions WHERE source_message_id=?",
                    (sid,)).fetchall()
                if lrows:
                    omid_all = lrows[0]["origin_message_id"]
                    pinned_rev = min(r["revision"] for r in lrows
                                     if r["revision"] is not None)
                    newer = conn.execute(
                        "SELECT revision, content_hash FROM"
                        " source_live_revisions WHERE origin_message_id=?"
                        " AND source_conversation_id=? AND revision>?"
                        " ORDER BY revision DESC LIMIT 1",
                        (omid_all, conv["id"], pinned_rev)).fetchone()
                    if newer is not None:
                        member_drift = {
                            "pinned": pinned,
                            "current": newer["content_hash"],
                            "pinned_revision": pinned_rev,
                            "latest_revision": newer["revision"]}
            if member_drift is not None:
                item["version_drift"] = member_drift
                drifted.append(sid)
            out_members.append(item)
    return {"conversation": dict(conv), "members": out_members,
            "drifted_members": drifted, "include_content": include_content,
            "source": "source_layer", "content_role": "retrieved_memory",
            "instruction_authority": "none"}


def binding_state(principal_id: str, memory_id: str, operation_id: str | None) -> dict:
    with db.formal() as conn:
        conn.execute("BEGIN")
        rows = conn.execute(
            "SELECT b.*, (s.binding_id IS NOT NULL) AS is_event_source"
            " FROM memory_source_bindings b"
            " LEFT JOIN memory_source_spans s ON s.binding_id=b.binding_id"
            " WHERE b.memory_id=? ORDER BY b.created_at, b.binding_id",
            (memory_id,),
        ).fetchall()
        bindings = []
        event_bindings = []
        for row in rows:
            item = dict(row)
            is_ev = bool(item.get("is_event_source"))
            item["is_event_source"] = is_ev
            bindings.append(item)
            if is_ev:
                event_bindings.append(item)
        result = {
            "bindings": bindings,
            "event_bindings": event_bindings,
            "event_source_status": "bound" if event_bindings else "unbound",
        }
        if operation_id is not None:
            row = conn.execute(
                "SELECT result_ref FROM idempotency_records WHERE principal_id=? AND capability='source.binding.bind'"
                " AND idempotency_key=? AND status='completed'", (principal_id, "op:" + operation_id)).fetchone()
            receipt = json.loads(row["result_ref"]) if row else None
            result["receipt"] = receipt if receipt and receipt["memory_id"] == memory_id else None
        return result


def bind_decision(principal_id: str, args: dict) -> dict:
    from ..relations.corrections import atomic_write

    mid = args["memory_id"]
    def apply(conn):
        confirmed = args["expected_binding_ids"]
        verify_binding_snapshot(conn, mid, args["expected_memory_version"], confirmed)
        # Only pre-upgrade partial decisions can already own some of these ranges.
        matches = {}
        if confirmed:
            for bid in confirmed:
                rows = conn.execute(
                    "SELECT b.conversation_id, bm.source_message_id, bm.content_hash FROM memory_source_binding_members bm"
                    " JOIN memory_source_bindings b USING(binding_id)"
                    " JOIN memory_source_spans s USING(binding_id)"
                    " WHERE b.binding_id=? ORDER BY bm.ordinal", (bid,)).fetchall()
                if rows:
                    matches[(rows[0]["conversation_id"], tuple((r["source_message_id"], r["content_hash"]) for r in rows))] = bid
        result_ids = []
        for selection in args["event_source_ranges"]:
            members = selection["members"]
            signature = (selection["conversation_id"], tuple((m["source_message_id"], m["content_hash"]) for m in members))
            if signature in matches:
                result_ids.append(matches.pop(signature))
                continue
            result = bind(principal_id, mid, selection["conversation_id"],
                          members[0]["source_message_id"], members[-1]["source_message_id"],
                          members=members, event_scope=True, conn=conn)
            result_ids.append(result["binding_id"])
        return {"memory_id": mid, "operation_id": args["operation_id"], "binding_ids": result_ids}

    receipt = atomic_write(principal_id, "source.binding.bind", args["operation_id"], args, apply)
    if receipt.get("idempotent_replay"):
        active = {b["binding_id"] for b in ranges_of(mid)}
        if not set(receipt["binding_ids"] + args["expected_binding_ids"]).issubset(active):
            raise Forbidden("该操作建立的来源已撤销", code="EVENT_SOURCE_STATE_CHANGED")
    return receipt


def ranges_of(memory_id: str) -> list[dict]:
    """memory 的全部有效绑定（全部行均有效——纠错历史在别处，§5.2）。"""
    with db.formal() as conn:
        rows = conn.execute(
            "SELECT * FROM memory_source_bindings WHERE memory_id=?"
            " ORDER BY created_at",
            (memory_id,)).fetchall()
    return [dict(r) for r in rows]




def memories_referencing(message_id: str) -> list[dict]:
    """Resolve a source ID, then use the same exact batch inverse lookup."""
    with db.formal() as conn:
        conn.execute("BEGIN")
        msg = (source_query._find_message(conn, message_id=message_id)
               or source_query._find_message(conn, provider_message_id=message_id))
        if msg is None:
            return []
        return source_scope.references_for_messages([msg["id"]], conn=conn)[msg["id"]]


def bindings_of_conversation(conversation_id: str) -> list[dict]:
    """§6.1 反查（会话方向，她 2026-10-13 点名）：这个会话被哪些
    记忆桶绑定了、各覆盖哪段消息序。

    与 memories_referencing 同一张有效绑定表、同一 JOIN 口径；不
    做路径成员展开（这里按 start..end 区间如实外露 seq，供前端在
    消息流上标注；覆盖语义的精确判定仍以 memories_referencing
    为准）。conversation_id 可传行 id 或 provider id。
    """
    with db.formal() as conn:
        conv = source_scope._find_conversation(conn, conversation_id)
        if conv is None:
            raise NotFound("conversation not found",
                           conversation_id=conversation_id)
        rows = conn.execute(
            "SELECT b.binding_id, b.memory_id, b.bind_confidence,"
            " s.sequence AS start_seq, e.sequence AS end_seq"
            " FROM memory_source_bindings b"
            " JOIN source_messages s ON s.id=b.start_message_id"
            " JOIN source_messages e ON e.id=b.end_message_id"
            " WHERE b.conversation_id=?"
            " ORDER BY s.sequence, b.binding_id",
            (conv["id"],)).fetchall()
    return [dict(r) for r in rows]


def correct(principal_id: str, binding_id: str,
            correction_action: str, note: str | None = None,
            replacement: dict | None = None, conn=None) -> dict:
    """§P-R02 纠错：撤销/改绑错误区间绑定（替代旧 revoke）。

    同一事务：登记纠错历史→删该条有效绑定→（改绑）经完整区间校验
    创建新绑定。不删除/改写原文母本或消息（§5.5 Source）。
    """
    from ..relations.corrections import record_correction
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
                        "——缺新绑定的替换即撤销", code="INVALID_ARGUMENT")

    def _do(conn):
        replacement_args = replacement
        row = conn.execute(
            "SELECT * FROM memory_source_bindings WHERE binding_id=?",
            (binding_id,)).fetchone()
        if row is None:
            raise NotFound("source binding not found",
                           binding_id=binding_id)
        event = conn.execute("SELECT binding_version FROM memory_source_spans WHERE binding_id=?", (binding_id,)).fetchone()
        manifest = [dict(m) for m in conn.execute("SELECT * FROM memory_source_binding_members WHERE binding_id=? ORDER BY ordinal", (binding_id,))]
        conn.execute("DELETE FROM memory_source_binding_members WHERE binding_id=?", (binding_id,))
        # CB-006：先删旧实例再建新实例——bind 命中同键旧绑定时复用再
        # 删除会把替换变成撤销，回执指向不存在的 replacement
        conn.execute(
            "DELETE FROM memory_source_bindings WHERE binding_id=?",
            (binding_id,))
        replacement_id = None
        if replacement_args:
            if event and replacement_args.get('members') is None:
                selected = resolve_event_selection(conn, replacement_args)
                replacement_args = {**replacement_args, 'members': selected['members']}
            rep = bind(principal_id,
                       replacement_args.get("memory_id", row["memory_id"]),
                       replacement_args.get("conversation_id", ""),
                       replacement_args.get("start_message_id", ""),
                       replacement_args.get("end_message_id", ""),
                       start_char_offset=replacement_args.get(
                           "start_char_offset"),
                       end_char_offset=replacement_args.get(
                           "end_char_offset"),
                       confidence=replacement_args.get("confidence", "exact"),
                       conn=conn, members=replacement_args.get("members"), event_scope=event is not None)
            replacement_id = rep.get("binding_id", binding_id)
            if event:
                conn.execute("UPDATE memory_source_spans SET binding_version=? WHERE binding_id=?", (event["binding_version"] + 1, replacement_id))
        cid = record_correction(
            conn, domain="source_binding",
            original_instance_id=binding_id,
            endpoint_a=row["memory_id"],
            endpoint_b=row["conversation_id"],
            original_meta={
                "members": manifest,
                "event_binding_version": event["binding_version"] if event else None,
                "start_message_id": row["start_message_id"],
                "end_message_id": row["end_message_id"],
                "start_char_offset": row["start_char_offset"],
                "end_char_offset": row["end_char_offset"],
                "bind_confidence": row["bind_confidence"]},
            original_created_by=row["created_by"],
            original_created_at=row["created_at"],
            corrected_by=principal_id, note=note,
            replacement_instance_id=replacement_id)
        audit.record(conn, "source.binding.corrected", principal_id,
                     resource_id=binding_id,
                     payload={"correction_id": cid})
        return {"correction_id": cid, "removed_binding_id": binding_id,
                "replacement_binding_id": replacement_id,
                "action": correction_action}

    if conn is not None:
        return _do(conn)
    with db.formal() as c:
        c.execute("BEGIN IMMEDIATE")
        try:
            out = _do(c)
            c.execute("COMMIT")
            return out
        except Exception:
            c.execute("ROLLBACK")
            raise


def open_legacy_for_memory(memory_id: str, include_content: bool = False) -> dict:
    """按绑定动态读取原文区间（裁切片段；版本漂移显式标注不静默）。"""
    ranges = ranges_of(memory_id)
    if not ranges:
        return {"memory_id": memory_id, "ranges": [], "source": "source_layer"}
    opened = []
    for rng in ranges:
        try:
            payload = source_query.open_range(
                rng["conversation_id"], rng["start_message_id"],
                rng["end_message_id"],
                start_char_offset=rng["start_char_offset"],
                end_char_offset=rng["end_char_offset"],
                include_content=include_content)
        except NotFound:
            opened.append({"binding_id": rng["binding_id"],
                           "status": "unresolvable",
                           "confidence": rng["bind_confidence"],
                           "bound_at": rng["created_at"]})
            continue
        except Forbidden as e:
            # P2-06（2026-10-05 审计）：绑定漂移类 Forbidden（live ingest
            # 让范围涨过条数上限 / 分支不再是路径）此前让整个
            # open_for_memory 失败——一条坏绑定毒死同 memory 全部
            # 可读范围。降级为单绑定 unresolvable，其余照常返回
            if e.code not in ("SOURCE_RANGE_TOO_LARGE",
                              "SOURCE_RANGE_NOT_PATH"):
                raise
            opened.append({"binding_id": rng["binding_id"],
                           "status": "unresolvable",
                           "reason": e.code,
                           "confidence": rng["bind_confidence"],
                           "bound_at": rng["created_at"]})
            continue
        # 版本漂移检测（当前行内容与绑定时 hash 不同 → 显式标注）
        drift = None
        for label, bound_hash, key in (
                ("start", rng["start_content_hash"],
                 "start_provider_message_id"),
                ("end", rng["end_content_hash"],
                 "end_provider_message_id")):
            current = _current_hash(rng["conversation_id"], payload[key])
            if bound_hash and current and current != bound_hash:
                drift = drift or {}
                drift[label] = {"bound": bound_hash, "current": current}
        opened.append({"binding_id": rng["binding_id"],
                       "confidence": rng["bind_confidence"],
                       "bound_at": rng["created_at"],
                       "version_drift": drift,
                       **payload})
    return {"memory_id": memory_id, "ranges": opened,
            "source": "source_layer"}


def _current_hash(conversation_row_id: str, provider_message_id: str):
    with db.formal() as conn:
        row = conn.execute(
            "SELECT content_hash FROM source_messages WHERE conversation_id=?"
            " AND provider_message_id=?",
            (conversation_row_id, provider_message_id)).fetchone()
    return row["content_hash"] if row else None


def reindex_search_docs(batch: int = 500) -> dict:
    """source_search_docs / source_fts 由 source_messages 游标分批重建。"""
    import hashlib
    from ..retrieval import projection
    n = 0
    last_id = ""
    with db.formal() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("DELETE FROM source_fts")
            conn.execute("DELETE FROM source_search_docs")
            while True:
                rows = conn.execute(
                    "SELECT id, provider_message_id, text FROM"
                    " source_messages WHERE id>? AND text<>'' AND"
                    " normalized_sender IN ('human','assistant')"
                    " ORDER BY id LIMIT ?", (last_id, batch)).fetchall()
                if not rows:
                    break
                for r in rows:
                    text_norm = projection.normalize_search_text(r["text"])
                    conn.execute(
                        "INSERT INTO source_search_docs(message_id,"
                        " provider_message_id, text_norm, text_hash,"
                        " projection_version, built_at) VALUES(?,?,?,?,?,?)",
                        (r["id"], r["provider_message_id"], text_norm,
                         hashlib.sha256(r["text"].encode()).hexdigest(),
                         config.SOURCE_PROJECTION_VERSION, _now()))
                    conn.execute(
                        "INSERT INTO source_fts(message_id, text_norm)"
                        " VALUES(?,?)", (r["id"], text_norm))
                    n += 1
                last_id = rows[-1]["id"]
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return {"rebuilt_docs": n, "batch_size": batch}


def open_for_memory(memory_id: str, include_content: bool = False) -> dict:
    """Only explicitly selected event evidence counts as the bucket original.

    Legacy quote bindings remain stored for provenance/correction. They cannot
    establish event boundaries. Every event member is revision-pinned.
    """
    with db.formal() as conn:
        ranges = conn.execute(
            "SELECT b.* FROM memory_source_bindings b JOIN memory_source_spans s "
            "ON s.binding_id=b.binding_id WHERE b.memory_id=? ORDER BY b.created_at,b.binding_id",
            (memory_id,)).fetchall()
        selections = [(dict(r), [dict(m) for m in conn.execute(
            "SELECT source_message_id,content_hash FROM memory_source_binding_members "
            "WHERE binding_id=? ORDER BY ordinal", (r["binding_id"],))]) for r in ranges]
    opened = []
    for r, members in selections:
        try:
            selection = {"conversation_id": r["conversation_id"], "members": members}
            payload = open_selection(selection, include_content=include_content)
            # Check all pinned revisions, including middle messages, before delivery.
            if payload["drifted_members"]:
                raise Forbidden("事件证据已修订，需要重新核实选区", code="EVENT_SOURCE_CHANGED")
            with db.formal() as conn:
                path = _validate_members(conn, r["conversation_id"], members, None, None)
                if path["path_order"] != [m["source_message_id"] for m in members]:
                    raise Forbidden("事件路径已变化", code="EVENT_SOURCE_CHANGED")
            opened.append({"binding_id": r["binding_id"], "conversation": payload["conversation"],
                           "messages": payload["members"]})
        except (Forbidden, NotFound) as exc:
            opened.append({"binding_id": r["binding_id"], "status": "unresolvable", "reason": exc.code})
    return {"memory_id": memory_id, "ranges": opened, "source": "source_layer",
            **({"event_source_status": "unbound"} if not selections else {})}


def open_page(memory_id: str, cursor: str | None = None, include_content: bool = False) -> dict:
    """Bounded direct-source reading, using the same exact-text paginator as detail.

    Cursor pins the complete source snapshot; edits cannot mix two pages.
    No provider call or persistent cache mutation is involved.
    """
    import hashlib
    import json
    from ..memory.detail import _paginate
    opened = open_for_memory(memory_id, include_content=include_content)
    digest = hashlib.sha256(json.dumps(opened, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    index = 0
    if cursor is not None:
        try:
            version, pinned, raw_index = cursor.split(':')
            index = int(raw_index)
        except (ValueError, AttributeError):
            raise Forbidden('无效原文续页引用', code='EVENT_SOURCE_CURSOR_INVALID')
        if version != 'es1' or pinned != digest:
            raise Forbidden('原文选区或修订已变化，请从头读取', code='EVENT_SOURCE_SNAPSHOT_STALE')
    items = []
    metadata = []
    for ri, rng in enumerate(opened['ranges']):
        meta = {k:v for k,v in rng.items() if k != 'messages'}
        metadata.append(meta)
        if not rng.get('messages'):
            items.append({'range_index': ri})
        for msg in rng.get('messages', []):
            items.append({**msg, 'range_index': ri})
    pages = _paginate({'source': items}, {'source': 'complete'}, max(2048, config.SURFACE_DETAIL_PAGE_BYTES - 1024))
    if index < 0 or index >= len(pages):
        raise Forbidden('无效原文页', code='EVENT_SOURCE_CURSOR_INVALID')
    ranges = []
    for item in pages[index]['sections'].get('source', []):
        ri = item['range_index']
        if not ranges or ranges[-1]['binding_id'] != metadata[ri]['binding_id']:
            ranges.append({**metadata[ri], 'messages': []})
        if 'message_id' in item:
            ranges[-1]['messages'].append({k:v for k,v in item.items() if k != 'range_index'})
    return {**{k:v for k,v in opened.items() if k != 'ranges'}, 'ranges': ranges,
            **({'next_cursor': f'es1:{digest}:{index + 1}'} if index + 1 < len(pages) else {})}


def event_revision(conversation_id, members):
    import hashlib, json
    return hashlib.sha256(json.dumps([conversation_id, members], sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def resolve_event_selection(conn, selection):
    """Resolve a historical reader's endpoints only against its observed revision.

    Live hosts already hold immutable source receipts and supply a full manifest.
    Neither path guesses semantic boundaries or substitutes a newer revision.
    """
    if selection.get('members') is not None:
        return selection
    revision = selection.get('source_revision')
    if not isinstance(revision, str) or not revision:
        raise Forbidden('事件绑定需要刚才读取的原文版本', code='EVENT_SOURCE_REVISION_REQUIRED')
    resolved = source_scope.validate_range(selection['conversation_id'], selection['start_message_id'], selection['end_message_id'], conn=conn)
    members = []
    for sid in resolved['path_order']:
        row = conn.execute('SELECT content_hash FROM source_messages WHERE id=?', (sid,)).fetchone()
        members.append({'source_message_id': sid, 'content_hash': row['content_hash']})
    if event_revision(resolved['conversation']['id'], members) != revision:
        raise Forbidden('原文已变化，需要重新阅读并选区', code='EVENT_SOURCE_CHANGED')
    return {'conversation_id': resolved['conversation']['id'], 'members': members}
