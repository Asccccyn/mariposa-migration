"""召回候选的冻结结果集分页（MANUAL_HANDOFF_JUDGE_SWITCH_V1 §4）。

关闭模式 ≠ 把旧 0-3 卡放宽成一批：候选全集在首页前冻结为获授权出站
投影快照（recall_page_sets，运行库迁移 14），之后 memory.recall.page
只读取该集合——不重新检索、不重新判断、不加 COUNT 轮、不重发副作用；
重复同游标在版本/权限/政策未变时结果稳定。

页合同：每页 ≤10 条目、完整响应（含 {"ok":true,"data":…} 信封）
以 24576 UTF-8 字节为分页上限；放不下的候选顺延下页，不得从
全集 pop；单条超长仍整卡交付，绝不按正文拆卡。

游标 = 服务端签发的非透明随机令牌（recall_page_cursors），不接受任意
offset；同位置复用同一令牌（重复读页不膨胀游标表）。
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone

from .. import config, db
from ..errors import Forbidden, NotFound, StaleOperation
from . import budget as budget_mod
from . import store
from ..retrieval.coverage import shorten_page, source_span

#: 工程初值（§4.3）：单页条目数与完整响应字节预算（含元数据与信封）
PAGE_MAX_ENTRIES = 10
PAGE_ENVELOPE_MAX_BYTES = 24576

#: 冻结投影白名单（shared._finalize_cards 同源 + 关闭模式正文载体）：
#: 不含 _row/judge 分值（关闭模式不伪造判分）等内部字段。
#: 2026-10-19 她裁定（JSON 瘦身）：与 _finalize_cards 同步收窄——
#: 单 ref、单版本字段、无 rrf_score/_matched。
_CARD_FIELDS = ("resource_ref", "memory_ref", "channel",
                "content_version",
                "memory_id", "word_id", "ordinal",
                "speaker", "source_ref", "source_binding_version",
                "memory_date", "matched_by",
                "matched_fields", "excerpt", "truncated", "evidence",
                "version_receipt", "coverage_ranges", "coverage_text_offset",
                "evidence_requirement_met")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def project_card(card: dict) -> dict:
    """冻结用出站投影：白名单字段；正文载体保持完整（不 600/4000 截断）。"""
    out = {k: card[k] for k in _CARD_FIELDS if k in card}
    return out


def _new_set_id() -> str:
    return f"rps_{uuid.uuid4().hex[:12]}"


def _new_cursor_token() -> str:
    return f"pgc_{uuid.uuid4().hex[:16]}"


def freeze_set(conn, *, session: dict, plan: dict, policy: dict,
               cards: list[dict], coverage: dict) -> str:
    """off 模式最终事务内写入冻结结果集（调用方事务内执行）。

    cards 必须是已选全集的出站投影（project_card 后）。返回 result_set_id。
    """
    rsid = _new_set_id()
    from ..memory.service import canonical_hash
    conn.execute(
        "INSERT INTO recall_page_sets(result_set_id, session_id, revision,"
        " principal_id, conversation_scope, query_fingerprint,"
        " policy_revision, judge_mode, candidate_total, candidates_json,"
        " coverage_json, created_at, expires_at)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (rsid, session["session_id"], int(session["current_revision"]),
         session["principal_id"], session.get("conversation_scope") or "",
         canonical_hash(plan or {}), int(policy.get("revision") or 0),
         policy.get("mode", "off"), len(cards),
         json.dumps(cards, ensure_ascii=False),
         json.dumps(coverage, ensure_ascii=False), _now(),
         session.get("expires_at") or _now()))
    return rsid


def load_set(result_set_id: str) -> dict | None:
    with db.recall_runtime() as conn:
        row = conn.execute(
            "SELECT * FROM recall_page_sets WHERE result_set_id=?",
            (result_set_id,)).fetchone()
    if row is None:
        return None
    out = dict(row)
    out["candidates"] = json.loads(out.pop("candidates_json") or "[]")
    out["coverage"] = json.loads(out.pop("coverage_json") or "{}")
    return out


def get_or_issue_cursor(conn, result_set_id: str, position: int) -> str:
    """同位置复用既有游标（重复读页零膨胀）；无则签发新随机令牌。

    在调用方事务/小事务内执行：position = (candidate_index,
    carrier_index, fragment_index) 打包为整数
    position = candidate_index*100_000_000 + carrier_index*10_000
    + fragment_index（各维天然远小于上限；服务端解码，不接受任意
    offset）。三元组自 CX-01（多载体逐载体续取）起启用。
    """
    # RRA-004：新三元编码加 2^40 偏移——与旧二元编码
    #（idx*10_000+frag，值域 <2^40 当 idx<10^9）无重叠，旧持久令牌
    # 升级后按旧编码正确解码（不静默重发首页）
    packed = ((1 << 40) + int(position[0]) * 100_000_000
              + int(position[1]) * 10_000 + int(position[2]))
    row = conn.execute(
        "SELECT token FROM recall_page_cursors WHERE result_set_id=?"
        " AND position=?", (result_set_id, packed)).fetchone()
    if row is not None:
        return row["token"]
    token = _new_cursor_token()
    conn.execute(
        "INSERT INTO recall_page_cursors(token, result_set_id, position,"
        " created_at) VALUES(?,?,?,?)",
        (token, result_set_id, packed, _now()))
    return token


#: RRA-004（2026-10-09 回访）：无 tag 编码的双纪元分界。f313618（提交
#: 于 2026-10-09T05:51:31Z）到 2^40 tag 版之间签发的持久游标是**无 tag
#: 三元**（idx*100_000_000+car*10_000+frag，与 8515474 二元
#: idx*10_000+frag 值域重叠、无法按值判别）——按游标行 created_at 分界：
#: 不早于 f313618 提交时刻 → 三元；更早 → 二元。缺/坏时间=无法判读
#: 纪元，明确拒绝（不猜编码）。
_UNTAGGED_TRIPLE_SINCE = "2026-10-09T05:51:31+00:00"


def _era_at_or_after(created_at, since_iso: str) -> bool:
    try:
        t = datetime.fromisoformat(
            str(created_at).strip().replace(" ", "T", 1))
    except (TypeError, ValueError):
        raise Forbidden(
            "旧游标缺少可判读的签发时间，无法判别编码纪元——明确拒绝",
            code="PAGINATION_CURSOR_INVALID")
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t >= datetime.fromisoformat(since_iso)


def _resolve_cursor(result_set_id: str,
                    token: str) -> tuple[int, int, int]:
    """游标 → (candidate_index, carrier_index, fragment_index)；
    陌生/跨集游标拒绝。"""
    with db.recall_runtime() as conn:
        row = conn.execute(
            "SELECT result_set_id, position, created_at FROM"
            " recall_page_cursors WHERE token=?", (token,)).fetchone()
    if row is None or row["result_set_id"] != result_set_id:
        raise Forbidden(
            "游标无效或不属于该结果集；游标由服务端随页签发，不接受"
            "任意 offset", code="PAGINATION_CURSOR_INVALID",
            result_set_id=result_set_id)
    packed = int(row["position"])
    # RRA-004（二次回访）：负持久 position（DB 无 CHECK）明确拒绝——
    # 负数经整除/取模会解出 (负 idx, 9999, 9999) 类倒序坐标
    if packed < 0:
        raise Forbidden(
            "游标 position 为负（损坏/不兼容的持久游标）——明确拒绝",
            code="PAGINATION_CURSOR_INVALID",
            result_set_id=result_set_id)
    if packed >= (1 << 40):
        # 新三元（candidate, carrier, fragment）
        v = packed - (1 << 40)
        return (v // 100_000_000, (v // 10_000) % 10_000, v % 10_000)
    # RRA-004（2026-10-09 回访）：无 tag 双纪元按 created_at 判别——
    # 立即前版 f313618 的无 tag 三元此前被当二元解码（1e9 → index
    # 100000），越界空页 + 同游标 has_more=true 死循环
    if _era_at_or_after(row["created_at"], _UNTAGGED_TRIPLE_SINCE):
        return (packed // 100_000_000, (packed // 10_000) % 10_000,
                packed % 10_000)
    # 旧二元（candidate, fragment）——8515474 纪元持久令牌，carrier 维
    # 按 0（最长载体起点）解析，语义=从该卡首个载体继续
    return (packed // 10_000, 0, packed % 10_000)




def _envelope_bytes(page: dict) -> int:
    return len(json.dumps({"ok": True, "data": page},
                          ensure_ascii=False).encode("utf-8"))


def _page_skeleton(extra_page_fields: dict, candidate_total: int) -> dict:
    """装配/校验共用的页骨架（CX-06：出口最终键的等长占位——估算用；
    最终 pagination 重建时占位被真值替换，真值恒 ≤ 占位字节）。"""
    page = dict(extra_page_fields)
    page["candidates"] = []
    page["pagination"] = {
        "returned_count": PAGE_MAX_ENTRIES,
        "candidate_total": candidate_total,
        "has_more": True,
        "next_cursor": _new_cursor_token(),
        "result_set_id": str(extra_page_fields.get("result_set_id")
                             or _new_set_id()),
    }
    return page


def assemble_page(cards: list[dict], start_pos: tuple[int, int, int],
                  extra_page_fields: dict,
                  skip_flags: list[str | None] | None = None) -> dict:
    """Keep whole entries in frozen order; only the next entry is deferred."""
    page = _page_skeleton(extra_page_fields, len(cards))
    entries: list[dict] = page["candidates"]
    idx = start_pos[0]
    n = len(cards)
    while idx < n and len(entries) < PAGE_MAX_ENTRIES:
        if skip_flags is not None and idx < len(skip_flags) and skip_flags[idx]:
            idx += 1
            continue
        card = dict(cards[idx])
        if entries and _envelope_bytes({**page, "candidates": entries + [card]}) > PAGE_ENVELOPE_MAX_BYTES:
            break
        entries.append(card)
        idx += 1
    # Skip invalidated tail candidates before deciding whether a page remains.
    while idx < n and skip_flags is not None and idx < len(skip_flags) and skip_flags[idx]:
        idx += 1
    page["pagination"] = {
        "returned_count": len(entries),
        "candidate_total": n,
        "has_more": idx < n,
        "next_position": [idx, 0, 0] if idx < n else None,
    }
    return page


def page_judged_result(packet: dict, covered_ranges: list) -> tuple[dict, list[dict] | None]:
    """Judge-selected summaries retain their business selection and content.

    Only when their combined page is too large does the existing frozen
    result mechanism issue a continuation, with no additional judge call.
    """
    cards = packet.get("candidates") or []
    frozen = None
    if len(cards) > 1 and _envelope_bytes(packet) > PAGE_ENVELOPE_MAX_BYTES:
        frozen = cards
        extra = {k: v for k, v in packet.items() if k not in ("candidates", "pagination")}
        packet = assemble_page(cards, (0, 0, 0), extra)
    packet["candidates"] = shorten_page(packet.get("candidates") or [], covered_ranges)
    return packet, frozen


def revalidate_page_cards(cards: list[dict], *, session_id: str | None = None,
                          intent: str | None = None) -> tuple[list[str | None], list[dict]]:
    """Check current facts without changing the frozen cursor coordinate space."""
    from .revalidation import revalidate_card
    rejected = store.rejected_resource_refs(session_id) if session_id else set()
    flags, invalidated = [], []
    with db.formal() as conn:
        conn.execute("BEGIN")
        for card in cards:
            _, reason = revalidate_card(conn, card, rejected=rejected,
                                              intent=intent)
            flags.append(reason)
            if reason:
                invalidated.append({"resource_ref": card.get("resource_ref") or "",
                                    "reason": reason})
    return flags, invalidated


def serve_page(principal, a: dict) -> dict:
    """memory.recall.page：只读冻结结果集（零检索/零判断/零 COUNT）。"""
    from .shared import _require_enabled, require_owned_session
    _require_enabled()
    from . import judge_policy
    rsid = str(a.get("result_set_id") or "")
    if not rsid:
        raise Forbidden("result_set_id 必填", code="INVALID_ARGUMENT")
    pset = load_set(rsid)
    if pset is None:
        raise NotFound("结果集不存在或已随 session 清理",
                       result_set_id=rsid)
    session = store.require_session(pset["session_id"])
    session = store.expire_if_due(session)
    from .models import ACTIVE_STATUSES
    if session["status"] not in ACTIVE_STATUSES:
        raise Forbidden(
            f"session 状态 {session['status']} 不可续页",
            code="INVALID_STATE", session_id=session["session_id"])
    require_owned_session(principal, session, a)
    if pset["principal_id"] != principal.principal_id:
        raise Forbidden("结果集归属另一主体",
                        code="SESSION_OWNER_MISMATCH",
                        result_set_id=rsid)
    if a.get("session_id") and a["session_id"] != pset["session_id"]:
        raise Forbidden("session_id 与结果集绑定不一致",
                        code="INVALID_ARGUMENT", result_set_id=rsid)
    from .shared import _query_fp
    current_plan = store.get_plan(pset["session_id"])
    if not current_plan or pset["query_fingerprint"] != _query_fp(current_plan):
        raise StaleOperation("查询计划已修订，旧结果集不可续页",
                             session_id=pset["session_id"], result_set_id=rsid)
    # 政策纪元：模式混用或 revision 前进（同 mode 下 provider/
    # allowed_data 变更）都拒绝（J08+A03——不混纪元、不自动另起查询）
    policy = judge_policy.effective()
    if policy.get("mode") != pset["judge_mode"] or \
            int(policy.get("revision") or 0) != \
            int(pset["policy_revision"]):
        raise Forbidden(
            "召回判断政策已切换：旧结果集的续页拒绝（RECALL_POLICY_"
            "CHANGED）；请基于新政策重新发起查询",
            code="RECALL_POLICY_CHANGED",
            set_policy_revision=int(pset["policy_revision"]),
            current_policy_revision=int(policy.get("revision") or 0),
            set_mode=pset["judge_mode"], current_mode=policy.get("mode"),
            current_provider=policy.get("provider"))
    cursor = a.get("cursor")
    start_pos = ((0, 0, 0) if not cursor
                 else _resolve_cursor(rsid, str(cursor)))
    # RRA-004（2026-10-09 回访）：越界位置明确拒绝——合法签发的游标恒有
    # idx < 候选数（终态 (n,0,0) 不签游标）；越界位置照常装配会产出
    # 0 条目 + has_more=true + 同位置同令牌的空页死循环
    _n_total = len(pset["candidates"])
    if start_pos[0] < 0 or start_pos[0] > _n_total \
            or (start_pos[0] == _n_total
                and (start_pos[1] or start_pos[2])):
        raise Forbidden(
            "游标位置超出冻结全集（不兼容旧游标或损坏位置）——明确拒绝，"
            "不产出空页循环", code="PAGINATION_CURSOR_INVALID",
            result_set_id=rsid)
    # JFA-007：重校验返回原序失效标记（不收缩）——装配吃冻结全集，
    # 坐标与游标同一坐标系，任何页间失效不得静默丢失未交付候选
    flags, invalidated = revalidate_page_cards(
        pset["candidates"], session_id=pset["session_id"],
        intent=current_plan.get("intent"))
    if policy["mode"] != "off":
        from .replay import current_judge_delivery_grants
        from ..retrieval.judges.base import required_excerpt_roles
        down, grants, reason = current_judge_delivery_grants(policy)
        for index, card in enumerate(pset["candidates"]):
            if flags[index] or required_excerpt_roles(card) <= grants:
                continue
            flags[index] = reason if down else "evidence_role_withdrawn"
            invalidated.append({"resource_ref": card.get("resource_ref") or "",
                                "reason": flags[index]})
    raw_continuation = pset["coverage"].pop("_raw_continuation", None)
    judged = pset["coverage"].pop("_page_judgement", {})
    extra = {
        **({"continuation": raw_continuation} if raw_continuation else {}),
        "recall_session_id": pset["session_id"],
        "revision": int(pset["revision"]),
        "result_set_id": rsid,
        "judge_mode": pset["judge_mode"],
        "judge_policy_revision": int(pset["policy_revision"]),
        "judgement_status": judged.get("judgement_status", "bypassed_by_user"),
        "judged_count": judged.get("judged_count", 0),
        "delivery_action": judged.get("delivery_action", "needs_validation"),
        "instruction_authority": "none",
        "content_role": "retrieved_memory",
        "invalidated": invalidated,
        "token_count": config.RECALL_TOKENIZER,
    }
    # JSON 瘦身专项（2026-10-10 她）：查询级元数据只在**首页**发——
    # retrieval_coverage（~270B）与 budget 快照（~110B）此前每页重复
    # （续页 15% 纯重复）；E 消费面为条件透传（缺省容忍），invalidated
    # 是页间失效披露仍逐页携带（空表省略）
    if not cursor:
        extra["retrieval_coverage"] = pset["coverage"]
        extra["budget"] = budget_mod.snapshot(session)
    if not invalidated:
        extra.pop("invalidated")
    # Legacy mid-item fragments cannot continue under the whole-entry contract.
    if start_pos[1:] != (0, 0):
        raise Forbidden(
            "旧游标位于单条正文内部，请重新打开列表",
            code="PAGINATION_CURSOR_INVALID",
            result_set_id=rsid, position=list(start_pos))
    page = assemble_page(pset["candidates"], start_pos, extra,
                         skip_flags=flags)
    # 游标（同位置复用；新位置签发）——小事务，不计轮次、无副作用
    pagination = page["pagination"]
    if pagination["has_more"]:
        with db.recall_runtime() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                pagination["next_cursor"] = get_or_issue_cursor(
                    conn, rsid, tuple(pagination.pop("next_position")))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
    else:
        pagination.pop("next_position", None)
    # 本页真实出站的候选记交付回执（幂等 upsert；拒绝语义需要"在哪一轮
    # 真实出站"的证据，翻页交付同样是出站）
    delivered_refs = store.prepare_delivery_receipts(page["candidates"], attach_refs=False)
    if delivered_refs:
        with db.recall_runtime() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                store.add_receipts(conn, pset["session_id"],
                                   delivered_refs,
                                   revision=int(pset["revision"]))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
    page["pagination"]["result_set_id"] = rsid
    page["candidates"] = shorten_page(page["candidates"], a.get("covered_ranges") or [])
    return page


# ---------- R09 拆环：共享载体/结果集持久化正本（service↔round2 单向） ----------

def _expand_raw_full_text(card: dict) -> None:
    """off 模式 raw 卡全文化（RRA-010，D-2"按原本格式"落实）。

    excerpt 命中窗口与 raw_verbatim 证据换获授权 Source 修订全文
    （_row.text，随检索命中携带；_finalize_cards/project_card 出站前
    剥离 _row）；分页装配器保持完整卡面，超长单卡也不分片。
    """
    if card.get("channel") != "raw":
        return
    full = (card.get("_row") or {}).get("text")
    if not full:
        return
    card["excerpt"] = full
    metadata = source_span(card["resource_ref"], full, 0, len(full))
    card.pop("coverage_text_offset", None)
    card.update(metadata)
    card.pop("truncated", None)  # 全文化=未截断：缺省即 false（瘦身批）
    for ev in card.get("evidence") or []:
        if ev.get("evidence_kind") == "raw_verbatim":
            ev["snippet"] = full
            ev.pop("coverage_text_offset", None)
            ev.update(metadata)
            ev.pop("truncated", None)



def _persist_page_set_in_tx(conn, packet: dict, effects: dict,
                            session: dict, plan: dict) -> None:
    """最终事务内：冻结结果集落库 + 首页续页游标签发。

    必须先于 operation 行记录调用——保存的 operation 结果要包含最终
    result_set_id 与 next_cursor（同 key 重放回同一首页与同一游标）。
    """
    ps = effects["page_set"]
    coverage = effects["coverage"]
    if ps["policy"].get("mode") != "off":
        coverage = {**coverage, "_page_judgement": {
            key: packet[key] for key in ("judgement_status", "judged_count", "delivery_action")
            if key in packet}}
    rsid = freeze_set(
        conn, session=session, plan=plan, policy=ps["policy"],
        cards=ps["cards"], coverage=coverage)
    packet["pagination"]["result_set_id"] = rsid
    _np = packet["pagination"].pop("next_position", None)
    if _np is not None:
        packet["pagination"]["next_cursor"] = get_or_issue_cursor(
            conn, rsid, tuple(_np))


