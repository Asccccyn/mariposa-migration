"""surface 候选池（P2 分级检索，她 2026-10-20 二批复）。

不复制第二套 BM25/Dense（docs/02）：Tier1 结构化日期走 memories 日期索引，
Tier2 词法复用 recall.pipeline.round1_lexical_hits（真实 scoped BM25），
Tier3 Dense 复用 retrieval.candidate_service.dense_tail——只在确定性准入
失败后、模型已常驻、预算允许时补查。

旧的"每假设整句语义查询 + 无条件 Dense"构建器已退役：它让 Dense 对每个
假设无条件运行，且日期从不作为结构化条件。
"""
from __future__ import annotations

import hashlib

from .. import config
from ..memory import service as mem_service
from ..retrieval import candidate_service
from ..retrieval.eligibility import RECALLABLE_SQL
from ..errors import NotFound


def candidate_key(candidate: dict) -> str:
    """Identify the evidence under judgment, retaining its canonical resource reference."""
    ref = candidate["resource_ref"]
    ranges = candidate.get("coverage_ranges") or []
    if candidate.get("kind") == "source" and ranges:
        span = ranges[0]
        return f"{ref}@{span['content_version']}:{span['start_char']}:{span['end_char']}"
    if candidate.get("kind") == "words":
        return f"{ref}@{candidate.get('content_version')}:{candidate.get('source_context_status')}"
    return ref


def verified_raw_context(candidate: dict) -> bool:
    return (candidate.get("source_context_status") == "complete"
            and (candidate.get("kind") == "source"
                 or candidate.get("body_hash") == candidate.get("source_body_hash"))
            and any(r["resource_ref"].startswith("source_msg:")
                    for r in candidate.get("coverage_ranges") or []))


def source_evidence_key(candidate: dict) -> tuple | None:
    """Same actual source range and review material across saved/raw representations."""
    for r in candidate.get("coverage_ranges") or []:
        if r["resource_ref"].startswith("source_msg:"):
            return (r["resource_ref"], r["content_version"], r["start_char"], r["end_char"],
                    candidate.get("speaker"), candidate.get("memory_date"),
                    candidate.get("source_context_text"), candidate.get("quote_text"))
    return None


def domain_version_vector(conn, memory_id: str) -> dict:
    """跨栏目变更检测向量（R23）：正文版本 ≠ 各域版本，分别取指纹。

    指纹是确定性变更检测（count/max 聚合），不是语义版本号；不宣传
    跨服务全局原子。
    """

    def _one(sql: str, params: tuple) -> str:
        row = conn.execute(sql, params).fetchone()
        return "|".join(str(v) for v in tuple(row))

    return {
        "memory": _one(
            "SELECT current_version_no, updated_at FROM memories"
            " WHERE memory_id=?", (memory_id,)),
        "words": _one(
            "SELECT COUNT(*), COALESCE(MAX(ordinal),0),"
            " COALESCE(MAX(created_at),'') FROM memory_our_words"
            " WHERE memory_id=?", (memory_id,)),
        "recollections": _one(
            "SELECT COUNT(*), COALESCE(MAX(version),0),"
            " COALESCE(MAX(written_at),'') FROM memory_recollections"
            " WHERE memory_id=?", (memory_id,)),
        "keeps": _one(
            "SELECT COUNT(*), COALESCE(SUM(revoked_at IS NULL),0)"
            " FROM memory_keeps WHERE memory_id=?", (memory_id,)),
        "categories": _one(
            "SELECT COUNT(*) FROM memory_categories WHERE memory_id=?",
            (memory_id,)),
    }


def memory_current_state(conn, memory_id: str, *, include_words: bool | None = None) -> dict:
    """check/detail/validate 复核用：当前正文+日期（单日与区间）+版本向量。"""
    full = mem_service.get(conn, memory_id)
    if "diary" in (full.get("categories") or []):
        raise NotFound("diary is not recall material", memory_id=memory_id)
    state = {
        "memory_id": memory_id,
        "content_version": str(full.get("version") or ""),
        "memory_date": full.get("memory_date"),
        "date_confidence": full.get("date_confidence"),
        "occurred_start": full.get("occurred_start"),
        "occurred_end": full.get("occurred_end"),
        "event_text": full.get("text") or "",
        "domain_versions": domain_version_vector(conn, memory_id),
    }
    if include_words is not None:
        state["bundle"] = _memory_delivery_bundle(conn, full, include_words)
    return state


# ======================================================================
# P2 分级检索（她 2026-10-20 二批复）：结构化日期 → 全作用域词法 →
# （确定性失败后、按预算）Dense。每个分区独立；唯一性只在未截断的
# 日期集上证明；召回命中与强事件身份严格分开（anchors.py）。
# ======================================================================

