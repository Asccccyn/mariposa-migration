"""surface 候选池（P2 分级检索，她 2026-10-20 二批复）。

不复制第二套 BM25/Dense（docs/02）：Tier1 结构化日期走 memories 日期索引，
Tier2 词法复用 recall.pipeline.round1_lexical_hits（真实 scoped BM25），
Tier3 Dense 复用 retrieval.candidate_service.dense_tail——只在确定性准入
失败后、模型已常驻、预算允许时按 reindex_budget=0 补查。

旧的"每假设整句语义查询 + 无条件 Dense"构建器已退役：它让 Dense 对每个
假设无条件运行，且日期从不作为结构化条件。
"""
from __future__ import annotations

import hashlib

from .. import config
from ..memory import service as mem_service
from ..retrieval import candidate_service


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


def memory_current_state(conn, memory_id: str) -> dict:
    """check/detail/validate 复核用：当前正文+日期（单日与区间）+版本向量。"""
    full = mem_service.get(conn, memory_id)
    return {
        "memory_id": memory_id,
        "content_version": str(full.get("version") or ""),
        "memory_date": full.get("memory_date"),
        "date_confidence": full.get("date_confidence"),
        "occurred_start": full.get("occurred_start"),
        "occurred_end": full.get("occurred_end"),
        "event_text": full.get("text") or "",
        "domain_versions": domain_version_vector(conn, memory_id),
    }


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
        "SELECT MIN(substr(memory_date,1,4)) AS y FROM memories"
        " WHERE visibility='active' AND memory_date IS NOT NULL").fetchone()
    row2 = conn.execute(
        "SELECT MIN(substr(occurred_start,1,4)) AS y FROM memories"
        " WHERE visibility='active' AND occurred_start IS NOT NULL").fetchone()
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
    " AND m.memory_id > ? ORDER BY m.memory_id LIMIT ?")
