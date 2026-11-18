"""候选生成共享层（EST_MARIPOSA_AUTO_SURFACING_V1 · WP2 提取）。

2026-10-19 前这三段逻辑是 recall/service 的私有函数；自动浮现需要
复用**交付截断之前**的候选生成接缝（本包 README 五条红线之二），
逐字搬移到本模块，recall/service 以同名导入回接（service 模块级
名字保留——测试对 svc._event_candidates 打补丁仍生效）。

行为等价性约束：主动 recall 主线调用结果必须与提取前一致（既有
recall 测试全集即黄金用例）；本模块不引入 surface 专用行为。
"""
from __future__ import annotations

from .. import config
from . import evidence as evidence_mod
from . import query_plan as qp
from . import semantic


def filter_excluded_derived(conn, hits: list, plan: dict) -> list:
    """G1-F04（裁定 2026-11-03）：来源资格排除的通道级统一执行。

    plan.excluded_source_ids 里的当前请求/回声来源（sm id）：
    - words 类命中（带 source_ref）：绑定直接落在排除集内 → 派生引语，
      不进池不占配额；
    - event/桶级命中（带 memory_id）：非撤销绑定**全部**两端都落在
      排除集内 → 本轮派生桶；旧绑定/无绑定保留（缺字段不全局禁用）。
    与 pipeline 词法路（T04）同一语义，抽出共享——event Dense 与
    words 词法/Dense 不再各漏一套。"""
    excluded = {x.split(":", 1)[1] if x.startswith("source_msg:") else x
                for x in (plan.get("excluded_source_ids") or [])
                if isinstance(x, str)}
    excluded = {x for x in excluded if x.startswith("sm_")}
    if not excluded or not hits:
        return hits
    mem_ids = sorted({h["memory_id"] for h in hits if h.get("memory_id")})
    bind_rows: dict[str, list] = {}
    if mem_ids:
        marks = ",".join("?" * len(mem_ids))
        for r in conn.execute(
                "SELECT memory_id, start_message_id, end_message_id"
                " FROM memory_source_bindings"
                " WHERE bind_confidence != 'revoked'"
                f" AND memory_id IN ({marks})", mem_ids):
            bind_rows.setdefault(r["memory_id"], []).append(r)
    out = []
    for h in hits:
        src = h.get("source_ref")
        if isinstance(src, str) and src:
            sid = src.split(":", 1)[1] if src.startswith(
                "source_msg:") else src
            if sid in excluded:
                continue
        mem = h.get("memory_id")
        if mem and bind_rows.get(mem) and all(
                r["start_message_id"] in excluded
                and r["end_message_id"] in excluded
                for r in bind_rows[mem]):
            continue
        out.append(h)
    return out