def _entry_from_memory(conn, memory_id: str, hyp_id: str,
                       card: dict | None = None) -> dict | None:
    """由 memory_id 构造池条目（完整正文、日期、证据、域版本）。"""
    try:
        full = mem_service.get(conn, memory_id)
    except Exception:
        return None
    if full.get("visibility") not in (None, "active"):
        return None
    text = full.get("text") or ""
    from ..retrieval.coverage import text_ranges
    c = card or {
        "channel": "event", "memory_id": memory_id,
        "representation": full.get("representation") or "full",
        "content_version": str(full.get("version") or ""),
        "_row": {"whitelist_body": text, "compression_state": "full"},
    }
    if not c.get("evidence"):
        candidate_service.attach_event_evidence(conn, [c])
    return {
        "resource_ref": f"memory:{memory_id}",
        "memory_id": memory_id,
        "content_version": str(full.get("version") or ""),
        "memory_date": full.get("memory_date"),
        "date_confidence": full.get("date_confidence"),
        "occurred_start": full.get("occurred_start"),
        "occurred_end": full.get("occurred_end"),
        "original_title": full.get("original_title"),
        "categories": full.get("categories") or [],
        "event_text": text,
        "coverage_ranges": text_ranges(f"memory:{memory_id}", str(full.get("version") or ""), text, text),
        "body_hash": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "body_bytes": len(text.encode("utf-8")),
        "domain_versions": domain_version_vector(conn, memory_id),
        "evidence": c.get("evidence") or [],
        "rrf_score": 0.0,
        "hypotheses": [hyp_id],
        "tier_hits": [],
        "recall_hit": False,
        "strong_match": None,
    }


def _min_year(conn) -> int | None:
    row = conn.execute(
        "SELECT MIN(substr(m.memory_date,1,4)) AS y FROM memories m"
        " WHERE m.visibility='active' AND m.memory_date IS NOT NULL"
        f" AND {RECALLABLE_SQL}").fetchone()
    row2 = conn.execute(
        "SELECT MIN(substr(m.occurred_start,1,4)) AS y FROM memories m"
        " WHERE m.visibility='active' AND m.occurred_start IS NOT NULL"
        f" AND {RECALLABLE_SQL}").fetchone()
    years = [int(r["y"]) for r in (row, row2)
             if r and r["y"] and str(r["y"]).isdigit()]
    return min(years) if years else None


def _iso(y: int, m: int, d: int) -> str | None:
    import datetime as _dt
    try:
        return _dt.date(y, m, d).isoformat()
    except ValueError:
        return None


DATE_ARM_SQL = (
    "SELECT m.memory_id FROM memories m INDEXED BY idx_memories_date"
    " WHERE m.visibility='active' AND m.memory_date >= ? AND m.memory_date <= ?"
    f" AND {RECALLABLE_SQL}"
    " AND m.memory_id > ? ORDER BY m.memory_id LIMIT ?")
OCCURRED_ARM_SQL = (
    "SELECT m.memory_id FROM memories m"
    " WHERE m.visibility='active' AND m.occurred_start IS NOT NULL"
    f" AND {RECALLABLE_SQL}"
    " AND substr(m.occurred_start,1,10) <= ?"
    " AND (m.occurred_end IS NULL OR substr(m.occurred_end,1,10) >= ?)"
    " AND m.memory_id > ? ORDER BY m.memory_id LIMIT ?")


def _keyset_ids(conn, sql: str, params: list, batch: int = 500) -> tuple[list[str], bool]:
    """与 recall.pipeline._scope_pool_ids 同语义的 keyset 取尽（安全阀
    RECALL_POOL_MAX_BUCKETS；触顶前探针确认还有下一桶才标 truncated）。
    memory_date 臂显式 INDEXED BY idx_memories_date——无统计信息时规划器
    会偏向 (visibility) 索引后全扫，这里不依赖规划器猜测。"""
    cap = max(1, config.RECALL_POOL_MAX_BUCKETS)
    ids: list[str] = []
    cursor = ""
    truncated = False
    while True:
        rows = conn.execute(sql, params + [cursor, batch]).fetchall()
        if not rows:
            break
        ids.extend(r["memory_id"] for r in rows)
        if len(ids) >= cap:
            del ids[cap:]
            more = conn.execute(sql, params + [ids[-1], 1]).fetchone()
            truncated = more is not None
            break
        if len(rows) < batch:
            break
        cursor = ids[-1]
    return ids, truncated