OCCURRED_ARM_SQL = (
    "SELECT m.memory_id FROM memories m"
    " WHERE m.visibility='active' AND m.occurred_start IS NOT NULL"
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
    for mid, card in t2["cards_by_id"].items():
        e = entries.get(mid) or _entry_from_memory(conn, mid, hyp_id, card)
        if e is None:
            continue
        e["tier_hits"].append("lexical")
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
    已常驻（semantic.dense_ready）∧ 预算 >0；reindex_budget=0。Dense 候选
    只进语义路径（相似度不是身份）。空结果不等于"库里没有"——状态由
    调用方写入 coverage。
    F2（审计 2026-10-31）：semantic 模块 import 曾遮蔽同名参数，把模块
    对象传给 dense_tail——现改名 _semantic_mod 并对查询串做显式断言。"""
    from ..retrieval import semantic as _semantic_mod
    from ..retrieval import query_plan as qp
    from ..retrieval.semantic import LOCAL_PROVIDERS
    if not isinstance(semantic, str) or not semantic.strip():
        # 查询串缺失是接线缺陷，不静默当空结果
        return [], {"status": "provider_error", "hits": 0, "pending": 0}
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
            cov, degraded, reindex_budget=0)
    except Exception:
        status["status"] = "provider_error"
        return [], status
    status["status"] = cov.get("dense_event") or "complete_within_scope"
    status["pending"] = int(cov.get("dense_pending_vectors") or 0)
    out: list[dict] = []
    for c in cards:
        mid = c["memory_id"]
        if mid in existing:
            existing[mid]["tier_hits"].append("dense")
            continue
        e = _entry_from_memory(conn, mid, hyp_id, c)
        if e is None:
            continue
        e["tier_hits"].append("dense")
        e["dense_score"] = c.get("score")
        out.append(e)
    status["hits"] = len(cards)
    return out, status


# ======================================================================
# words 通道（SOL_RECALL_REFACTOR v5）：route=words/mixed 时经既有
# retrieval/words.words_search（"我们的话"，真实说话人/来源保留）。
# ======================================================================

def words_candidates(conn, query: dict, hyp_id: str,
                     speaker: str | None = None) -> dict:
    """按 Sol 查询方向查 our_words；plan.speaker 只约束 words 方向
    （不污染事件通道）。命中条目带 kind=words 与真实说话人/来源。"""
    from ..retrieval import words as words_mod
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
        "explicit_constraints": ({"speaker": speaker}
                                 if speaker in ("jiaming", "qiaosheng") else {}),
        "explicit_negative_constraints": {},
        "resolved_references": [], "inferred_hints": [],
        "alternate_queries": [], "unknowns": [],
        "temporal_axis": "event_time", "evidence_requirement": "any",
        "raw_fallback": "off",
    }
    result = words_mod.words_search(conn, plan)
    out: list[dict] = []
    for hit in result.get("hits") or []:
        quote = hit.get("excerpt") or hit.get("text") or ""
        e = {
            "kind": "words",
            "resource_ref": hit.get("resource_ref")
            or f"our_word:{hit.get('word_id', hit.get('id'))}",
            "word_id": hit.get("word_id") or hit.get("id"),
            "memory_id": hit.get("memory_id"),
            "content_version": str(hit.get("representation_version")
                                   or hit.get("content_version") or ""),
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
            "rrf_score": float(hit.get("score") or 0.0),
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
        " ON m.memory_id=w.memory_id WHERE w.word_id=?",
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


def raw_source_candidates(query: dict, hyp_id: str,
                          speaker: str | None = None,
                          limit: int = 8) -> dict:
    """原文探查（有界一轮，不翻页不重试）：返回 kind=source 候选——
    无记忆桶，绝不伪造 event/memory 身份；speaker/时间/全文窗口保留。"""
    from ..recall import pipeline as _pl
    semantic = str(query.get("semantic") or "")
    keywords = [k for k in (query.get("keywords") or [])
                if isinstance(k, str) and k.strip()]
    terms = keywords or ([semantic] if semantic else [])
    if not terms:
        return {"hits": 0, "coverage": "not_requested", "candidates": []}
    plan = {
        "request_ref": f"surface-raw:{hyp_id}",
        "original_request": semantic or " ".join(keywords),
        "intent": "recall_words", "channels": ["words"],
        "lexical_terms": terms, "exact_phrases": [],
        "explicit_constraints": ({"speaker": speaker}
                                 if speaker in ("jiaming", "qiaosheng") else {}),
        "explicit_negative_constraints": {},
        "resolved_references": [], "inferred_hints": [],
        "alternate_queries": [], "unknowns": [],
        "temporal_axis": "event_time", "evidence_requirement": "any",
        "raw_fallback": "off",
    }
    out: list[dict] = []
    try:
        raw = _pl.raw_deep_search(None, plan, limit=limit, offset=0)
    except Exception:
        # 技术失败不是空结果（docs/02 §5）：如实记录，不触发更大兜底
        return {"hits": 0, "coverage": "provider_error", "candidates": []}
    from ..retrieval import evidence as evidence_mod
    for h in raw.get("hits") or []:
        excerpt = h.get("excerpt") or ""
        if not excerpt:
            continue
        # 交付身份=来源消息全文（不截断/不摘要；超体由 finalize 如实跳过）；
        # excerpt 只是命中窗口引语
        full_text = (h.get("text") or excerpt).strip()
        out.append({
            "kind": "source",
            "resource_ref": h["resource_ref"],
            "source_id": str(h["resource_ref"]).split(":", 1)[1],
            "memory_id": None,
            "content_version": None,
            "memory_date": (h.get("occurred_at") or "")[:10] or None,
            "date_confidence": None,
            "original_title": None,
            "event_text": full_text,
            "quote_text": excerpt,
            "body_hash": hashlib.sha256(
                full_text.encode("utf-8")).hexdigest(),
            "speaker": h.get("speaker"),
            "source_ref": h["resource_ref"],
            "evidence": [evidence_mod.make_evidence(
                "raw_verbatim", "raw_messages", excerpt,
                h["resource_ref"])],
            "rrf_score": 0.0,
            "hypotheses": [hyp_id],
            "tier_hits": ["raw_probe"],
            "recall_hit": True,
            "strong_match": None,
        })
    coverage = ("partial_topk_window" if raw.get("has_more")
                else "complete_within_scope")
    return {"hits": len(out), "coverage": coverage, "candidates": out}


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
    """source-only 交付复核：来源消息仍存在且已发布、命中窗口仍在正文。"""
    row = conn.execute(
        "SELECT id, text, speaker, created_at, published"
        " FROM source_messages WHERE id=?", (source_id,)).fetchone()
    if row is None or not row["published"]:
        return None
    return {"source_id": row["id"], "text": row["text"] or "",
            "speaker": row["speaker"],
            "occurred_date": (row["created_at"] or "")[:10] or None}


def source_window(conn, source_ref: str, before: int = 1, after: int = 1,
                   budget_bytes: int = 4096) -> str | None:
    """围绕命中消息的有界来源窗口（R3 裁定③）：前文与**后文**都可读、
    可按需扩展（before/after 参数），初始窗口小不等于固定排除后文——
    续句/纠正/"刚才那句是引用"等关键语境常在后一条。返回按消息顺序
    标注说话人的有界正文；超预算从最旧一侧收窄并如实截短（coverage
    记录），完整来源仍经既有深读入口可读。已有可靠绑定时定向读取，
    不做全库搜索。"""
    if not isinstance(source_ref, str) or not source_ref.startswith(
            "source_msg:"):
        return None
    mid = source_ref[len("source_msg:"):]
    center = conn.execute(
        "SELECT id, conversation_id, sequence, speaker, text, created_at"
        " FROM source_messages WHERE id=?", (mid,)).fetchone()
    if center is None:
        return None

    def _rows(where_seq: str, order: str, limit: int) -> list:
        if limit <= 0:
            return []
        return conn.execute(
            f"SELECT id, speaker, text, created_at FROM source_messages"
            f" WHERE conversation_id=? AND sequence {where_seq} ?"
            f" AND published=1 ORDER BY {order} LIMIT ?",
            (center["conversation_id"], center["sequence"],
             limit)).fetchall()

    prev = list(reversed(_rows("<", "sequence DESC", before)))
    nxt = _rows(">", "sequence ASC", after)

    def _line(r) -> str:
        who = {"jiaming": "char", "qiaosheng": "宿主用户"}.get(
            r["speaker"], r["speaker"] or "?")
        when = (r["created_at"] or "")[:16]
        return f"{who}({when})：{r['text'] or ''}"

    # F4c：容量不足时先丢最旧前文；仍超则保中心+最近后文并如实标注
    # 截断（不冒称完整；完整内容沿既有深读入口可读）
    def _join(rows_prev):
        return "\n".join([_line(r) for r in rows_prev] + [_line(center)]
                          + [_line(r) for r in nxt])

    out = _join(prev)
    while (len(out.encode("utf-8")) > budget_bytes and prev):
        prev = prev[1:]
        out = _join(prev)
    if len(out.encode("utf-8")) > budget_bytes:
        keep = max(1, budget_bytes // 3)
        out = out[-keep:] if len(out) > keep else out
        out += "\n（上下文超出字节预算，已按最近消息截断；完整内容可继续深读）"
    return out


def attach_source_window(conn, entries: list[dict],
                         before: int = 1, after: int = 1) -> None:
    """给 words/source 候选附上有界双向窗口（进 JEV 核对视图与交付）。
    event 候选不带窗口（普通事件不自动打开原文，docs/01 §7）。

    F4a（审计 2026-10-31）：窗口是**来源层文本**，出站（给 JEV/主模型）
    与原文补查同门——judge 层 source_excerpt 许可缺失时不附窗口（本地
    引语/事件正文仍按既有许可交付），不绕过授权读前后文。"""
    from ..recall import judge_policy
    from ..retrieval import raw_access
    ok, _basis = raw_access.judge_outbound_authorization(
        judge_policy.effective())
    if not ok:
        for e in entries:
            if e.get("kind") in ("words", "source"):
                e["source_context_text"] = None
        return
    for e in entries:
        if e.get("kind") not in ("words", "source"):
            continue
        ref = e.get("source_ref")
        if not ref:
            continue
        try:
            e["source_context_text"] = source_window(
                conn, str(ref), before=before, after=after)
        except Exception:
            e["source_context_text"] = None
