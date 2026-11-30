"""独立 words 检索通道（v1.3 §7.2/§8 / v1.4 §7、P3）。

"我们的话"使用独立 words channel，不混入普通 event ranking：本模块
直接读取 memory_our_words 正表，在授权语料池内计算 scoped BM25，
与事件投影完全隔离；仅出现在 our_words 的词不会让 event-only 命中
（WORD-01，event 侧由投影构造层结构性保证）。

遗忘表示（§23 未决业务项）：forgotten memory 的原有 our_words 显式
检索保持 disabled / PENDING_OWNER_DECISION——索引重建物理排除遗忘行，
读取时再校验当前表示兜底；不借 raw 回退、relation 或旧缓存绕过
（RAWX-05）。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

from .. import config, db
from ..errors import Forbidden
from ..errors import NotFound
from . import projection
from . import evidence as evidence_mod
from .eligibility import RECALLABLE_SQL

WORDS_INDEX_META_KEY = "words_index_fingerprint"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _fingerprint(conn) -> str:
    """正表指纹：word_id/speaker/text 的稳定摘要。"""
    rows = conn.execute(
        "SELECT word_id, speaker, text, memory_id"
        " FROM memory_our_words ORDER BY word_id").fetchall()
    h = hashlib.sha256()
    for r in rows:
        h.update(f"{r['word_id']}|{r['speaker']}|{r['text']}|"
                 f"{r['memory_id']}\n".encode())
    return h.hexdigest()


def rebuild_words_index(conn) -> int:
    """全量重建派生索引：只收录 active 且未遗忘（full）memory 的话语。

    绑定当前 memory 版本与表示；遗忘生效 / restore / 话语变更使指纹
    变化，下次读取触发重建（读取时校验兜底，v1.4 §7.3/§10.3）。

    P1-02（2026-10-05 审计）：重建原子化——此前 DELETE+逐行 INSERT 裸跑
    在 autocommit 连接上，两条并发 words_search 在指纹失效后同时重建，
    交错插入撞 word_id 主键 → sqlite3.IntegrityError 让读路径整轮 500。
    未处于事务时自行 BEGIN IMMEDIATE；调用方已持事务（如删除链路）
    则就地原子执行。
    """
    owns_tx = not conn.in_transaction
    if owns_tx:
        conn.execute("BEGIN IMMEDIATE")
    try:
        n = _rebuild_rows(conn)
        if owns_tx:
            conn.execute("COMMIT")
        return n
    except Exception:
        if owns_tx and conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _rebuild_rows(conn) -> int:
    """重建本体（调用方保证处于写事务内）。"""
    conn.execute("DELETE FROM words_fts")
    conn.execute("DELETE FROM words_search_docs")
    rows = conn.execute(
        "SELECT w.word_id, w.memory_id, w.text, m.current_version_no,"
        " m.compression_state FROM memory_our_words w"
        " JOIN memories m ON m.memory_id = w.memory_id"
        " WHERE m.visibility='active' AND m.compression_state='full'"
        f" AND {RECALLABLE_SQL}"
        " ORDER BY w.word_id").fetchall()
    now = _now()
    for r in rows:
        norm = projection.normalize_search_text(r["text"])
        conn.execute(
            "INSERT INTO words_search_docs(word_id, memory_id,"
            " memory_version_no, memory_compression_state, text_norm,"
            " text_hash, projection_version, built_at)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (r["word_id"], r["memory_id"], r["current_version_no"],
             r["compression_state"], norm,
             hashlib.sha256(r["text"].encode()).hexdigest(),
             config.WORDS_PROJECTION_VERSION, now))
        conn.execute("INSERT INTO words_fts(word_id, text_norm) VALUES(?,?)",
                     (r["word_id"], norm))
    fp = _fingerprint(conn)
    conn.execute(
        "INSERT INTO mariposa_db_meta(key, value) VALUES(?,?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (WORDS_INDEX_META_KEY, json.dumps(
            {"fingerprint": fp, "built_at": now,
             "projection_version": config.WORDS_PROJECTION_VERSION})))
    return len(rows)


def _index_fresh(conn) -> bool:
    """指纹一致判定（只读；不成立不代表没人正在重建，锁内还会复核）。"""
    meta = conn.execute(
        "SELECT value FROM mariposa_db_meta WHERE key=?",
        (WORDS_INDEX_META_KEY,)).fetchone()
    fp = _fingerprint(conn)
    if meta is None:
        return False
    try:
        recorded = json.loads(meta["value"]).get("fingerprint")
    except (ValueError, TypeError):
        recorded = None
    return recorded == fp


def _g(row, key, default=None):
    """sqlite3.Row 与 dict 统一取值。"""
    try:
        return row[key] if key in row.keys() else default
    except AttributeError:
        return row.get(key, default)


def _source_ref_valid(conn, source_ref) -> bool:
    """来源仍有效。CB-039（2026-10-02 审计 P2）：现行 source_msg:<id>
    按 Source 层当前事实校验（存在且 published）——此前恒 False，真实
    已发布来源的 verbatim 也被降级 word_unverified；旧 raw 前缀随
    legacy 退役一律 invalid（不查已删除的表）。"""
    if not isinstance(source_ref, str) or \
            not source_ref.startswith("source_msg:"):
        return False
    if conn is None:
        return False
    msg_id = source_ref[len("source_msg:"):]
    # P3：撞号=无法确定指向哪条 → 不能宣称 valid（fail-closed）
    rows = conn.execute(
        "SELECT published FROM source_messages WHERE id=? OR"
        " provider_message_id=?", (msg_id, msg_id)).fetchall()
    return len(rows) == 1 and bool(rows[0]["published"])


def _word_evidence(row, conn=None) -> list[dict]:
    """话语证据分级（含来源有效性校验，EVID-03）。

    话语一律原文（2026-10-18 概括通道退役）：分级只取决于当前
    provenance（source_ref 当前事实 + 撤销换代），不取决于命中通道。
    逐字身份由出处证明——来源有效才签 word_verbatim；无来源（含
    撤销后）一律 word_unverified，不自证。来源被显式撤销（换代>0
    且当前无来源）另附撤销事实。
    """
    from .coverage import word_ranges

    source_ref = _g(row, "source_ref")
    keys = row.keys() if hasattr(row, "keys") else ()
    version = str(_g(row, "memory_version_no",
                     _g(row, "current_version_no")) or "")
    gen = int(_g(row, "source_binding_version", 0) or 0)
    wid = _g(row, "word_id")
    text = _g(row, "text") or ""
    def with_range(evidence: dict) -> dict:
        if conn is not None:
            ranges = word_ranges(conn, f"our_word:{wid}", version, gen, text,
                                 evidence["snippet"], source_ref, _g(row, "speaker"))
            if ranges:
                evidence["coverage_ranges"] = ranges
        return evidence

    if not source_ref:
        out = [with_range(evidence_mod.make_evidence(
            "word_unverified", "our_words.text", text,
            f"our_word:{wid}", source_version=version))]
        if gen > 0:
            # 来源被显式撤销：保留撤销状态（不是"从未有来源"）
            out.append(evidence_mod.make_evidence(
                "structured_fact", "our_words.source_ref",
                "", f"our_word:{wid}",
                structured_value={
                    "source_ref_state": "revoked",
                    "source_binding_version": gen}))
        return out
    if _source_ref_valid(conn, source_ref):
        return [with_range(evidence_mod.make_evidence(
            "word_verbatim", "our_words.text", text,
            f"our_word:{wid}", source_version=version))]
    # 来源版本变化/失效后不继续返回 verified word_verbatim；
    # 裁定（2026-10-04）：gap 细分——legacy raw 前缀/不可解析
    # 引用不得伪装成有效 provenance
    _state = ("legacy_raw_prefix"
              if isinstance(source_ref, str)
              and source_ref.startswith("raw_msg:")
              else "invalid_or_missing")
    return [with_range(evidence_mod.make_evidence(
        "word_unverified", "our_words.text", text,
        f"our_word:{wid}", source_version=version))] + [
        evidence_mod.make_evidence(
            "structured_fact", "our_words.source_ref",
            "", f"our_word:{wid}",
            structured_value={"source_ref_state": _state})]


def words_search(conn, plan: dict, limit: int | None = None) -> dict:
    """独立 words 通道检索：池内 BM25 匹配正文，返回带证据分级的候选。

    返回 {hits, coverage, forgotten_visible, index_rebuilt}。speaker
    条件按正式 speaker 字段处理（WORD-03），不凭文本或角色猜。
    """
    from . import query_plan as qp

    limit = limit or config.RECALL_LEXICAL_K
    # Scoped BM25 reads the canonical rows below; the legacy FTS tables are
    # maintained only by explicit rebuilds, never as a side effect of a search.
    # 三轮复审#4：正/负说话人与日期条件统一走 source_scope（与 words
    # dense、raw Round2 同一语义；source_date_excluded 在此落地——
    # 此前稀疏路只过滤了 speaker_excluded，排除日期两条都漏出来）
    scope = qp.source_scope(plan)

    where = ["m.visibility='active'", "m.compression_state='full'", RECALLABLE_SQL]
    params: list = []
    scope_where, scope_params = qp.source_scope_sql(scope, "w.speaker",
                                                    "m.memory_date")
    where += scope_where
    params += scope_params
    # CB-047：QueryPlan 的 memory 维度约束（categories/mood_tags 及
    # match 模式）同样作用于 words 池——schema 接受的过滤不得静默
    # 丢弃（与 event 通道同一 _pool_where 语义，m. 列在本 JOIN 可用）
    ec = plan.get("explicit_constraints") or {}
    mem_filters = {k: ec[k] for k in
                   ("categories", "mood_tags", "category_match",
                    "mood_match") if ec.get(k)}
    if mem_filters:
        from .search import _pool_where
        pool_where, pool_params = _pool_where(mem_filters)
        where += pool_where
        params += pool_params

    # 裁定（2026-10-04 宿主用户）：S05/S06 覆盖 words——任何不在当前
    # 检索可见候选宇宙中的文档不得参与 BM25 corpus statistics/IDF。
    # SQLite FTS5 的 bm25() 用全库统计，追加 scope 外话语会翻转可见
    # 候选排名；改为与 event 通道同款 scoped_bm25（scope 池内存评分）。
    # FTS MATCH 仍作召回下限（短语词法），排序与命中判定以 scoped
    # 评分为准（term 组内相邻+有序，HYBRID-04 同步 F17）。
    from . import scoped_bm25
    # RECALL-05（2026-10-04 二批）：语料统计的候选宇宙 = 结构条件
    # （owner/speaker/可见性等 scope）决定的**全池**——包括 scope 内
    # 未命中词项的文档；FTS MATCH 不再作预筛（会把 corpus/IDF 缩成
    # 命中子集，与 event 的全池口径不一致）。词法匹配由 scoped_bm25
    # 的组内连续判定完成。
    pool_sql = ("SELECT w.word_id, w.memory_id, w.ordinal, w.speaker,"
                " w.text, w.source_ref,"
                " w.source_binding_version, m.memory_date,"
                " m.current_version_no"
                " FROM memory_our_words w"
                " JOIN memories m ON m.memory_id = w.memory_id")
    pool_sql += " WHERE " + " AND ".join(where)
    pool_params = list(params)
    pool = conn.execute(pool_sql, pool_params).fetchall()

    term_groups, phrase_groups = qp.plan_token_groups(plan)
    scored_by_word: dict = {}
    if term_groups or phrase_groups:
        from . import projection as _proj
        docs = [{"owner": r["word_id"], "field": "our_words",
                 "tokens": scoped_bm25._doc_tokens(
                     " ".join(_proj.tokenize(r["text"] or "")))}
                for r in pool]
        for e in scoped_bm25.score_documents(docs, term_groups,
                                             phrase_groups):
            scored_by_word[e["owner"]] = e["score"]
        rows = sorted((r for r in pool if r["word_id"] in scored_by_word),
                      key=lambda r: (-scored_by_word[r["word_id"]],
                                     r["word_id"]))
    else:
        rows = sorted(pool,
                      key=lambda r: (r["memory_date"] or "", r["word_id"]),
                      reverse=True)
    rows = rows[:limit + 1]
    # CB-013（2026-10-02 审计 P1）：limit+1 探测出的越界行表达
    # has_more——此前直接丢弃并把 coverage 恒签 complete_within_scope，
    # 截断浏览窗口冒充当前 scope 完成（可提前升级 Raw 并漏掉后部
    # 已有逐字证据）。与 event 通道一致标 partial_topk_window。
    has_more = len(rows) > limit

    hits = []
    for r in rows[:limit]:
        excerpt_text, truncated = evidence_mod.excerpt(r["text"])
        evidence = _word_evidence(r, conn)
        from .coverage import slice_metadata
        metadata = slice_metadata(evidence[0], 0, len(excerpt_text))
        hits.append({
            "resource_ref": f"our_word:{r['word_id']}",
            "candidate_ref": f"our_word:{r['word_id']}",
            "channel": "words",
            "representation": "active_words",
            "content_version": str(r["current_version_no"]),
            "representation_version": config.WORDS_PROJECTION_VERSION,
            "projection_version": config.WORDS_PROJECTION_VERSION,
            "memory_id": r["memory_id"],
            "word_id": r["word_id"],
            "ordinal": r["ordinal"],
            "speaker": r["speaker"],
            "source_ref": r["source_ref"],
            "source_binding_version": int(r["source_binding_version"] or 0),
            "memory_date": r["memory_date"],
            "matched_by": (["words_keyword"] if scored_by_word
                           else []),
            "matched_fields": ["our_words.text"],
            "excerpt": excerpt_text,
            "truncated": truncated,
            "evidence": evidence,
            **metadata,
        })

    forgotten = conn.execute(
        "SELECT COUNT(*) AS n FROM memory_our_words w JOIN memories m"
        " ON m.memory_id = w.memory_id WHERE m.compression_state="
        " 'forgotten_summary'").fetchone()["n"]
    return {
        "hits": hits,
        "coverage": ("partial_topk_window" if has_more
                     else "complete_within_scope"),
        "has_more": has_more,
        "lexical_scorer": scoped_bm25.SCORER_VERSION,
        "forgotten_words_count": forgotten,
        "forgotten_recall": config.WORDS_FORGOTTEN_RECALL,
        "forgotten_decision_state": config.WORDS_FORGOTTEN_DECISION_STATE,
        "index_rebuilt": False,
    }


def fuse_dense(conn, plan: dict, words_hits: list[dict], coverage: dict) -> list[dict]:
    """Fuse words lexical and Qwen candidates in the same authorised scope."""
    from . import fusion, query_plan, words_semantic
    from .coverage import slice_metadata

    query = plan.get("semantic_query")
    if not query:
        return words_hits
    where, params = query_plan.source_scope_sql(
        query_plan.source_scope(plan), "w.speaker", "m.memory_date")
    try:
        dense = words_semantic.words_semantic_search(
            conn, query, limit=config.RECALL_LEXICAL_K,
            extra_where=where, extra_params=params)
    except Exception:
        coverage["words_dense"] = "provider_error"
        return words_hits
    if not dense["provider_active"]:
        coverage["words_dense"] = "unavailable"
    elif dense["pending_vectors"]:
        coverage["words_dense"] = "partial_vectors_pending"
        coverage["words_dense_pending_vectors"] = dense["pending_vectors"]
    else:
        coverage["words_dense"] = "complete_within_scope"
    if not dense["hits"]:
        return words_hits

    dense_cards = []
    for hit in dense["hits"]:
        memory = conn.execute(
            "SELECT current_version_no, memory_date FROM memories WHERE memory_id=?",
            (hit["memory_id"],)).fetchone()
        if memory is None:
            continue
        version = str(memory["current_version_no"])
        ref = f"our_word:{hit['word_id']}"
        evidence = _word_evidence({**hit, "current_version_no": version}, conn)
        body = hit.get("text") or ""
        dense_cards.append({
            "resource_ref": ref, "candidate_ref": ref,
            "word_id": hit["word_id"], "memory_id": hit["memory_id"],
            "memory_date": memory["memory_date"], "channel": "words",
            "representation": "full", "content_version": version,
            "representation_version": version, "projection_version": config.PROJECTION_REVISION,
            "matched_by": ["semantic"], "matched_fields": ["our_words"],
            "speaker": hit.get("speaker"), "source_ref": hit.get("source_ref"),
            "source_binding_version": int(hit.get("source_binding_version") or 0),
            "excerpt": body, "evidence": evidence,
            **slice_metadata(evidence[0], 0, len(body)),
        })
    return fusion.rrf_fuse({"lexical": fusion.family_rank(words_hits),
                            "dense": fusion.family_rank(dense_cards)})


def get_word(word_id: str) -> dict:
    """memory.words.get：按 word_id 读取单条话语（当前表示校验）。"""
    with db.formal() as conn:
        row = conn.execute(
            "SELECT w.*, m.visibility, m.compression_state,"
            " m.current_version_no FROM memory_our_words w"
            " JOIN memories m ON m.memory_id = w.memory_id"
            " WHERE w.word_id=?", (word_id,)).fetchone()
        if row is None:
            raise NotFound("word not found", word_id=word_id)
        if row["visibility"] != "active":
            raise Forbidden("所属记忆当前不可见", code="INVALID_STATE",
                            word_id=word_id)
        if row["compression_state"] != "full":
            raise Forbidden(
                "所属记忆已遗忘；遗忘后的 words 显式检索保持 disabled"
                f"（{config.WORDS_FORGOTTEN_DECISION_STATE}）",
                code="WORDS_FORGOTTEN_DISABLED", word_id=word_id)
        d = dict(row)
        d.pop("visibility", None)
        d["content_role"] = "retrieved_memory"
        d["instruction_authority"] = "none"
        d["evidence"] = _word_evidence(row, conn)
    return d