def date_set(conn, dates: list[dict], now_year: int) -> dict:
    """Tier1：显式日期约束的**完整**候选枚举（不补年份）。

    有年份 → 该日；无年份 → 作用域内 [min 年, now 年] 逐年同月日
    （跨年候选全部纳入竞争）。两条谓词分开查：memory_date 精确日走
    idx_memories_date（显式 INDEXED BY）；occurred 区间重叠无索引（只扫
    occurred_start 非空的行，如实记 scan）。返回 {ids, truncated, ran, days}。
    """
    if not dates:
        return {"ids": [], "truncated": False, "ran": False, "days": []}
    days: list[str] = []
    lo = _min_year(conn)
    for d in dates:
        if d.get("year"):
            iso = _iso(int(d["year"]), int(d["month"]), int(d["day"]))
            if iso:
                days.append(iso)
        elif lo is not None:
            for y in range(lo, now_year + 1):
                iso = _iso(y, int(d["month"]), int(d["day"]))
                if iso:
                    days.append(iso)
    days = list(dict.fromkeys(days))
    ids: list[str] = []
    seen: set[str] = set()
    truncated = False
    for day in days:
        for sql in (DATE_ARM_SQL, OCCURRED_ARM_SQL):
            part, tr = _keyset_ids(conn, sql, [day, day])
            truncated = truncated or tr
            for mid in part:
                if mid not in seen:
                    seen.add(mid)
                    ids.append(mid)
    return {"ids": ids, "truncated": truncated, "ran": True, "days": days}


def lexical_hits(conn, span: str, hyp_id: str, terms: list[str]) -> dict:
    """Tier2：全作用域（active）BM25 召回——**不**按日期预筛，以便发现
    无日期但强身份的竞争候选。返回 {cards_by_id, coverage, ran}。"""
    if not terms:
        return {"cards_by_id": {}, "coverage": "not_requested", "ran": False}
    from ..recall import pipeline as _pl
    plan = {
        "request_ref": f"surface:{hyp_id}", "original_request": span,
        "intent": "recall_event", "channels": ["event"],
        "lexical_terms": list(terms), "exact_phrases": [],
        "explicit_constraints": {}, "explicit_negative_constraints": {},
        "resolved_references": [], "inferred_hints": [],
        "alternate_queries": [], "unknowns": [],
        "temporal_axis": "event_time", "evidence_requirement": "any",
        "raw_fallback": "off",
    }
    cov: dict = {}
    cards = _pl.round1_lexical_hits(conn, plan, set(), cov)
    by_id = {}
    for c in cards:
        by_id.setdefault(c["memory_id"], c)
    return {"cards_by_id": by_id,
            "coverage": cov.get("event") or "unknown", "ran": True}


def latest_person_events(conn, names: list[str], hyp_id: str, cap: int) -> dict:
    """Collect the newest dated event text matches in the authorised corpus."""
    from ..retrieval.projection import normalize_search_text
    terms = [normalize_search_text(name) for name in names]
    needles = [f" {term} " for term in terms if term]
    clauses = " OR ".join("instr(' ' || rd.whitelist_body || ' ', ?) > 0" for _ in needles)
    rows = conn.execute(
        "SELECT m.memory_id FROM memories m JOIN retrieval_documents rd USING(memory_id)"
        " WHERE m.visibility='active' AND m.date_confidence='exact'"
        f" AND {RECALLABLE_SQL}"
        " AND m.memory_date IS NOT NULL AND rd.projection_kind='full'"
        f" AND ({clauses}) ORDER BY m.memory_date DESC, m.memory_id LIMIT ?",
        [*needles, cap + 1]).fetchall() if needles else []
    entries = []
    for row in rows[:cap]:
        entry = _entry_from_memory(conn, row["memory_id"], hyp_id)
        if entry is not None:
            entry["recall_hit"] = True
            entry["tier_hits"].append("person_latest")
            entries.append(entry)
    status = "partial_latest_window" if len(rows) > cap else "complete_within_scope"
    return {"candidates": entries,
            "tiers": {"dense": {"status": "not_requested", "hits": 0},
                      "person_latest": {"status": status, "hits": len(entries)}},
            "completeness": {"lexical_coverage": "not_requested"}}