def event_candidates(conn, plan: dict, rejected: set[str],
                     coverage: dict, degraded: list[str]) -> list[dict]:
    """event 通道：结构化过滤前置的作用域内词法检索 + scoped 向量。

    词频统计只来自过滤后的池（HYBRID-06：加入无权语料不改变本 scope
    可见排名/计数，不只是结果最后被过滤）。dense 用同一 where 前置到
    评分与 Top-K 之前（HYBRID-01）；provider 未配置显式 unavailable，
    不伪造语义分（HYBRID-07）。
    """
    base_where, base_params, _, _ = qp.AllowedScope.for_plan(plan)
    lex_where = list(base_where)
    lex_params = list(base_params)
    if rejected:
        ids = [r[len("memory:"):] for r in rejected
               if r.startswith("memory:")]
        if ids:
            marks = ",".join("?" * len(ids))
            lex_where.append(f"m.memory_id NOT IN ({marks})")
            lex_params += ids

    terms, phrases = qp.plan_token_groups(plan)
    lexical_rows: list = []
    if terms or phrases:
        # v1.7 主线接线（A04）：阶段过滤 + 分字段索引替代整桶投影检索
        from ..recall import pipeline as _pl
        stage_hits = _pl.round1_lexical_hits(conn, plan, rejected, coverage)
        return stage_hits + dense_tail(conn, plan, terms, phrases,
                                       base_where, base_params, rejected,
                                       coverage, degraded)
    else:
        # 空 query = 浏览该池（HYBRID-09）：不构造随机/空语义向量
        lexical_rows = conn.execute(
            "SELECT m.memory_id, m.memory_date, m.compression_state,"
            " m.current_version_no, rd.projection_kind, rd.search_text,"
            " rd.whitelist_body FROM memories m"
            " JOIN retrieval_documents rd ON rd.memory_id = m.memory_id"
            f" WHERE {' AND '.join(lex_where)}"
            " ORDER BY m.memory_date DESC, m.memory_id DESC LIMIT ?",
            lex_params + [config.RECALL_LEXICAL_K]).fetchall()
        # 全量审计 P1-01/ROUND2-03：browse 只看 latest-K 窗口，不是
        # 完整 scope——不得签 complete（否则可冒充"完整搜过没有候选"
        # 给 Round2 背书）
        coverage["event"] = "partial_topk_window"

    lexical_hits = []
    for r in lexical_rows:
        ref = f"memory:{r['memory_id']}"
        if ref in rejected:
            continue
        lexical_hits.append({
            "resource_ref": ref, "candidate_ref": ref,
            "memory_id": r["memory_id"], "channel": "event",
            "representation": r["projection_kind"],
            "content_version": str(r["current_version_no"]),
            "representation_version": str(r["current_version_no"]),
            "projection_version": config.PROJECTION_REVISION,
            "memory_date": r["memory_date"],
            "matched_by": (["summary_keyword"]
                           if r["compression_state"] == "forgotten_summary"
                           else ["keyword"]),
            "matched_fields": ["event_text"],
            "_row": dict(r),
        })

    dense = dense_tail(conn, plan, terms, phrases, base_where,
                       base_params, rejected, coverage, degraded)
    return lexical_hits + dense


def dense_tail(conn, plan, terms, phrases, base_where, base_params,
               rejected, coverage, degraded) -> list[dict]:
    """dense 路独立函数（v1.7 接线后与阶段词法路并列）。

    S04/WP03：dense 不以词法命中为前提——纯 semantic_query 也可运行
    （query-only 语义检索）。"""
    dense_hits: list[dict] = []
    if plan.get("semantic_query"):
        from ..retrieval.semantic import LOCAL_PROVIDERS
        if config.SEMANTIC_PROVIDER in LOCAL_PROVIDERS:
            sem_raw = semantic.semantic_search(
                conn, plan["semantic_query"], config.RECALL_DENSE_K,
                extra_where=base_where, extra_params=base_params)
            pending = 0
            sem = []
            for entry in sem_raw:
                if isinstance(entry, dict) and "__pending_vectors__" in entry:
                    pending = entry["__pending_vectors__"]
                    continue
                sem.append(entry)
            coverage["dense_event"] = (
                "partial_vectors_pending" if pending
                else "complete_within_scope")
            if pending:
                coverage["dense_pending_vectors"] = pending
            for s in sem:
                ref = f"memory:{s['memory_id']}"
                if ref in rejected:
                    continue
                # P1-02：dense 卡携带真实版本与 v1.7 字段身份——
                # matched_fields=event_text（三阶段全部允许），
                # replay guard / receipt 重校验不再误杀 dense 卡
                dense_hits.append({
                    "resource_ref": ref, "candidate_ref": ref,
                    "memory_id": s["memory_id"], "channel": "event",
                    "representation": s.get("projection_kind", "full"),
                    "content_version": s.get("content_version"),
                    "representation_version": s.get("content_version"),
                    "projection_version": config.PROJECTION_REVISION,
                    "matched_by": ["semantic"],
                    "matched_fields": ["event_text"],
                    "score": s.get("score"),
                    # 事件正文证据由 attach_event_evidence 按此生成
                    "_row": {"whitelist_body": s.get("whitelist_body"),
                             "compression_state": "full"},
                })
            # 闭环复审 P2-8：pending 时不覆盖回 complete（上方的
            # partial_vectors_pending 必须存活到出口）
            coverage["dense_event"] = coverage.get(
                "dense_event", "complete_within_scope")
        else:
            # provider 未配置：显式 unavailable，不因空结果谎报完整（HYBRID-07）
            coverage["dense_event"] = "unavailable"
            degraded.append("semantic_unavailable")
    else:
        # S04：browse/词法回退场景（无显式 semantic_query）不构造
        # 向量也不报降级——not_requested 的判定依据是"是否显式请求
        # 语义"，不是词法回退是否产生了 phrases
        coverage["dense_event"] = (
            "not_requested" if not plan.get("semantic_query")
            else "unavailable")
        if plan.get("semantic_query"):
            # provider 未配置（唯一模型 Qwen 未启用）→ 如实降级标记
            degraded.append("semantic_unavailable")
    # G1-F04（2026-11-03）：dense 出口同过来源资格门——派生桶不再只靠
    # 词法路拦截；不占 top-k（SQL 后滤在 dense 结果内执行）
    return filter_excluded_derived(conn, dense_hits, plan)


