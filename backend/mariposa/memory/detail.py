"""按桶全量详情（docs/05）：引用直读原桶，不再次 recall。

"全量" = 该桶当前获授权的数据及其完整关系边（五域正反方向），不是
整个数据库/邻居桶全文/已物理删除历史。分页在同一 detail snapshot 上
推进（Unicode 码点半开区间，一次性 JSON 字节预算含封装与转义）；中途
桶变更返回 DETAIL_SNAPSHOT_STALE，可对同一 ref 重新开始，仍无需 recall。

一致性（docs/05）：聚合构建前后各取一次跨域版本向量复核，变化则整体
重取一次，仍变化 → DETAIL_SNAPSHOT_UNSTABLE——不把新旧数据拼成一份。

只读副作用合同：不写 memories 业务字段、不建 memory_view_receipts、
不改 last_explicit_open_at/keep/hold/绑定/关系/回忆（原 memory_open
的显式打开链不合并进来）；运行快照写 surface 运行库。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from .. import config, db
from ..errors import NotFound
from ..memory import service as mem_service
from ..relations import routing as relations_routing
from ..retrieval.coverage import slice_metadata, source_span, text_ranges, word_ranges
from ..retrieval.eligibility import is_diary
from ..source import binding as src_binding
from ..source import query as src_query
from ..surfacing import store as surface_store
from ..surfacing.candidates import domain_version_vector
from ..surfacing.models import SurfaceBlocked

#: 段固定顺序（返回序按合同确定，不随调用打乱）
SECTION_ORDER = ("memory", "categories", "mood", "our_words", "source",
                 "recollections", "keeps", "relations")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json_bytes(value) -> int:
    return len(json.dumps(value, ensure_ascii=False,
                          separators=(",", ":")).encode("utf-8"))


def _chunk_text(text: str, byte_limit: int) -> list[dict]:
    """Unicode 码点分片（含封装字节实测；二分逼近上限，不丢增补字符）。

    每片实测 {"start_cp","end_cp","text"} 序列化后 ≤ byte_limit——与包
    reference.chunk_text 同规则（reference 是规则锁定，不是生产代码）。
    """
    if not text:
        return []
    out: list[dict] = []
    start = 0
    while start < len(text):
        lo, hi, best = start + 1, len(text), start
        while lo <= hi:
            end = (lo + hi) // 2
            item = {"start_cp": start, "end_cp": end,
                    "text": text[start:end]}
            if _json_bytes(item) <= byte_limit:
                best, lo = end, end + 1
            else:
                hi = end - 1
        if best == start:
            raise SurfaceBlocked("DETAIL_PARTIAL_UNAVAILABLE",
                                 detail="page_too_small_for_codepoint")
        out.append({"start_cp": start, "end_cp": best,
                    "text": text[start:best]})
        start = best
    return out


# --------------------------------------------------------------- 构建快照

def build_sections(memory_id: str, conn) -> tuple[dict, dict, dict]:
    """取全量段。段级读取失败 → 该段 unavailable（合法空=empty，读取
    失败/权限阻断=unavailable，不都置空数组——docs/05）。"""
    from ..memory import our_words, recollections, keep as keep_mod

    sections: dict = {}
    status: dict = {s: "empty" for s in SECTION_ORDER}

    full = mem_service.get(conn, memory_id)   # 不存在 → NotFound 上抛

    sections["memory"] = {k: full.get(k) for k in (
        "memory_id", "version", "original_title", "memory_date",
        "date_confidence", "occurred_start", "occurred_end", "held_at",
        "created_at", "updated_at", "author", "authored_by", "origin_trigger",
        "representation", "creation_mode", "visibility", "text")}
    status["memory"] = "complete"
    sections["categories"] = full.get("categories") or []
    status["categories"] = "complete" if sections["categories"] else "empty"

    mood = full.get("mood")
    if mood and (mood.get("text") or mood.get("tags")):
        sections["mood"] = mood
        status["mood"] = "complete"
    else:
        sections["mood"] = {}
        status["mood"] = "empty"

    def _safe(fn, section):
        try:
            value = fn()
        except Exception:
            return None, "unavailable"
        return value, ("complete" if value else "empty")

    words, status["our_words"] = _safe(
        lambda: our_words.list_for(memory_id), "our_words")
    sections["our_words"] = words

    # Legacy full-detail calls use the same event evidence semantics as layer 3.
    from .detail_sections import build as build_selected
    def _source():
        return build_selected(memory_id, 'source', conn)[0]['source']
    src, status["source"] = _safe(_source, "source")
    sections["source"] = src
    if src is not None and any(e.get("unavailable") for e in src):
        status["source"] = "partial"

    recl, status["recollections"] = _safe(
        lambda: recollections.list_for(memory_id, include_history=True),
        "recollections")
    sections["recollections"] = recl

    def _keeps():
        marks = keep_mod.marks_of(memory_id)
        return {"marks": marks,
                "active_keepers": keep_mod.active_keepers(memory_id)}

    keeps, status["keeps"] = _safe(_keeps, "keeps")
    sections["keeps"] = keeps
    if keeps is not None and not keeps["marks"]:
        status["keeps"] = "empty"

    def _relations():
        # 五域正反边全页（memory.cards.batch 只带 memory_relation 边，
        # 不能当五域齐全）
        edges: list[dict] = []
        offset = 0
        while True:
            page = relations_routing.list_relations({
                "memory_id": memory_id, "direction": "both",
                "limit": 200, "offset": offset})
            batch = (page.get("relations") or page.get("items")
                     or page.get("edges") or [])
            edges.extend(batch)
            if len(batch) < 200:
                break
            offset += 200
        return edges

    rel, status["relations"] = _safe(_relations, "relations")
    sections["relations"] = rel

    domain_versions = domain_version_vector(conn, memory_id)
    return sections, status, domain_versions


# --------------------------------------------------------------- 分页

def _structured_cost(name: str, payload) -> int:
    return _json_bytes({name: payload}) + len(name) + 8


def _longest_text_field(value) -> str | None:
    if not isinstance(value, dict):
        return None
    best_key, best_len = None, 0
    for k, v in value.items():
        if isinstance(v, str) and len(v) > best_len:
            best_key, best_len = k, len(v)
    return best_key if best_len > 0 else None


def _put_structured(name, payload, st, budget, put):
    limit = budget - 192  # 与 memory 正文分片同额的信封余量
    if not (isinstance(payload, list) and payload):
        if _structured_cost(name, payload) <= limit:
            put(name, payload, st)
            return
        _put_fragmented(name, payload, st, None, limit, put)
        return
    batch: list = []
    for index, value in enumerate(payload):
        if _structured_cost(name, [value]) > limit:
            if batch:
                put(name, batch, "partial")
                batch = []
            _put_fragmented(name, value, st, index, limit, put)
            continue
        if batch and _structured_cost(name, batch + [value]) > limit:
            put(name, batch, "partial")
            batch = []
        batch.append(value)
    if batch:
        put(name, batch, st)


def _put_fragmented(name, value, st, index, limit, put):
    field = _longest_text_field(value)
    if field is None:
        raise SurfaceBlocked(
            "DETAIL_PARTIAL_UNAVAILABLE",
            detail="structured_item_exceeds_page_budget", section=name)
    text = value[field]
    base = {k: v for k, v in value.items() if k != field}
    chunks = _chunk_text(text, limit - _structured_cost(
        name, [{**base, field: "", "partial_item": True,
                "item_index": index, "text_range": [0, 0]}]))
    if not chunks:
        raise SurfaceBlocked("DETAIL_PARTIAL_UNAVAILABLE", section=name)
    for i, ch in enumerate(chunks):
        frag = {**base, field: ch["text"], "partial_item": True,
                "item_index": index,
                "text_range": [ch["start_cp"], ch["end_cp"]]}
        if field == "text":
            frag.pop("coverage_ranges", None)
            frag.update(slice_metadata(value, ch["start_cp"], ch["end_cp"]))
        put(name, [frag], st if i == len(chunks) - 1 else "partial")


def _paginate(sections: dict, status: dict, page_bytes: int) -> list[dict]:
    """字节有界页：长文本码点分片；每页 sections 只含本页承载的段。

    section_status 语义：本页内该段 partial=仍有后续分片；末页由
    read_page 换成全快照状态。返回序固定 = SECTION_ORDER。
    """
    budget = max(1024, int(page_bytes))
    pages: list[dict] = []
    cur: dict = {"sections": {}, "status": {}}
    used = 128  # 信封余量（snapshot_id/游标/版本字段）

    def flush():
        nonlocal cur, used
        if cur["sections"]:
            pages.append(cur)
            cur = {"sections": {}, "status": {}}
            used = 128

    def put(section: str, payload, st: str):
        nonlocal used
        cost = _json_bytes({section: payload}) + len(section) + 8
        # A final short fragment must not be overwritten by the next batch of
        # the same section, even when both fit in the remaining byte budget.
        if section in cur["sections"]:
            flush()
        if used + cost > budget and cur["sections"]:
            flush()
        cur["sections"][section] = payload
        cur["status"][section] = st
        used += cost

    for name in SECTION_ORDER:
        if name not in sections:
            continue
        payload = sections.get(name)
        st = status.get(name, "unavailable")
        if st == "unavailable":
            put(name, None, "unavailable")
            continue
        if name == "memory" and isinstance(payload, dict):
            text = payload.get("text") or ""
            meta = {k: v for k, v in payload.items() if k != "text"}
            ranges = text_ranges(f"memory:{payload['memory_id']}", str(payload["version"]),
                                 text, text)
            provisional = {"coverage_ranges": ranges} if ranges else {}
            room = budget - 192 - _json_bytes(provisional)
            chunks = (_chunk_text(text, room) if text else [])
            if not chunks:
                put(name, {**meta, "text": ""}, st)
            else:
                for i, ch in enumerate(chunks):
                    put(name, {**meta, "text": ch["text"],
                               "text_range": [ch["start_cp"], ch["end_cp"]],
                               **slice_metadata(provisional, ch["start_cp"], ch["end_cp"])},
                        "partial" if i < len(chunks) - 1 else st)
        else:
            # R08（她 1021 指令收口：审计执行包移植）——超大单条结构项给
            # 稳定续页片段合同：最长字符串字段按码点分片（partial_item/
            # item_index/text_range，同 index 按序拼接精确还原），不再
            # 无上界整段交付；真正不可分割（无文本字段）明确拒绝，绝不
            # 静默截断或超门输出。普通条目路径零变化。
            _put_structured(name, payload, st, budget, put)
    flush()
    if not pages:
        pages = [{"sections": {}, "status": {}}]
    return pages


# --------------------------------------------------------------- 读页

def snapshot_key(detail_ref, section=None):
    return f"{detail_ref}/{section}" if section else detail_ref


def read_page(principal, a: dict) -> dict:
    detail_ref = str(a["detail_ref"])
    cursor = a.get("cursor")
    section = a.get("section")
    key = snapshot_key(detail_ref, section)

    def read_version(conn, memory_id):
        if section:
            row = conn.execute("SELECT current_version_no FROM memories WHERE memory_id=?", (memory_id,)).fetchone()
            if row is None: raise NotFound("memory not found", memory_id=memory_id)
            return str(row["current_version_no"])
        return str(mem_service.get(conn, memory_id).get("version") or "")

    def read_vector(conn, memory_id):
        vector = domain_version_vector(conn, memory_id)
        if section in ("source", "relations"):
            from .detail_sections import fingerprint
            vector["_detail_section"] = fingerprint(conn, memory_id, section)
        return vector

    item = _find_surfaced_item(detail_ref) or _find_recalled_item(principal, a)
    if item is None:
        raise SurfaceBlocked("DETAIL_REF_NOT_SEEN")
    if item.get("kind") == "word":
        return _read_word_snapshot(principal, item, a)
    memory_id = item["memory_id"]
    if memory_id:
        with db.formal() as conn:
            if is_diary(conn, memory_id):
                raise SurfaceBlocked("DETAIL_NOT_RECALLABLE")

    # F4d（审计 2026-10-31）：source-only 证据没有记忆桶（memory_id=None），
    # 沿既有 reader 承接：按来源消息分页读原文（前后文窗口一并给出）。
    # 来源层文本出站与补查同门（judge 层 source_excerpt 许可）；无许可时
    # 如实阻断，不退回伪造桶。
    if item.get("kind") == "source" or not memory_id:
        if item.get("recall_session_id"):
            from ..retrieval import raw_access
            from ..recall import judge_policy
            if not raw_access.raw_search_authorized() or not raw_access.judge_outbound_authorization(judge_policy.effective())[0]:
                raise SurfaceBlocked("DETAIL_SOURCE_NOT_AUTHORIZED")
        return _read_source_snapshot(principal, item, a)

    with db.formal() as conn:
        active = conn.execute("SELECT visibility FROM memories WHERE memory_id=?", (memory_id,)).fetchone()
        if active is None or active["visibility"] != "active":
            raise SurfaceBlocked("DETAIL_NOT_FOUND")
        try:
            current_version = read_version(conn, memory_id)
        except NotFound:
            raise SurfaceBlocked("DETAIL_NOT_FOUND", memory_id=memory_id)
        current_vector = read_vector(conn, memory_id)

    if cursor:
        snap = surface_store.load_detail_snapshot_by_ref(key)
        if snap is None:
            raise SurfaceBlocked("DETAIL_REF_NOT_SEEN")
        if (snap["memory_version"] != current_version
                or snap["domain_versions"] != current_vector):
            # 分页中途桶变更：不把新旧数据拼成一份全量（docs/05）
            raise SurfaceBlocked("DETAIL_SNAPSHOT_STALE")
        try:
            if section:
                prefix = f"{section}:p"
                if not str(cursor).startswith(prefix): raise ValueError("wrong section cursor")
                index = int(str(cursor)[len(prefix):])
            else:
                index = int(str(cursor).lstrip("p"))
        except ValueError:
            raise SurfaceBlocked("DETAIL_REF_NOT_SEEN", detail="bad_cursor")
        if not 0 <= index < len(snap["pages"]):
            raise SurfaceBlocked("DETAIL_REF_NOT_SEEN", detail="bad_cursor")
        snap["_section"] = section
        return _page_view(snap, index)

    # 首读=当前最新 + 明示与浮现版本差异（不偷偷给旧正文冒充当前）。
    # 一致性：构建前后版本向量复核，变化整体重取一次，仍变化 UNSTABLE。
    attempts = 0
    while True:
        with db.formal() as conn:
            if section:
                from .detail_sections import build
                sections, status = build(memory_id, section, conn)
                vector = read_vector(conn, memory_id)
            else:
                sections, status, vector = build_sections(memory_id, conn)
        if vector == current_vector:
            break
        attempts += 1
        if attempts > int(config.SURFACE_MAX_SNAPSHOT_RETRIES):
            raise SurfaceBlocked("DETAIL_SNAPSHOT_UNSTABLE")
        with db.formal() as conn:
            current_version = read_version(conn, memory_id)
            current_vector = read_vector(conn, memory_id)

    memory_version = str((sections.get("memory") or {}).get("version")
                         or current_version)
    if sections.get("our_words"):
        with db.formal() as conn:
            for word in sections["our_words"]:
                _add_word_coverage(conn, word, memory_version)
    changed = (memory_version != str(item.get("memory_version") or "")
               or {k: v for k, v in vector.items() if k != "_detail_section"} != (item.get("domain_versions") or {}))
    pages = _paginate(sections, status, config.SURFACE_DETAIL_PAGE_BYTES)
    snapshot_id = surface_store.save_detail_snapshot(
        key, memory_id, memory_version, vector,
        item.get("conversation_scope") or "", principal.principal_id,
        str(item.get("memory_version") or ""), changed, pages,
        status, len(pages) == 1)
    snap = surface_store.load_detail_snapshot_by_ref(key) or {}
    snap["snapshot_id"] = snapshot_id
    snap["_section"] = section
    return _page_view(snap, 0)


def _page_view(snap: dict, index: int):
    pages = snap.get("pages") or [{}]
    page = pages[index]
    last = index == len(pages) - 1
    sections = page.get("sections") or {}
    # 末页 section_status = 全快照状态（complete/empty/unavailable）；
    # 中间页 = 分片状态（partial=仍有后续）
    page_status = dict(page.get("status") or {})
    if last:
        full = snap.get("section_status")
        if isinstance(full, dict) and full:
            page_status = dict(full)
    return {
        "snapshot_id": snap.get("snapshot_id"),
        "memory_id": snap["memory_id"],
        "memory_version": snap["memory_version"],
        "domain_version_vector": snap["domain_versions"],
        "page_index": index,
        "sections": sections,
        "complete": bool(last),
        "next_cursor": None if last else (f"{snap['_section']}:p{index + 1}" if snap.get("_section") else f"p{index + 1}"),
        "section_status": page_status,
        "changed_since_surface": bool(snap.get("changed_since_surface")),
    }


def _find_recalled_item(principal, a: dict) -> dict | None:
    from ..recall import store as recall_store
    from ..recall.shared import require_owned_session
    now = _now_iso()
    with db.recall_runtime() as conn:
        receipt = conn.execute(
            "SELECT r.* FROM recall_receipts r JOIN recall_sessions s"
            " ON s.session_id=r.session_id WHERE r.receipt_id=?"
            " AND s.expires_at>=? AND (r.expires_at IS NULL OR r.expires_at>=?)",
            (a["detail_ref"], now, now)).fetchone()
    if receipt is None or not receipt["detail_json"]:
        return None
    session = recall_store.require_session(receipt["session_id"])
    require_owned_session(principal, session, a)
    detail = json.loads(receipt["detail_json"])
    detail["conversation_scope"] = session["conversation_scope"]
    detail["recall_session_id"] = session["session_id"]
    return detail


def _add_word_coverage(conn, word: dict, memory_version: str) -> None:
    text = word.get("text") or ""
    ranges = word_ranges(conn, f"our_word:{word['word_id']}", memory_version,
                         word.get("source_binding_version"), text, text,
                         word.get("source_ref"), word.get("speaker"))
    if ranges:
        word["coverage_ranges"] = ranges


def _read_word_snapshot(principal, item: dict, a: dict) -> dict:
    """A delivered word grants its own text, never arbitrary parent contents."""
    with db.formal() as conn:
        row = conn.execute(
            "SELECT w.*, m.visibility, m.current_version_no FROM memory_our_words w"
            " JOIN memories m ON m.memory_id=w.memory_id WHERE w.word_id=?",
            (item["word_id"],)).fetchone()
        # Word receipts deliberately omit the parent ID. Resolve it from the formal row.
        if row is not None and is_diary(conn, row["memory_id"]):
            raise SurfaceBlocked("DETAIL_NOT_RECALLABLE")
    if row is None or row["visibility"] != "active" or not config.RECALL_WORDS_ENABLED:
        raise SurfaceBlocked("DETAIL_NOT_FOUND")
    if (row["source_ref"] != item.get("source_ref") or
            row["source_binding_version"] != item.get("source_binding_version")):
        raise SurfaceBlocked("DETAIL_SNAPSHOT_STALE")
    if a.get("section") == "relations":
        raise SurfaceBlocked("DETAIL_SECTION_NOT_AUTHORIZED")
    if a.get("section") == "source":
        from ..retrieval import raw_access
        from ..recall import judge_policy
        if not row["source_ref"] or not raw_access.raw_search_authorized() or not raw_access.judge_outbound_authorization(judge_policy.effective())[0]:
            raise SurfaceBlocked("DETAIL_SOURCE_NOT_AUTHORIZED")
        source_id = row["source_ref"].removeprefix("source_msg:")
        current = src_query.current_context(source_id)
        return _read_source_snapshot(principal, {**item, "kind": "source", "source_id": source_id,
                                     "source_context_version": current["context_version"]}, a)
    key = snapshot_key(a["detail_ref"], "word")
    version = str(row["current_version_no"])
    vector = {"word": mem_service.canonical_hash(dict(row))}
    snap = surface_store.load_detail_snapshot_by_ref(key)
    cursor = a.get("cursor")
    if cursor:
        if snap is None or snap["domain_versions"] != vector:
            raise SurfaceBlocked("DETAIL_SNAPSHOT_STALE")
        try:
            prefix, page = str(cursor).split(":p")
            index = int(page)
            if prefix != "word" or not 0 <= index < len(snap["pages"]):
                raise ValueError()
        except ValueError:
            raise SurfaceBlocked("DETAIL_REF_NOT_SEEN", detail="bad_cursor") from None
    else:
        index = 0
        word = {k: row[k] for k in
                ("word_id", "speaker", "text", "source_ref", "source_binding_version")}
        with db.formal() as conn:
            _add_word_coverage(conn, word, version)
        sections = {"our_words": [word]}
        status = {"our_words": "complete"}
        pages = _paginate(sections, status, config.SURFACE_DETAIL_PAGE_BYTES)
        surface_store.save_detail_snapshot(key, None, version, vector,
            item["conversation_scope"], principal.principal_id, item["memory_version"],
            version != item["memory_version"], pages, status, len(pages) == 1)
        snap = surface_store.load_detail_snapshot_by_ref(key)
    snap["_section"] = "word"
    return {**_page_view(snap, index), "kind": "word"}


def _find_surfaced_item(detail_ref: str) -> dict | None:
    """已见 ref 门：detail_ref 必须来自未过期验证回执的 items（服务器
    解析为真实 memory_id 与授权定位票据——模型不传 actor/scope/query，
    docs/05）。"""
    now = _now_iso()
    with db.recall_runtime() as conn:
        rows = conn.execute(
            "SELECT conversation_scope, items_json FROM"
            " surface_validation_receipts WHERE status='issued'"
            " AND expires_at >= ? LIMIT 500", (now,)).fetchall()
    for r in rows:
        try:
            items = json.loads(r["items_json"])
        except (ValueError, TypeError):
            continue
        for it in items:
            if isinstance(it, dict) and it.get("detail_ref") == detail_ref:
                out = dict(it)
                out["conversation_scope"] = r["conversation_scope"]
                return out
    return None

def _read_source_snapshot(principal, item: dict, a: dict) -> dict:
    """无桶来源沿既有会话reader取范围、detail快照做整体字节分页。"""
    source_id = str(item.get("source_id") or "")
    try:
        current = src_query.current_context(source_id)
    except NotFound:
        raise SurfaceBlocked("DETAIL_SNAPSHOT_STALE") from None
    conversation_id = current["conversation"]["id"]
    cursor = a.get("cursor")
    page_no = None
    part = 0
    cursor_version = None
    if cursor:
        try:
            prefix, cursor_version, number, part_raw = str(cursor).split(":")
            if prefix != "source":
                raise ValueError()
            page_no = int(number)
            if part_raw == "last":
                part = None
            elif part_raw.startswith("p"):
                part = int(part_raw[1:])
            else:
                raise ValueError()
            if page_no < 1 or (part is not None and part < 0):
                raise ValueError()
        except ValueError:
            raise SurfaceBlocked("DETAIL_REF_NOT_SEEN", detail="bad_cursor") from None
    with db.formal() as conn:
        version = src_query.conversation_version(conn, conversation_id)
    if cursor_version is not None and cursor_version != version:
        raise SurfaceBlocked("DETAIL_SNAPSHOT_STALE")
    try:
        opened = src_query.get_conversation(
            conversation_id, page=page_no or 1, limit=10,
            around_message_id=source_id if page_no is None else None)
    except NotFound:
        raise SurfaceBlocked("DETAIL_SNAPSHOT_STALE") from None
    page_no = opened["page"]
    key = snapshot_key(a["detail_ref"], f"source:{page_no}")
    snap = surface_store.load_detail_snapshot_by_ref(key)
    if cursor and snap and snap["domain_versions"].get("source") != version:
        raise SurfaceBlocked("DETAIL_SNAPSHOT_STALE")
    if not snap or not cursor:
        rows = []
        for msg in opened["messages"]:
            text = msg.get("text") or ""
            rows.append({
                "message_id": msg["message_id"], "speaker": msg.get("speaker"),
                "occurred_at": msg.get("created_at"), "text": text,
                "attachments": msg.get("attachments") or [],
                **source_span(f"source_msg:{msg['message_id']}", text, 0, len(text)),
            })
        status = {"source": "complete" if rows else "empty"}
        # 元数据和游标也占字节；所有正文都经过同一个结构分片器。
        pages = _paginate({"source": rows}, status,
                          config.SURFACE_DETAIL_PAGE_BYTES - 768)
        with db.formal() as conn:
            if version != src_query.conversation_version(conn, conversation_id):
                raise SurfaceBlocked("DETAIL_SNAPSHOT_UNSTABLE")
        vector = {"source": version, "page": page_no,
                  "total_pages": opened["total_pages"]}
        changed = (current["context_version"] != item.get("source_context_version"))
        surface_store.save_detail_snapshot(
            key, None, version, vector, item.get("conversation_scope") or "",
            principal.principal_id, item.get("source_context_version"), changed,
            pages, status, len(pages) == 1 and not opened["has_more"])
        snap = surface_store.load_detail_snapshot_by_ref(key)
    if not snap:
        raise SurfaceBlocked("DETAIL_REF_NOT_SEEN", detail="bad_cursor")
    if part is None:
        part = len(snap["pages"]) - 1
    if part >= len(snap["pages"]):
        raise SurfaceBlocked("DETAIL_REF_NOT_SEEN", detail="bad_cursor")
    result = _page_view(snap, part)
    result["kind"] = "source"
    more_parts = part + 1 < len(snap["pages"])
    more_pages = page_no < snap["domain_versions"]["total_pages"]
    result["next_cursor"] = (f"source:{version}:{page_no}:p{part + 1}" if more_parts else
                             f"source:{version}:{page_no + 1}:p0" if more_pages else None)
    result["complete"] = not (more_parts or more_pages)
    if part > 0:
        result["previous_cursor"] = f"source:{version}:{page_no}:p{part - 1}"
    elif page_no > 1:
        result["previous_cursor"] = f"source:{version}:{page_no - 1}:last"
    return result


# --------------------------------------------------------------- 已认证用户完整桶直读（§7.2-7.4）

def _enrich_relations(conn, edges: list[dict] | None) -> list[dict] | None:
    """为前端直读补全 relations 里的 plan_link / memory_relation 目标摘要，不另建第二套计划链接正本。"""
    if edges is None:
        return None
    from ..plans import service as plans_mod
    enriched: list[dict] = []
    for edge in edges:
        item = dict(edge)
        other = dict(edge.get("other") or {})
        domain = edge.get("domain")
        try:
            if domain == "plan_link" and other.get("plan_id"):
                p = plans_mod.get(conn, other["plan_id"])
                other.update({
                    "title": p.get("title"),
                    "state": p.get("state"),
                    "version": p.get("version"),
                    "due_at": p.get("due_at"),
                    "deadline_date": p.get("deadline_date"),
                    "due_precision": p.get("due_precision"),
                    "deadline_missing": p.get("deadline_missing"),
                    "overdue": p.get("overdue"),
                    "created_at": p.get("created_at"),
                    "completed_at": p.get("completed_at"),
                    "abandoned_at": p.get("abandoned_at"),
                })
            elif domain == "memory_relation" and other.get("memory_id"):
                m = mem_service.get(conn, other["memory_id"])
                other.update({
                    "title": m.get("original_title"),
                    "memory_date": m.get("memory_date"),
                })
        except NotFound:
            item["unavailable"] = True
        item["other"] = other
        enriched.append(item)
    return enriched


def read_bucket_direct(memory_id: str, *, cursor: str | None = None,
                       section: str | None = None,
                       page_bytes: int | None = None) -> dict:
    """已认证用户直接读取完整记忆桶（§7.2-7.4）。

    - 复用 build_sections / detail_sections，不跑 Sol/Jev/recall，不要求 detail_ref 票据；
    - 严格只读：不写 memory_view_receipts，不触发明确打开确认；
    - 翻页游标绑定版本与跨域版本向量，中途桶变更返回 DETAIL_SNAPSHOT_STALE，不拼接新旧版本。
    """
    import hashlib
    from ..errors import Forbidden

    if section is not None and section not in ("memory", "relations", "source"):
        raise Forbidden("section 必须是 memory / relations / source",
                        code="INVALID_ARGUMENT")

    def _snapshot_vector(conn) -> dict:
        from .detail_sections import fingerprint
        vec = domain_version_vector(conn, memory_id)
        if section in ("source", "relations"):
            vec["_detail_section"] = fingerprint(conn, memory_id, section)
        elif section is None:
            vec["_source_fp"] = fingerprint(conn, memory_id, "source")
            vec["_relations_fp"] = fingerprint(conn, memory_id, "relations")
        return vec

    with db.formal() as conn:
        active = conn.execute(
            "SELECT visibility, current_version_no FROM memories WHERE memory_id=?",
            (memory_id,),
        ).fetchone()
        if active is None or active["visibility"] != "active":
            raise NotFound("memory not found", memory_id=memory_id)
        current_version = str(active["current_version_no"])
        current_vector = _snapshot_vector(conn)

    attempts = 0
    while True:
        with db.formal() as conn:
            if section:
                from .detail_sections import build as build_selected
                sections, status = build_selected(memory_id, section, conn)
                if section == "relations" and isinstance(sections.get("relations"), list):
                    sections["relations"] = _enrich_relations(conn, sections["relations"])
                vector = _snapshot_vector(conn)
            else:
                sections, status, _base_vec = build_sections(memory_id, conn)
                if isinstance(sections.get("relations"), list):
                    sections["relations"] = _enrich_relations(conn, sections["relations"])
                vector = _snapshot_vector(conn)
            # D09/D11：仅统计正式事件原文绑定（含 memory_source_spans），不把旧引语绑定混算作事件原文
            source_count = conn.execute(
                "SELECT count(*) FROM memory_source_bindings b"
                " JOIN memory_source_spans s ON s.binding_id=b.binding_id"
                " WHERE b.memory_id=?",
                (memory_id,),
            ).fetchone()[0]
        if vector == current_vector:
            break
        attempts += 1
        if attempts > int(config.SURFACE_MAX_SNAPSHOT_RETRIES):
            raise Forbidden("桶在读取期间持续变更，请重试", code="DETAIL_SNAPSHOT_UNSTABLE")
        with db.formal() as conn:
            row = conn.execute(
                "SELECT current_version_no FROM memories WHERE memory_id=?",
                (memory_id,),
            ).fetchone()
            if row is None:
                raise NotFound("memory not found", memory_id=memory_id)
            current_version = str(row["current_version_no"])
            current_vector = _snapshot_vector(conn)

    budget = int(page_bytes) if page_bytes is not None else int(config.SURFACE_DETAIL_PAGE_BYTES)
    pages = _paginate(sections, status, budget)
    sig_payload = {
        "vector": vector,
        "budget": budget,
        "source_count": int(source_count or 0),
        "sections_digest": hashlib.sha256(
            json.dumps({"sections": sections, "status": status}, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest(),
    }
    vec_sig = hashlib.sha256(
        json.dumps(sig_payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]

    index = 0
    if cursor:
        parts = str(cursor).split(":")
        expected_prefix = section or "full"
        if len(parts) != 4 or parts[0] != expected_prefix or not parts[3].startswith("p"):
            raise Forbidden("无效分页游标", code="INVALID_CURSOR")
        c_ver, c_sig, c_page = parts[1], parts[2], parts[3][1:]
        if c_ver != current_version or c_sig != vec_sig:
            raise Forbidden("记忆桶已更新，请重新读取详情", code="DETAIL_SNAPSHOT_STALE")
        try:
            index = int(c_page)
        except ValueError:
            raise Forbidden("无效分页游标", code="INVALID_CURSOR")
        if not 0 <= index < len(pages):
            raise Forbidden("分页游标越界", code="INVALID_CURSOR")

    page = pages[index]
    last = index == len(pages) - 1
    page_status = dict(status) if last else dict(page.get("status") or {})
    prefix = section or "full"
    next_cursor = None if last else f"{prefix}:{current_version}:{vec_sig}:p{index + 1}"

    src_items = sections.get("source") if isinstance(sections.get("source"), list) else []
    if int(source_count or 0) == 0:
        event_source_status = "unbound"
    elif status.get("source") in ("partial", "unavailable") or any(
        isinstance(x, dict) and (x.get("unavailable") or x.get("status") == "unresolvable")
        for x in src_items
    ):
        event_source_status = "unavailable"
    else:
        event_source_status = "bound"

    return {
        "memory_id": memory_id,
        "memory_version": current_version,
        "domain_version_vector": vector,
        "source_count": int(source_count or 0),
        "event_source_status": event_source_status,
        "page_index": index,
        "total_pages": len(pages),
        "sections": page.get("sections") or {},
        "section_status": page_status,
        "complete": bool(last),
        "next_cursor": next_cursor,
    }