def tiered_partition_retrieval(conn, query: dict, hyp_id: str,
                               constraints: dict, now_year: int) -> dict:
    """Tier0–2（v5：消费 Sol 查询方向）：keywords 做词面（缺省回退
    semantic 的锚点词项），semantic 留给 Tier3 Dense；日期集仍来自用户
    原话约束 + plan.time_hint 的显式日期。每候选记 tier_hits /
    recall_hit / strong_match。Dense 不在此处（确定性失败后按预算补）。"""
    from . import anchors
    semantic = str(query.get("semantic") or "")
    keywords = [k for k in (query.get("keywords") or [])
                if isinstance(k, str) and k.strip()]
    # Sol 给了区分性词面就用词面；没给才退回锚点切词（不把所有词 AND——
    # BM25 词项天然 OR 排序，docs/02 §4）
    terms = keywords or anchors.recall_terms(semantic)
    span = semantic or " ".join(keywords)
    t1 = date_set(conn, constraints.get("dates") or [], now_year)
    t2 = lexical_hits(conn, span, hyp_id, terms)
    entries: dict[str, dict] = {}
    for mid in t1["ids"]:
        e = _entry_from_memory(conn, mid, hyp_id)
        if e is not None:
            e["tier_hits"].append("date")
            entries[mid] = e
    for rank, (mid, card) in enumerate(t2["cards_by_id"].items(), 1):
        e = entries.get(mid) or _entry_from_memory(conn, mid, hyp_id, card)
        if e is None:
            continue
        e["tier_hits"].append("lexical")
        e["lexical_rank"] = rank
        e["recall_hit"] = True
        e["matched_fields"] = list(card.get("matched_fields") or [])
        entries[mid] = e
    for e in entries.values():
        e["strong_match"] = anchors.strong_identity_match(span, e)
    return {
        "recall_terms": terms,
        "tiers": {
            "date": {"ran": t1["ran"], "size": len(t1["ids"]),
                     "truncated": t1["truncated"], "days": t1["days"]},
            "lexical": {"ran": t2["ran"], "coverage": t2["coverage"],
                        "hits": len(t2["cards_by_id"])},
            "dense": {"status": "not_requested", "hits": 0},
        },
        "completeness": {
            "date_set_size": len(t1["ids"]),
            "date_set_truncated": t1["truncated"],
            "lexical_coverage": (t2["coverage"] if t2["ran"]
                                 else "complete_within_scope" if not terms
                                 else "unknown"),
        },
        "candidates": list(entries.values()),
    }


def dense_supplement(conn, semantic: str, hyp_id: str,
                     existing: dict[str, dict],
                     budget_left: int) -> tuple[list[dict], dict]:
    """Tier3：确定性失败后按预算补 Dense。条件：provider 配置 ∧ 本进程
    已常驻（semantic.dense_ready）∧ 预算 >0。Dense 候选
    只进语义路径（相似度不是身份）。空结果不等于"库里没有"——状态由
    调用方写入 coverage。
    F2（审计 2026-10-31）：semantic 模块 import 曾遮蔽同名参数，把模块
    对象传给 dense_tail——模块使用别名，输入校验仍由入口schema负责。"""
    from ..retrieval import semantic as _semantic_mod
    from ..retrieval import query_plan as qp
    from ..retrieval.semantic import LOCAL_PROVIDERS
    status = {"status": "not_requested", "hits": 0, "pending": 0}
    if config.SEMANTIC_PROVIDER not in LOCAL_PROVIDERS:
        status["status"] = "unavailable"
        return [], status
    if budget_left <= 0:
        status["status"] = "skipped_budget"
        return [], status
    if not _semantic_mod.dense_ready():
        status["status"] = "skipped_cold"
        return [], status
    where, params, _, _ = qp.AllowedScope.for_plan({"explicit_constraints": {}})
    cov: dict = {}
    degraded: list[str] = []
    try:
        cards = candidate_service.dense_tail(
            conn, {"semantic_query": semantic}, [], [], where, params, set(),
            cov, degraded)
    except Exception:
        status["status"] = "provider_error"
        return [], status
    status["status"] = cov.get("dense_event") or "complete_within_scope"
    status["pending"] = int(cov.get("dense_pending_vectors") or 0)
    out: list[dict] = []
    for rank, c in enumerate(cards, 1):
        mid = c["memory_id"]
        if mid in existing:
            existing[mid]["tier_hits"].append("dense")
            existing[mid]["dense_rank"] = rank
            continue
        e = _entry_from_memory(conn, mid, hyp_id, c)
        if e is None:
            continue
        e["tier_hits"].append("dense")
        e["dense_score"] = c.get("score")
        e["dense_rank"] = rank
        out.append(e)
    status["hits"] = len(cards)
    return out, status


# ======================================================================
# words 通道（SOL_RECALL_REFACTOR v5）：route=words/mixed 时经既有
# retrieval/words.words_search（"我们的话"，真实说话人/来源保留）。
# ======================================================================

def normalized_blocked_refs(excluded_ids) -> set[str]:
    """RECALL_SOURCE_BOUNDARY（2026-11-01）：把宿主下推的来源排除集
    （sm id 或 source_msg:sm id）归一为两种形态都收的集合。
    排除键=来源身份，绝不按文本相等（真旧原文逐字相同仍合格，T05）。"""
    out: set[str] = set()
    for x in excluded_ids or []:
        if not isinstance(x, str) or not x:
            continue
        sid = x.split(":", 1)[1] if x.startswith("source_msg:") else x
        if sid.startswith("sm_"):
            out.add(sid)
            out.add(f"source_msg:{sid}")
    return out


def _quote_scope(query: dict, speaker: str | None) -> dict:
    scope = {"speaker": speaker} if speaker in ("jiaming", "qiaosheng") else {}
    dates = query.get("_dates") or []
    if len(dates) == 1 and all(dates[0].get(key) for key in ("year", "month", "day")):
        date = dates[0]
        iso = _iso(date["year"], date["month"], date["day"])
        if iso:
            scope["source_date"] = {"from": iso, "to": iso}
    return scope