def attach_event_evidence(conn, candidates: list[dict],
                          plan: dict | None = None) -> None:
    """event 候选证据：authored_event / approved_summary + structured_fact。

    authored_event 证明正式记录，不冒充 raw 原话（EVID-01）；遗忘桶只给
    approved_summary（§7.1）。
    """
    from ..memory.representation import version_body
    from .coverage import text_ranges
    terms, phrases = qp.plan_token_groups(plan or {})
    anchors = [" ".join(group) for group in phrases + terms]
    for c in candidates:
        if c.get("channel") != "event":
            continue
        mid = c["memory_id"]
        version = conn.execute(
            "SELECT representation, event_text, hold_text, compressed_summary, original_title"
            " FROM memory_versions WHERE memory_id=? AND version_no=?",
            (mid, c.get("content_version"))).fetchone()
        body = version_body(version) if version is not None else ""
        # Search projections stay in the index. Both JEV inputs use the exact
        # card revision's authored body, including when dense won the fusion.
        row = dict(c.get("_row") or {})
        row.pop("whitelist_body", None)
        row["event_text"] = body or ""
        if version is not None:
            row["original_title"] = version["original_title"]
        c["_row"] = row
        matched = c.get("_matched") or {}
        snippet, truncated = evidence_mod.excerpt(
            body or "", anchors=anchors or [matched.get("event_text", "")])
        if "event_text" in matched:
            matched["event_text"] = snippet
        if "original_title" in matched:
            matched["original_title"] = row.get("original_title") or ""
        if c["representation"] == "forgotten_summary":
            # v1.7：无压缩。遗留 forgotten_summary 表示（离线迁移前）不再
            # 从已退役的摘要表取数；标证据缺口，不冒充事件正文。
            ev = [evidence_mod.make_evidence(
                "approved_summary", "summary_body", "",
                f"memory:{mid}", source_version=c["content_version"],
                structured_value={"legacy_content_gap": True,
                                  "note": "旧摘要表示待一次性离线迁移恢复"})]
        else:
            ev = [evidence_mod.make_evidence(
                "authored_event", "event_text", snippet, f"memory:{mid}",
                source_version=c["content_version"], truncated=truncated)]
            ranges = text_ranges(f"memory:{mid}", c["content_version"], body or "", snippet)
            if ranges:
                ev[0]["coverage_ranges"] = ranges
        cats = [r["category"] for r in conn.execute(
            "SELECT category FROM memory_categories WHERE memory_id=?",
            (mid,)).fetchall()]
        if cats:
            ev.append(evidence_mod.make_evidence(
                "structured_fact", "categories", "", f"memory:{mid}",
                structured_value={"categories": cats}))
        c["evidence"] = ev