def _quote_date_matches(query: dict, date: str | None) -> bool:
    from . import facts
    dates = [facts.DateConstraint.from_dict(value) for value in query.get("_dates") or []]
    return not dates or facts.check_time({"memory_date": date}, dates) == "pass"


def words_candidates(conn, query: dict, hyp_id: str,
                     speaker: str | None = None,
                     excluded_ids: list[str] | None = None) -> dict:
    """按 Sol 查询方向查 our_words；plan.speaker 只约束 words 方向
    （不污染事件通道）。命中条目带 kind=words 与真实说话人/来源。

    excluded_ids：本轮新生成、来源绑定全部落在排除集内的引语桶
    （当前消息的派生副本，T04）不合格；绑定指向旧来源或无绑定的
    旧桶一律保留（缺字段不全局禁用，B5）。"""
    from ..retrieval import words as words_mod
    blocked = normalized_blocked_refs(excluded_ids)
    semantic = str(query.get("semantic") or "")
    keywords = [k for k in (query.get("keywords") or [])
                if isinstance(k, str) and k.strip()]
    if not semantic and not keywords:
        return {"hits": 0, "coverage": "not_requested", "candidates": []}
    plan = {
        "request_ref": f"surface-words:{hyp_id}",
        "original_request": semantic or " ".join(keywords),
        "intent": "recall_words", "channels": ["words"],
        "lexical_terms": keywords or list(semantic),
        "exact_phrases": [],
        "explicit_constraints": _quote_scope(query, speaker),
        "explicit_negative_constraints": {},
        "resolved_references": [], "inferred_hints": [],
        "alternate_queries": [], "unknowns": [],
        "temporal_axis": "event_time", "evidence_requirement": "any",
        "raw_fallback": "off",
    }
    result = words_mod.words_search(conn, plan)
    if config.SEMANTIC_PROVIDER:
        plan["semantic_query"] = semantic
    dense_coverage: dict = {}
    hits = words_mod.fuse_dense(conn, plan, result.get("hits") or [], dense_coverage)
    dense = dense_coverage.get("words_dense")
    if dense and dense != "complete_within_scope":
        result["coverage"] = f"dense_{dense}"
    out: list[dict] = []
    for hit in hits:
        # 来源资格（T04）：hit 的来源绑定（单一 source_ref）落在排除集内
        # → 本轮派生引语，不进池不占 JEV 配额；无绑定/旧绑定保留
        hit_ref = hit.get("source_ref")
        if hit_ref and normalized_blocked_refs([hit_ref]) & blocked:
            continue
        if not _quote_date_matches(query, hit.get("memory_date")):
            continue
        # The complete saved quote is the deliverable words resource. Longer
        # quotes still take the existing prepare/validation byte limits.
        primary = next((ev for ev in hit.get("evidence") or []
                        if ev.get("evidence_kind") in ("word_verbatim", "word_unverified")), {})
        quote = primary.get("snippet") or hit.get("excerpt") or ""
        e = {
            "kind": "words",
            "resource_ref": hit.get("resource_ref")
            or f"our_word:{hit.get('word_id', hit.get('id'))}",
            "word_id": hit.get("word_id") or hit.get("id"),
            "memory_id": hit.get("memory_id"),
            "content_version": str(hit.get("content_version") or ""),
            "coverage_ranges": primary.get("coverage_ranges") or [],
            "memory_date": hit.get("memory_date"),
            "date_confidence": None,
            "original_title": None,
            "event_text": quote,
            "quote_text": quote,
            "body_hash": hashlib.sha256(
                quote.encode("utf-8")).hexdigest(),
            "speaker": hit.get("speaker"),
            "source_ref": hit.get("source_ref"),
            "source_binding_version": hit.get("source_binding_version"),
            "evidence": hit.get("evidence") or [],
            "rrf_score": float(hit.get("rrf_score") or hit.get("score") or 0.0),
            "hypotheses": [hyp_id],
            "tier_hits": ["words"],
            "recall_hit": True,
            "strong_match": None,
        }
        out.append(e)
    return {"hits": len(out), "coverage": result.get("coverage"),
            "candidates": out}


def words_current_state(conn, word_id: str) -> dict | None:
    """words 证据的当前状态复核（validate/check 用）：引语原文、说话人、
    来源绑定版本。行被删或正文漂移 → 交付侧按陈旧处理。"""
    row = conn.execute(
        "SELECT w.word_id, w.text, w.speaker, w.source_ref,"
        " w.source_binding_version, w.memory_id, m.current_version_no"
        " FROM memory_our_words w LEFT JOIN memories m"
        f" ON m.memory_id=w.memory_id WHERE w.word_id=? AND {RECALLABLE_SQL}",
        (word_id,)).fetchone()
    if row is None:
        return None
    return {
        "word_id": row["word_id"],
        "quote_text": row["text"] or "",
        "speaker": row["speaker"],
        "source_ref": row["source_ref"],
        "source_binding_version": row["source_binding_version"],
        "memory_id": row["memory_id"],
        "memory_version": str(row["current_version_no"] or ""),
    }


def _memory_delivery_bundle(conn, memory: dict, include_words: bool) -> dict | None:
    """Owner/model display fields of the current memory, read in one formal snapshot."""
    from ..retrieval.coverage import text_ranges, word_ranges
    if memory["visibility"] != "active" or memory.get("content_gap") or not memory.get("text"):
        return None
    memory_id = memory["memory_id"]
    version = str(memory["version"])
    text = memory["text"]
    ranges = text_ranges(f"memory:{memory_id}", version, text, text)
    view = {"text": text, "our_words": [], "mood_tags": (memory.get("mood") or {}).get("tags", [])}
    if memory.get("original_title"):
        view["title"] = memory["original_title"]
    if include_words:
        for row in conn.execute(
            "SELECT word_id, speaker, text, source_ref, source_binding_version "
            "FROM memory_our_words WHERE memory_id=? ORDER BY ordinal, word_id", (memory_id,)
        ):
            view["our_words"].append({"speaker": row["speaker"], "text": row["text"]})
            ranges.extend(word_ranges(conn, f"our_word:{row['word_id']}", version,
                                      row["source_binding_version"], row["text"], row["text"],
                                      row["source_ref"], row["speaker"]))
    return {"matched_memory": view, "coverage_ranges": ranges}


def words_facts(entry: dict) -> dict:
    """words 证据的确定性事实面（service/judge 共用）：说话人来自
    our_words 正式字段（不猜）；证据等级 word_verbatim/word_unverified。"""
    ev = entry.get("evidence") or []
    kinds = {(x.get("evidence_kind") or x.get("kind"))
             for x in ev if isinstance(x, dict)}
    return {
        "time": {"status": "not_required", "required": False},
        "participants": {"status": "not_required", "required": False},
        "evidence": {"status": "pass"
                     if "word_verbatim" in kinds else "unknown"},
    }


# ======================================================================
# 原文补查（SOL_RECALL_REFACTOR v5 续）：words 真实零结果/无来源绑定时，
# 按同一目的走原文专项。复用 round2 的 raw_deep_search 检索器（同一
# FTS/约束/证据口径）；不伪造 round2 session 回执——surface 侧以自身的
# deadline/池上限/每日预算为界，覆盖状态如实记录（docs/02 §4/§5）。
# ======================================================================

def raw_probe_allowed() -> tuple[bool, str]:
    """自动补查的来源访问前提（R3 裁定②）：与手动 round2 共用同一份
    raw_access 规则（原文开关 + 判断层 source_excerpt 外发许可）。
    未授权是真实阻断原因，不算空结果，也不触发扩大检索。"""
    from ..retrieval import raw_access
    if not config.RECALL_RAW_FALLBACK_ENABLED:
        return False, "raw_disabled"
    if not config.RECALL_RUNTIME_ENABLED:
        return False, "recall_runtime_disabled"
    from ..recall import judge_policy
    ok, basis = raw_access.judge_outbound_authorization(
        judge_policy.effective())
    if ok:
        return True, ""
    if basis == "unconfigured":
        return False, "judge_unconfigured"
    return False, "source_excerpt_not_granted"


def _source_candidate(ref: str, full_text: str, span: tuple[int, int], *,
                      speaker: str | None, date: str | None, hyp_id: str, tier: str,
                      evidence_text: str) -> dict:
    from ..retrieval import evidence as evidence_mod
    from ..retrieval.coverage import source_span
    lo, hi = span
    if lo or hi < len(full_text):
        prefix = "〔原文节选〕" + ("…" if lo else "")
        deliver_text = prefix + full_text[lo:hi] + ("…" if hi < len(full_text) else "")
    else:
        prefix = ""
        deliver_text = full_text
    candidate = {
        "kind": "source",
        "resource_ref": ref,
        "source_id": ref.split(":", 1)[1],
        "memory_id": None,
        "content_version": None,
        "memory_date": date,
        "date_confidence": None,
        "original_title": None,
        "event_text": deliver_text,
        "quote_text": deliver_text,
        **source_span(ref, full_text, lo, hi, len(prefix)),
        "body_hash": hashlib.sha256(full_text.encode("utf-8")).hexdigest(),
        "speaker": speaker,
        "source_ref": ref,
        "evidence": [evidence_mod.make_evidence(
            "raw_verbatim", "raw_messages", evidence_text, ref)],
        "rrf_score": 0.0,
        "hypotheses": [hyp_id],
        "tier_hits": [tier],
        "recall_hit": True,
        "strong_match": None,
    }
    candidate["facts"] = source_facts(candidate)
    return candidate


def raw_source_candidates(query: dict, hyp_id: str,
                          speaker: str | None = None,
                          limit: int = 8,
                          excluded_ids: list[str] | None = None) -> dict:
    """原文探查（有界一轮，不翻页不重试）：返回 kind=source 候选——
    无记忆桶，绝不伪造 event/memory 身份；speaker/时间/全文窗口保留。

    excluded_ids（RECALL_SOURCE_BOUNDARY 2026-11-01）：触发消息及其
    修订/回声按来源身份在候选生成处排除（SQL NOT IN，不占 top-k）。"""
    from ..recall import pipeline as _pl
    semantic = str(query.get("semantic") or "")
    keywords = [k for k in (query.get("keywords") or [])
                if isinstance(k, str) and k.strip()]
    terms = keywords or ([semantic] if semantic else [])
    if not terms:
        return {"hits": 0, "coverage": "not_requested", "candidates": []}
    blocked = sorted({x.split(":", 1)[1] if x.startswith("source_msg:") else x
                      for x in normalized_blocked_refs(excluded_ids)})
    plan = {
        "request_ref": f"surface-raw:{hyp_id}",
        "original_request": semantic or " ".join(keywords),
        "intent": "recall_words", "channels": ["words"],
        "lexical_terms": terms, "exact_phrases": [],
        "explicit_constraints": _quote_scope(query, speaker),
        "explicit_negative_constraints": {},
        "resolved_references": [], "inferred_hints": [],
        "alternate_queries": [], "unknowns": [],
        "temporal_axis": "event_time", "evidence_requirement": "any",
        "raw_fallback": "off",
        "excluded_source_ids": blocked,
    }
    out: list[dict] = []
    try:
        raw = _pl.raw_deep_search(None, plan, limit=limit, offset=0)
    except Exception:
        # 技术失败不是空结果（docs/02 §5）：如实记录，不触发更大兜底
        return {"hits": 0, "coverage": "provider_error", "candidates": []}
    from ..source.query import anchors_span
    for h in raw.get("hits") or []:
        excerpt = h.get("excerpt") or ""
        date = (h.get("occurred_at") or "")[:10] or None
        if not excerpt or not _quote_date_matches(query, date):
            continue
        full_text = h.get("text") or excerpt
        # R5（裁定 2026-11-03）：原文模式交付体=真实锚词命中处前后各
        # SURFACE_RAW_EXCERPT_RADIUS_CHARS 字符的节选，不再整条全文。
        # 正文永不截断造句；锚词全部定位失败 → 不凭空指定裁切中心，
        # 保持全文逐字，由既有体积门如实取舍。节选以"〔原文节选〕"
        # 前缀如实标识，窗口边缘用省略号保留消息边界。
        span = anchors_span(full_text, terms,
                            radius=config.SURFACE_RAW_EXCERPT_RADIUS_CHARS)
        out.append(_source_candidate(
            h["resource_ref"], full_text, span or (0, len(full_text)), speaker=h.get("speaker"),
            date=date, hyp_id=hyp_id, tier="raw_probe", evidence_text=excerpt))
    coverage = ("partial_topk_window" if raw.get("has_more")
                else "complete_within_scope")
    return {"hits": len(out), "coverage": coverage, "candidates": out}


def echo_derived_entry(conn, entry: dict, excluded_ids) -> bool:
    """event 桶候选的来源资格（T04）——G1-F05（裁定 2026-11-03）修正：
    旧实现查 entry.evidence 里的 source_msg: 证据，但真实 event 候选
    （attach_event_evidence）只带 memory: 身份证据——过滤从未真正生效。
    改按 memory_source_bindings 判定：绑定非空且**全部**范围两端都落在
    排除集内=本轮派生桶；证据语义不动（authored_event 不冒充原话）。
    与检索层 filter_excluded_derived 同一门（单一事实源）。"""
    from ..retrieval.candidate_service import filter_excluded_derived
    if not entry.get("memory_id"):
        return False
    kept = filter_excluded_derived(
        conn, [entry], {"excluded_source_ids": list(excluded_ids or [])})
    return not kept


def source_facts(entry: dict) -> dict:
    """source-only 证据的确定性事实面：raw_verbatim 证据等级。"""
    ev = entry.get("evidence") or []
    kinds = {(x.get("evidence_kind") or x.get("kind"))
             for x in ev if isinstance(x, dict)}
    return {
        "time": {"status": "not_required", "required": False},
        "participants": {"status": "not_required", "required": False},
        "evidence": {"status": "pass"
                     if "raw_verbatim" in kinds else "unknown"},
    }


def source_current_state(conn, source_id: str) -> dict | None:
    from ..source import query as source_query
    from ..errors import NotFound
    try:
        opened = source_query.current_context(source_id, context=0)
    except NotFound:
        return None
    row = opened["message"]
    return {"source_id": row["message_id"], "text": row["text"] or "",
            "speaker": row.get("speaker"),
            "occurred_date": row.get("occurred_date")}


def attach_source_window(conn, entries: list[dict],
                         before: int = 5, after: int = 5,
                         excluded_ids: list[str] | None = None,
                         include_context: bool = True, raw_query: dict | None = None) -> None:
    from ..recall import judge_policy
    from ..retrieval import raw_access
    from ..retrieval.coverage import source_span
    from ..source import query as source_query
    from ..errors import NotFound
    allowed, _ = raw_access.judge_outbound_authorization(judge_policy.effective())
    allowed = allowed and include_context and raw_access.raw_search_authorized()
    blocked = normalized_blocked_refs(excluded_ids)
    for index, entry in enumerate(entries):
        if entry.get("kind") not in ("words", "source") or not entry.get("source_ref"):
            continue
        # R5/R6（裁定 2026-11-03）：记忆与原文分开——**交付侧**由
        # service 序列化剥离原文窗（词条/原文均只投本体/节选）；此处
        # 构建的有界窗是**复核侧**事实：相邻纠正/撤回必须能参与 JEV
        # 核对（R3 裁定③语义保留），且 words/source 表示绑定同一来源
        # 时共享同一窗指纹（跨表示不重复送审）。
        entry["source_context_text"] = None
        try:
            opened = source_query.current_context(
                entry["source_ref"].split(":", 1)[1],
                context=max(before, after) if allowed else 0)
            center = opened["message"]
            full_text = center["text"]
            source_hash = hashlib.sha256(full_text.encode("utf-8")).hexdigest()
            entry["source_body_hash"] = source_hash
            if not allowed:
                entry["source_context_status"] = "blocked"
                continue
            # A saved fragment can locate its original message. Judge the authorized
            # source as its own candidate, with its real version, range and speaker.
            ref = f"source_msg:{center['message_id']}"
            if (raw_query and entry["kind"] == "words" and entry["body_hash"] != source_hash
                    and ref not in blocked
                    and len(full_text.encode("utf-8")) <= config.SURFACE_MAX_EVENT_BODY_BYTES
                    and _quote_date_matches(raw_query, center.get("occurred_date"))
                    and any(r["resource_ref"] == ref and r["content_version"] == source_hash
                            for r in entry.get("coverage_ranges") or [])):
                bound = _source_candidate(
                    ref, full_text, (0, len(full_text)), speaker=center.get("speaker"),
                    date=center.get("occurred_date"), hyp_id=entry["hypotheses"][0],
                    tier="bound_source", evidence_text=entry["quote_text"])
                bound.update(rrf_score=entry["rrf_score"], source_body_hash=source_hash)
                entries[index] = entry = bound
            # C2（RECALL_SOURCE_BOUNDARY）：展开窗跳过排除集中的消息
            # 位置——历史种子的前后文不再吸入当前回声；被跳过的只是
            # 排除集成员，旧候选自身语义与其真实邻句不动（T13）。
            def _keep(r: dict) -> bool:
                rid = r.get("message_id") or r.get("id")
                return not (rid and (rid in blocked
                                     or f"source_msg:{rid}" in blocked))
            prior = [r for r in opened["context_before"][-before:] if _keep(r)] if before else []
            later = [r for r in opened["context_after"][:after] if _keep(r)]
            rows = [*prior, opened["message"], *later]
            text = "\n".join(
                f"{r.get('speaker') or r.get('normalized_sender') or '?'}"
                f"({r.get('created_at') or ''})：{r.get('text') or ''}" for r in rows)
            entry["source_context_version"] = opened["context_version"]
            entry["source_context_status"] = "complete"
            if len(text.encode("utf-8")) > config.SURFACE_MAX_EVENT_BODY_BYTES:
                entry["source_context_status"] = "incomplete"
            else:
                entry["source_context_text"] = text
                neighbors = [*prior[-2:], *later[:2]]
                entry["source_context_parts"] = [
                    {"speaker": r.get("speaker") or r.get("normalized_sender") or "?",
                     "date": r.get("created_at") or "", "text": r["text"],
                     **source_span(f"source_msg:{r['message_id']}", r["text"], 0, len(r["text"]))}
                    for r in neighbors if r.get("text") and r["message_id"] != center["message_id"]]
        except NotFound:
            entry["source_context_status"] = "stale"


def source_evidence_current(entry: dict) -> bool:
    """使用前复核可变化的来源版本；不重新判断同一份证据。"""
    from ..source import query as source_query
    from ..errors import NotFound
    ref = entry.get("source_ref")
    if not ref:
        return True
    try:
        opened = source_query.current_context(ref.split(":", 1)[1])
    except NotFound:
        return False
    if entry.get("source_body_hash") != hashlib.sha256(
            opened["message"]["text"].encode("utf-8")).hexdigest():
        return False
    return (not entry.get("source_context_version")
            or entry["source_context_version"] == opened["context_version"])
