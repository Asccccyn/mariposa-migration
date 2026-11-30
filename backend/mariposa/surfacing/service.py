"""surface 服务编排：prepare / validate / check / detail.read。

调用链（registry handler → 本模块）：E 的后台 worker 在 Uₙ 提交后调
prepare；同一 Uₙ 当前修订在装配时调 validate（剩余绝对期限内）；
最终冻结前调 check（纯本地）；主模型显式调 memory_read_full →
detail.read。全部走既有 /api/capability/{name} HTTP 面 + identity 鉴权
与 binding 白名单（docs/06）。

阻断语义：任何门未过 → blocked/空交付 + 私有运行状态，不冒充"没有
找到"（docs/06 错误闭集）；错误不整串发给主模型。
"""
from __future__ import annotations

import json
import logging
import math
import secrets
import sqlite3
import time

from .. import config, db
from ..errors import Busy, Forbidden, NotFound, OutcomeUnknown
from ..memory import detail as memory_detail
from ..recall import judge_policy
from ..retrieval import fusion
from . import candidates as cand_mod
from . import contract, facts
from . import judge as judge_mod
from . import selection as sel_mod
from . import store
from .judge import REQUIRED_GRANTS, SurfaceJudge
from .models import SurfaceBlocked, surface_policy_snapshot


def _source_year(source: dict) -> int:
    """无年份日期的逐年枚举上界：源消息时间的年份（缺则 UTC 当前年）。"""
    import datetime as _dt
    raw = source.get("occurred_at")
    if isinstance(raw, str) and len(raw) >= 4 and raw[:4].isdigit():
        return int(raw[:4])
    return _dt.datetime.now(_dt.timezone.utc).year


def _evidence_ref(entry: dict) -> str | None:
    for e in entry.get("evidence") or []:
        if isinstance(e, dict) and e.get("source_ref"):
            return e["source_ref"]
    return None


def _blocked_result(reason: str, **extra) -> dict:
    out = {"status": "blocked", "reason_code": reason}
    out.update(extra)
    return out


def _surface_access_gates() -> tuple[dict | None, str | None]:
    """Current feature/provider/data permission; final checks incur no charge."""

    if not config.SURFACE_ENABLED:
        return None, "SURFACE_DISABLED"
    jp = judge_policy.effective()
    if jp["mode"] == "off":
        return None, "SURFACE_JUDGE_OFF"
    if jp["mode"] != "on":
        return None, "SURFACE_JUDGE_OFF"   # unconfigured/坏行 fail-closed
    if jp.get("provider") != "typesafe_jev":
        return None, "SURFACE_PROFILE_UNSUPPORTED"
    allowed = jp.get("allowed_data") or {}
    grants = allowed if isinstance(allowed, dict) else {}
    missing = sorted(g for g in REQUIRED_GRANTS if not grants.get(g))
    if missing:
        return None, "SURFACE_OUTBOUND_NOT_GRANTED"
    return jp, None


def _surface_gates(policy: dict) -> tuple[dict | None, str | None]:
    """Early budget check; atomic reservation happens at each HTTP boundary."""
    jp, reason = _surface_access_gates()
    if reason:
        return jp, reason
    usage = store.judge_usage_today()
    if int(usage["requests"]) >= int(policy["daily_judge_request_cap"]):
        return None, "SURFACE_BUDGET_EXHAUSTED"
    cap_usd = policy["daily_judge_cost_cap_usd"]
    if cap_usd is None:
        # 费用上限 None 不是无限：有付费出站即 blocked（显式批准后配置）
        return None, "SURFACE_BUDGET_UNCONFIGURED"
    if (usage["est_cost_usd"] is not None
            and float(usage["est_cost_usd"]) >= float(cap_usd)):
        # 已用金额的早期拒绝；每次真实 HTTP 的保守金额预占仍由
        # reserve_judge_request 原子完成，未知历史金额在那里拒绝。
        return None, "SURFACE_BUDGET_EXHAUSTED"
    return jp, None


def _deadline(raw, started: float, cap_ms: int) -> float:
    """任务级绝对截止优先（执行包 P5 §9.2）：显式 deadline_at 内运行——静态 cap 只保护
    无截止调用方，不再把带截止的生产自动浮现任务提前截断；每个真实外部请求仍受该
    剩余预算约束（JEV/补查/复核共享同一剩余），不是无限等待。"""
    if raw is None:
        return started + cap_ms / 1000
    from datetime import datetime
    try:
        parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("absolute deadline requires timezone")
        wall = parsed.timestamp()
        if not math.isfinite(wall):
            raise ValueError("non-finite deadline")
    except (ValueError, TypeError, OverflowError):
        raise SurfaceBlocked("SURFACE_TIMEOUT", detail="invalid_deadline") from None
    return started + wall - time.time()


def _before_deadline(deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise SurfaceBlocked("SURFACE_TIMEOUT")


_SURFACE_STAGE_LOG = logging.getLogger(__name__ + ".stage")


def _log_stage(stage: str, op_key: str, started: float, deadline: float, **facts) -> None:
    """执行包 P5 §9.4：生产分阶段耗时（单调时钟；不含正文/密钥）。"""
    now = time.monotonic()
    payload = {"stage": stage, "op": op_key,
               "elapsed_ms": int((now - started) * 1000),
               "budget_left_ms": int(max(0.0, (deadline - now) * 1000))}
    payload.update({k: v for k, v in facts.items() if v is not None})
    _SURFACE_STAGE_LOG.info("surface_stage %s", json.dumps(payload, ensure_ascii=False))


def _plan_from_args(a: dict) -> dict:
    """Sol plan 的服务端规范化（schema 已保证形状；这里统一类型与缺省）。

    SOL_R31：need_kind/need/time_hint/speaker 为查询级字段；缺席的
    time_hint/speaker 规范化为 None（方言 required 不容 null）。
    """
    p = a["plan"]
    queries = []
    for q in p.get("queries") or []:
        queries.append({
            "need_kind": str(q["need_kind"]),
            "need": str(q["need"]),
            "semantic": str(q["semantic"]),
            "keywords": [str(k) for k in (q.get("keywords") or [])],
            "time_hint": q.get("time_hint"),
            "speaker": q.get("speaker"),
            "source_mode": q.get("source_mode"),
            "person_focus": q.get("person_focus"),
        })
    return {
        "purpose": str(p["purpose"]),
        "route": str(p["route"]),
        "breadth": str(p["breadth"]),
        "queries": queries,
    }


# --------------------------------------------------------------- prepare

def prepare(principal, a: dict) -> dict:
    policy = surface_policy_snapshot()
    operation_id = str(a["operation_id"])
    op_key = f"surface:prepare:{operation_id}"
    phash = store.payload_hash(a)
    # 与 recall.service.start 同款懒清理：surface 运行库只存短期状态，过期行
    # 在真实请求路径上有界回收（此前 purge_expired 没有任何调用方）。
    store.purge_expired()
    replay = store.claim_operation(principal.principal_id, op_key, phash)
    if replay is not None:
        # 幂等重放只恢复原作业，不无声重跑付费 judge
        if replay.get("result"):
            return replay["result"]
        if replay.get("status") == "unknown":
            return {"operation_id": operation_id,
                    "surface_run_id": "",
                    "status": "unknown_outcome",
                    "candidate_snapshot_ref": None,
                    "selected_count": 0, "coverage": {},
                    "policy_revision": policy["policy_revision"],
                    "prompt_revision": policy["prompt_prepare"],
                    "expires_at": None,
                    "reason_code": "SURFACE_UNKNOWN_OUTCOME"}
        return {"operation_id": operation_id,
                "surface_run_id": "", "status": "blocked",
                "candidate_snapshot_ref": None, "selected_count": 0,
                "coverage": {},
                "policy_revision": policy["policy_revision"],
                "prompt_revision": policy["prompt_prepare"],
                "expires_at": None,
                "reason_code": "SURFACE_PREPARE_NOT_READY"}

    started = time.monotonic()
    try:
        deadline = _deadline(a.get("deadline_at"), started, config.SURFACE_PREPARE_DEADLINE_MS)
        _before_deadline(deadline)
        _log_stage("prepare_enter", op_key, started, deadline,
                   status=None, requested_ms=a.get("deadline_at"))
        result = _prepare_inner(principal, a, policy, op_key, deadline)
    except (SurfaceBlocked, sqlite3.OperationalError) as sb:
        if isinstance(sb, sqlite3.OperationalError) and time.monotonic() < deadline:
            raise
        result = {"operation_id": operation_id, "surface_run_id": "",
                  "status": "blocked", "candidate_snapshot_ref": None,
                  "selected_count": 0, "coverage": {},
                  "policy_revision": policy["policy_revision"],
                  "prompt_revision": policy["prompt_prepare"],
                  "expires_at": None, "reason_code": getattr(sb, "code", "SURFACE_TIMEOUT")}
    store.complete_operation(principal.principal_id, op_key, result)
    _log_stage("prepare_done", op_key, started, deadline,
               status=result.get("status"),
               selected=result.get("selected_count"),
               reason=result.get("reason_code"))
    return result


def _supplement_gate(deadline: float, source_mode: str | None) -> tuple[bool, str, str]:
    """找原话必要补查的前置条件（R3 裁定①）：剩余预算 ≥ 最低门槛，
    且来源访问许可（共用 raw_access 规则）成立。
    返回 (allowed, stage, reason)；stage ∈ incomplete | source_access_blocked。"""
    if source_mode == "words_only":
        return False, "source_limited", "words_only"
    remaining_ms = (deadline - time.monotonic()) * 1000.0
    if remaining_ms < int(config.SURFACE_SUPPLEMENT_MIN_BUDGET_MS):
        return False, "incomplete", "budget"
    ok, why = cand_mod.raw_probe_allowed()
    if not ok:
        return False, "source_access_blocked", why
    return True, "", ""


def _run_raw_probe(conn, query: dict, hyp_id: str,
                   speaker: str | None,
                   excluded_ids: list[str] | None = None) -> dict:
    """执行一轮有界原文探查：source-only 候选 + 确定性事实面 + 有界
    双向来源窗口（进 JEV 核对视图）。技术失败由检索器如实返回，不算
    空结果、不触发扩大检索。excluded_ids：来源身份级排除（自证闸）。"""
    probe = cand_mod.raw_source_candidates(query, hyp_id, speaker,
                                           excluded_ids=excluded_ids)
    cand_mod.attach_source_window(conn, probe["candidates"],
                                  excluded_ids=excluded_ids)
    return probe


def _prepare_inner(principal, a: dict, policy: dict, op_key: str,
                   deadline: float) -> dict:
    """v5：消费 Sol plan（purpose/route/breadth/queries），不再构造
    分句假设 span。查询方向进检索（keywords=词面、semantic=语义）；
    route 决定 event/words/mixed 检索域；breadth 决定证据规模
    （selection 消费）；用户原话事实约束（日期/说话人）仍从完整源消息
    提取并全程硬校验。"""
    operation_id = str(a["operation_id"])
    base = {"operation_id": operation_id,
            "policy_revision": policy["policy_revision"],
            "prompt_revision": policy["prompt_prepare"]}

    plan = _plan_from_args(a)
    if not plan["queries"] or len(plan["queries"]) > int(policy["max_queries"]):
        # schema 已限定 1..3；此处按政策上限再收口（不截断猜意图）
        return {**base, "surface_run_id": "", "status": "blocked",
                "candidate_snapshot_ref": None, "selected_count": 0,
                "coverage": {"query_count": len(plan["queries"]),
                             "query_budget": int(policy["max_queries"])},
                "expires_at": None,
                "reason_code": "SURFACE_BUDGET_EXHAUSTED"}
    source = a["source_input"]
    # Historical eligibility excludes the current message and its echoes.
    # Window delivery is independent and requires exact version/range evidence.
    blocked_ids = a.get("excluded_source_ids") or []
    from ..retrieval.coverage import covers
    covered_ranges = a.get("covered_ranges") or []
    def quote_covered(candidate, mode):
        if not covers(covered_ranges, candidate.get("coverage_ranges") or []):
            return False
        if mode != "raw_context":
            return True
        return (cand_mod.verified_raw_context(candidate) and
                all(covers(covered_ranges, p.get("coverage_ranges") or [])
                    for p in candidate.get("source_context_parts") or []))

    covered_groups: set[str] = set()
    quote_stage: dict[str, dict] = {}
    ctx_bytes = len(json.dumps(
        [source, a.get("recent_dialogue") or [], plan],
        ensure_ascii=False).encode("utf-8"))
    if ctx_bytes > int(policy["max_source_context_bytes"]):
        # 超源上限整次拒绝，不把源消息截成不完整请求
        return {**base, "surface_run_id": "", "status": "blocked",
                "candidate_snapshot_ref": None, "selected_count": 0,
                "coverage": {"source_context_bytes": ctx_bytes},
                "expires_at": None,
                "reason_code": "SURFACE_BODY_TOO_LARGE"}

    jp, reason = _surface_gates(policy)
    if reason:
        return {**base, "surface_run_id": "", "status": "blocked",
                "candidate_snapshot_ref": None, "selected_count": 0,
                "coverage": {}, "expires_at": None, "reason_code": reason}

    src_dict = {"message_id": source["message_id"],
                "revision": source["revision"], "text": source["text"],
                "body_hash": source["body_hash"],
                "occurred_at": source.get("occurred_at"),
                "speaker_names": a.get("speaker_names")}
    groups = judge_mod.plan_groups(src_dict, plan, a.get("recent_dialogue") or [])
    # SOL_R31：E 下传的本窗口实际已读内容最小投影（可选）。进入 JEV 语境
    # 与缓存身份（_context_hash），供按用途评估信息增量；不落第二份已读库。
    covered_ctx = [str(x) for x in (a.get("covered_context") or [])
                   if isinstance(x, str) and x.strip()][:16]
    now_year = _source_year(source)
    route = plan["route"]
    # 通道开关按**查询用途**决定（route 只是计划级摘要；跨字段校验已保证
    # 一致）：event 查询走事件桶，words 查询走我们的话/合法原文。
    run_words = any(q["need_kind"] == "words" for q in plan["queries"])

    # —— 分级检索（Tier0–2 event + words 通道）+ 事实 + 确定性准入 ——
    retrieval: dict[str, dict] = {}
    deterministic: dict[str, contract.DeterministicAdmission] = {}
    words_cov: dict[str, str] = {}
    with db.formal() as conn:
        conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        for i, g in enumerate(groups):
            _before_deadline(deadline)
            query = {**plan["queries"][i], "_dates": g.constraints["dates"]}
            want_event = query["need_kind"] == "event"
            want_words = query["need_kind"] == "words"
            r: dict = {"tiers": {"dense": {"status": "not_requested",
                                           "hits": 0}}}
            if want_event:
                person = query.get("person_focus") or {}
                if person.get("order") == "latest":
                    r = cand_mod.latest_person_events(
                        conn, person["names"], g.hypothesis_ids[0], int(policy["judge_pool_cap"]))
                else:
                    r = cand_mod.tiered_partition_retrieval(
                        conn, query, g.hypothesis_ids[0], g.constraints, now_year)
                if blocked_ids:
                    # T04→G1-F05（2026-11-03）：绑定两端全落排除集=本轮
                    # 派生桶，不进池不占确定性配额；旧绑定/无绑定保留
                    r["candidates"] = [
                        c for c in r["candidates"]
                        if not cand_mod.echo_derived_entry(conn, c, blocked_ids)]
                _before_deadline(deadline)
                for e in r["candidates"]:
                    e["facts"] = facts.hard_checks(e, g.constraints)
                    e["evidence_ref"] = _evidence_ref(e)
                deterministic[g.event_id] = contract.admit_deterministic(
                    r["candidates"], g.constraints, r["completeness"],
                    policy)
            if want_words:
                w = cand_mod.words_candidates(
                    conn, query, g.hypothesis_ids[0],
                    query.get("speaker"),
                    excluded_ids=blocked_ids)
                _before_deadline(deadline)
                for e in w["candidates"]:
                    e["facts"] = cand_mod.words_facts(e)
                # 有界双向来源窗口随候选进 JEV 核对视图（R3 裁定③：
                # 必要后文必须能参与核对，不能固定只读前文）
                cand_mod.attach_source_window(
                    conn, w["candidates"], excluded_ids=blocked_ids,
                    include_context=query.get("source_mode") != "words_only",
                    raw_query=query if query.get("source_mode") == "raw_context" else None)
                if query.get("source_mode") == "raw_context":
                    unique = {}
                    for candidate in w["candidates"]:
                        key = cand_mod.candidate_key(candidate)
                        if key not in unique or candidate["rrf_score"] > unique[key]["rrf_score"]:
                            unique[key] = candidate
                    w["candidates"] = list(unique.values())
                r.setdefault("candidates", [])
                r["candidates"] = list(r.get("candidates") or []) + w["candidates"]
                r["tiers"]["words"] = {"ran": True, "hits": w["hits"]}
                words_cov[g.event_id] = str(w.get("coverage") or "unknown")
                eligible = [e for e in w["candidates"]
                            if e["facts"]["evidence"]["status"] == "pass"]
                if (eligible
                        and w.get("coverage") == "complete_within_scope"
                        and len(eligible) == len(w["candidates"])
                        and all(quote_covered(e, query.get("source_mode"))
                                for e in eligible)):
                    covered_groups.add(g.event_id)
                    quote_stage[g.event_id] = {"stage": "already_in_window"}
                # 检索层真实零结果 → 首轮前即并入原文探查（同一趟 JEV，
                # 不二次付费）。预算/许可不足时如实记原因，不冒充查完。
                if not w["candidates"] and w.get("coverage") == "complete_within_scope":
                    ok, stage, why = _supplement_gate(deadline, query.get("source_mode"))
                    if ok:
                        _before_deadline(deadline)
                        probe = _run_raw_probe(
                            conn, query, g.hypothesis_ids[0],
                            query.get("speaker"), excluded_ids=blocked_ids)
                        r["candidates"] = list(r.get("candidates") or []) + \
                            probe["candidates"]
                        if (probe["candidates"]
                                and probe["coverage"] == "complete_within_scope"
                                and all(quote_covered(e, query.get("source_mode"))
                                        for e in probe["candidates"])):
                            covered_groups.add(g.event_id)
                            quote_stage[g.event_id] = {"stage": "already_in_window"}
                        r["tiers"]["raw_probe"] = {
                            "ran": True, "hits": probe["hits"],
                            "coverage": probe["coverage"],
                            "trigger": "zero_first_round"}
                        words_cov[g.event_id] = (
                            f"zero_our_words_raw_{probe['coverage']}")
                    else:
                        r["tiers"]["raw_probe"] = {"ran": False, "reason": why}
                        quote_stage[g.event_id] = {"stage": stage, "reason": why}
                        words_cov[g.event_id] = f"zero_our_words_raw_{why}"
                elif not w["candidates"]:
                    r["tiers"]["raw_probe"] = {"ran": False, "reason": "first_round_incomplete"}
                    quote_stage[g.event_id] = {"stage": "incomplete",
                                               "reason": words_cov[g.event_id]}
                else:
                    r["tiers"]["raw_probe"] = {"ran": False,
                                               "reason": "our_words_hit"}
            else:
                r["tiers"]["words"] = {"ran": False, "hits": 0}
                r["tiers"]["raw_probe"] = {"ran": False,
                                           "reason": "not_words_need"}
            retrieval[g.event_id] = r
        dense_budget = int(policy["dense_queries_per_job"])
        for i, g in enumerate(groups):
            if (plan["queries"][i]["need_kind"] != "event"
                    or (plan["queries"][i].get("person_focus") or {}).get("order") == "latest"):
                continue
            _before_deadline(deadline)
            if deterministic.get(
                    g.event_id) and deterministic[g.event_id].outcome in contract.CONFIRMED_OUTCOMES:
                continue
            r = retrieval[g.event_id]
            existing = {e["memory_id"]: e for e in r["candidates"]
                        if e.get("memory_id")}
            added, status = cand_mod.dense_supplement(
                conn, plan["queries"][i]["semantic"], g.hypothesis_ids[0],
                existing, dense_budget)
            if blocked_ids:
                added = [e for e in added
                         if not cand_mod.echo_derived_entry(conn, e, blocked_ids)]
            _before_deadline(deadline)
            r["tiers"]["dense"] = status
            if status["status"] in ("complete_within_scope",
                                    "partial_vectors_pending"):
                dense_budget -= 1
            for e in added:
                e["facts"] = facts.hard_checks(e, g.constraints)
                e["evidence_ref"] = _evidence_ref(e)
                r["candidates"].append(e)

    for r in retrieval.values():
        events = [c for c in r["candidates"] if c.get("kind", "event") == "event"]
        families = {
            name: fusion.family_rank(sorted(
                [c for c in events if c.get(f"{name}_rank")],
                key=lambda c: c[f"{name}_rank"]))
            for name in ("lexical", "dense")}
        fused = fusion.rrf_fuse(families)
        scores = {c["resource_ref"]: c["rrf_score"] for c in fused}
        for c in events:
            c["rrf_score"] = scores.get(c["resource_ref"], 0.0)

    skip = {ev for ev, d in deterministic.items()
            if d and d.outcome in contract.CONFIRMED_OUTCOMES}
    pool_cap = int(policy.get("judge_pool_cap") or 24)
    first_cap = min(pool_cap, 12) if run_words else pool_cap
    per_cap = max(1, first_cap // max(1, len(groups)))
    judge_pool: list[dict] = []
    selection_pool: list[dict] = []
    pooled: dict[str, dict] = {}
    for i, g in enumerate(groups):
        r = retrieval[g.event_id]
        d = deterministic.get(g.event_id)
        if g.event_id in covered_groups:
            continue
        if g.event_id in skip and d is not None:
            winner = next(c for c in r["candidates"]
                          if c["resource_ref"] == d.candidate_ref)
            if covers(covered_ranges, winner.get("coverage_ranges") or []):
                covered_groups.add(g.event_id)
                continue
            if winner["resource_ref"] in pooled:
                pooled[winner["resource_ref"]]["hypotheses"].append(g.hypothesis_ids[0])
            else:
                pooled[winner["resource_ref"]] = winner
                selection_pool.append(winner)
            continue
        focus = plan["queries"][i].get("person_focus") or {}
        ordered = r["candidates"]
        if focus.get("order") != "latest":
            ordered = sorted(ordered, key=lambda c: (
                "raw_probe" in c.get("tier_hits", []), -float(c.get("rrf_score") or 0.0), c["resource_ref"]))
        if plan["queries"][i]["need_kind"] == "event" and covered_ranges:
            uncovered = [c for c in ordered
                         if not covers(covered_ranges, c.get("coverage_ranges") or [])]
            if ordered and not uncovered:
                covered_groups.add(g.event_id)
            ordered = uncovered
        for c in ordered[:per_cap]:
            key = cand_mod.candidate_key(c)
            if key in pooled:
                existing = pooled[key]
                existing["hypotheses"].append(g.hypothesis_ids[0])
                if existing not in judge_pool:
                    judge_pool.append(existing)
                continue
            pooled[key] = c
            judge_pool.append(c)
            selection_pool.append(c)
    degraded = sorted({
        f"dense_{r['tiers']['dense']['status']}" for r in retrieval.values()
        if r["tiers"].get("dense", {}).get("status") not in (
            "not_requested", "complete_within_scope")})
    coverage = {
        "queries": len(groups),
        "route": route,
        "breadth": plan["breadth"],
        "pool_size": len(selection_pool),
        "tiers": {ev: r["tiers"] for ev, r in retrieval.items()},
        "deterministic": {ev: (d.as_dict() if d else None)
                          for ev, d in deterministic.items()},
        "union_cap": pool_cap,
        "per_query_cap": per_cap,
    }
    if covered_groups:
        coverage["covered_needs"] = sorted(covered_groups)
    if words_cov:
        coverage["words"] = words_cov
    if degraded:
        coverage["degraded"] = degraded
    for g in groups:
        raw = retrieval[g.event_id]["tiers"].get("raw_probe") or {}
        if raw.get("coverage") == "provider_error":
            quote_stage[g.event_id] = {"stage": "incomplete", "reason": "provider_error"}
    if quote_stage:
        coverage["quote_supplement"] = quote_stage
    covered_event = any(g.event_id in covered_groups and q["need_kind"] == "event"
                        for g, q in zip(groups, plan["queries"]))
    allow_missing_only = any(
        g.event_id not in covered_groups and q["need_kind"] == "words"
        and (covered_event or q.get("source_mode") == "raw_context")
        for g, q in zip(groups, plan["queries"]))
    if not selection_pool and not allow_missing_only:
        coverage["judge_requests_prepare"] = 0
        reasons = {stage["stage"] for stage in quote_stage.values()}
        provider_fault = any(s.get("reason") == "provider_error" for s in quote_stage.values())
        if provider_fault:
            reason = "SURFACE_UNKNOWN_OUTCOME"
        elif "incomplete" in reasons:
            reason = "SURFACE_SUPPLEMENT_INCOMPLETE"
        elif "source_access_blocked" in reasons:
            reason = "SURFACE_SUPPLEMENT_BLOCKED"
        else:
            reason = "SURFACE_ALREADY_COVERED" if len(covered_groups) == len(groups) else None
        status = "blocked" if reason and reason != "SURFACE_ALREADY_COVERED" else "empty"
        run_id = store.new_surface_run(
            op_key, str(a["conversation_scope"]), status,
            {"winners": [], "plan": plan,
             "constraints": {g.event_id: g.constraints for g in groups},
             "deterministic": coverage["deterministic"],
             "tiers": coverage["tiers"]}, coverage,
            policy["policy_revision"], policy["prompt_prepare"], reason)
        return {**base, "surface_run_id": run_id, "status": status,
                "candidate_snapshot_ref": run_id, "selected_count": 0,
                "coverage": coverage, "expires_at": _run_expiry(run_id),
                "reason_code": reason}

    _before_deadline(deadline)
    judge = SurfaceJudge(jp["provider"], policy, deadline_monotonic=deadline,
                         operation_key=op_key, phase="prepare")
    try:
        if judge_pool:
            decision = judge.judge_prepare(
                src_dict, a.get("recent_dialogue") or [], plan,
                judge_pool, groups=groups, skip_events=skip,
                covered_context=covered_ctx)
        else:
            decision = judge_mod.JudgeDecision(
                schema_version=config.SURFACE_JUDGE_SCHEMA_VERSION,
                phase="prepare", event_groups=groups, assessments=[],
                resolved_model=None,
                contract_fingerprint=judge.contract_fingerprint)
    except SurfaceBlocked as sb:
        store.record_judge_requests(op_key, "prepare", jp["provider"],
                                    judge.request_count, None, "blocked")
        return {**base, "surface_run_id": "", "status": "blocked",
                "candidate_snapshot_ref": None, "selected_count": 0,
                "coverage": coverage, "expires_at": None,
                "reason_code": sb.code}

    det_assessments = [
        {"event_id": ev, "candidate_ref": d.candidate_ref,
         "verdict": "confirmed", "outcome": d.outcome,
         "checks": {"same_occurrence": None, "participants_consistent": None,
                    "time_status_consistent": True, "evidence_sufficient": True},
         "rank_signal": None, "reason_code": d.reason,
         "identity_anchored": True}
        for ev, d in deterministic.items() if d and ev in skip]

    def _select(pool_arg, locked_refs: set[tuple[str, str]] | None = None):
        return sel_mod.choose_winners(
            [{"event_id": g.event_id, "hypothesis_ids": g.hypothesis_ids,
              "raw_context": q.get("source_mode") == "raw_context",
              "latest": (q.get("person_focus") or {}).get("order") == "latest"}
             for g, q in zip(groups, plan["queries"])],
            det_assessments + [
                {"event_id": x.event_id, "candidate_ref": x.candidate_ref,
                 "verdict": x.verdict, "outcome": x.outcome,
                 "checks": x.checks,
                 "rank_signal": x.rank_signal, "reason_code": x.reason_code,
                 "identity_anchored": x.identity_anchored}
                for x in decision.assessments], pool_arg, plan,
            locked_refs=locked_refs)

    winners, abstain = _select(selection_pool)

    # —— R3 裁定①：找原话（words 查询）首轮正常完成但需要未满足 →
    #    保留至多一轮必要来源补查。普通 event 全拒绝即结束，不强制重搜。
    #    已有可靠来源绑定的候选已定向读窗口（attach_source_window）；
    #    无绑定可用时才做有界原文探查。预算/许可不足=必要路径未完成，
    #    不冒充"完整检索后未找到"。
    #    SOL_R31/R04：补查只针对未满足的 words 需要；已满足需要（含 event
    #    赢家）锁定保留，补查后不做全池来源赛马、不重开已满足部分。
    supplement_candidates: list[dict] = []
    locked_refs: set[tuple[str, str]] = set()
    if run_words:
        for i, g in enumerate(groups):
            query = plan["queries"][i]
            satisfied = [w for w in winners
                         if (w["event_id"] == g.event_id or g.event_id in (w.get("merged_event_ids") or []))
                         and (query.get("source_mode") != "raw_context"
                              or cand_mod.verified_raw_context(w))]
            locked_refs.update((g.event_id, cand_mod.candidate_key(w)) for w in satisfied)
            if query["need_kind"] != "words" or g.event_id in quote_stage:
                continue
            tier = (retrieval[g.event_id]["tiers"].get("raw_probe") or {})
            if satisfied:
                quote_stage[g.event_id] = {"stage": "satisfied"}
                continue
            if any(a.event_id == g.event_id and a.reason_code == "SURFACE_BODY_TOO_LARGE"
                   for a in decision.assessments):
                quote_stage[g.event_id] = {"stage": "incomplete",
                                           "reason": "SURFACE_BODY_TOO_LARGE"}
                continue
            if tier.get("ran"):
                # 检索层零结果时已在首轮前补查（该轮即本组的必要补查），
                # 补查候选也未被接受 → 如实记补查后仍无匹配
                quote_stage[g.event_id] = {
                    "stage": "supplemented_no_match" if tier.get("coverage") == "complete_within_scope" else "incomplete",
                    "trigger": tier.get("trigger", "zero_first_round"),
                    "reason": tier.get("coverage")}
                continue
            first_round = retrieval[g.event_id]["candidates"]
            first_assessments = [a for a in decision.assessments if a.event_id == g.event_id]
            if any(a.reason_code == "OUTBOUND_NOT_GRANTED" for a in first_assessments):
                quote_stage[g.event_id] = {"stage": "source_access_blocked", "reason": "OUTBOUND_NOT_GRANTED"}
                continue
            if (words_cov.get(g.event_id) != "complete_within_scope"
                    or len(first_round) != len(first_assessments)):
                quote_stage[g.event_id] = {"stage": "incomplete", "reason": "first_round_incomplete"}
                continue
            ok, stage, why = _supplement_gate(deadline, plan["queries"][i].get("source_mode"))
            if not ok:
                quote_stage[g.event_id] = {"stage": stage, "reason": why}
                continue
            try:
                _before_deadline(deadline)
            except SurfaceBlocked:
                quote_stage[g.event_id] = {"stage": "incomplete",
                                           "reason": "deadline"}
                break
            with db.formal() as conn:
                probe = _run_raw_probe(
                    conn, {**plan["queries"][i], "_dates": g.constraints["dates"]},
                    g.hypothesis_ids[0], plan["queries"][i].get("speaker"),
                    excluded_ids=blocked_ids)
            retrieval[g.event_id]["tiers"]["raw_probe"] = {
                "ran": True, "hits": probe["hits"],
                "coverage": probe["coverage"],
                "trigger": "post_judgment"}
            retrieval[g.event_id]["candidates"] = list(
                retrieval[g.event_id].get("candidates") or []) + \
                probe["candidates"]
            if probe["coverage"] == "provider_error":
                quote_stage[g.event_id] = {"stage": "incomplete", "reason": "provider_error"}
                continue
            hypothesis = g.hypothesis_ids[0]
            reviewed = {cand_mod.source_evidence_key(c) for c in judge_pool
                        if hypothesis in c["hypotheses"]}
            added_count = 0
            for e in probe["candidates"]:
                key = cand_mod.candidate_key(e)
                prior = pooled.get(key)
                material = cand_mod.source_evidence_key(e)
                if material is not None and material in reviewed:
                    continue
                if prior and hypothesis in prior["hypotheses"]:
                    continue
                if len(judge_pool) >= pool_cap:
                    quote_stage[g.event_id] = {"stage": "incomplete", "reason": "candidate_budget"}
                    break
                if prior:
                    prior["hypotheses"].append(hypothesis)
                else:
                    pooled[key] = e
                    selection_pool.append(e)
                # Only the new need is judged in this pass.
                supplement_candidates.append({**e, "hypotheses": [hypothesis]})
                judge_pool.append(e)
                added_count += 1
            if quote_stage.get(g.event_id, {}).get("stage") == "incomplete":
                continue
            if probe["coverage"] != "complete_within_scope":
                quote_stage[g.event_id] = {"stage": "incomplete", "reason": probe["coverage"]}
            elif added_count > 0:
                quote_stage[g.event_id] = {
                    "stage": "supplemented", "trigger": "post_judgment",
                    "hits": probe["hits"], "added": added_count}
            else:
                quote_stage[g.event_id] = {
                    "stage": "supplemented_no_match",
                    "trigger": "post_judgment",
                    "coverage": probe["coverage"]}
        if supplement_candidates:
            _before_deadline(deadline)
            locked_keys = {key for _, key in locked_refs}
            prior_winners = [w for w in winners if cand_mod.candidate_key(w) in locked_keys]
            try:
                added_decision = judge.judge_prepare(
                    src_dict, a.get("recent_dialogue") or [], plan,
                    supplement_candidates, groups=groups, skip_events=skip,
                    covered_context=covered_ctx, prior_winners=prior_winners)
            except SurfaceBlocked as fault:
                for event_id, quote in quote_stage.items():
                    if quote["stage"] == "supplemented":
                        quote_stage[event_id] = {"stage": "incomplete", "reason": fault.code}
            else:
                decision.assessments.extend(added_decision.assessments)
                winners, abstain = _select(selection_pool, locked_refs=locked_refs)

    store.record_judge_requests(
        op_key, "prepare", jp["provider"], judge.request_count,
        None, "completed")
    coverage["judge_requests_prepare"] = judge.request_count
    if quote_stage:
        coverage["quote_supplement"] = quote_stage

    # R1（裁定 2026-11-03）：E 下发的本轮剩余投递预算（最终投影 bytes）。
    # 属于操作载荷（payload_hash 幂等覆盖）：同一 operation_id 重试必须
    # 携带同一份预算；无预算字段/非法值=不启用 M 侧预算选择，E 终检仍权威。
    _budget_raw = a.get("delivery_budget_bytes")
    delivery_budget = (int(_budget_raw)
                       if isinstance(_budget_raw, (int, float))
                       and int(_budget_raw) > 0 else None)
    winners = sel_mod.finalize_prepare(winners, policy, delivery_budget)
    if delivery_budget is not None:
        coverage["delivery_budget_bytes"] = delivery_budget
        _budget_skipped = sum(1 for w in winners
                              if w.get("skipped_reason") == "SURFACE_BUDGET_NO_ROOM")
        if _budget_skipped:
            coverage["budget_skipped"] = _budget_skipped
    if blocked_ids:
        # 最终证据形成处的兜底闸（C2）：检索层已过滤，此处防御性复核
        # 赢家来源身份——排除集成员绝不成为交付证据
        _blocked_refs = cand_mod.normalized_blocked_refs(blocked_ids)
        winners = [w for w in winners
                   if not (w.get("source_ref") and w["source_ref"] in _blocked_refs)
                   and w.get("resource_ref") not in _blocked_refs]
    usable = [w for w in winners if not w.get("skipped_reason")]

    snapshot = {
        "allow_missing_only": allow_missing_only,
        "winners": [_snapshot_winner(w) for w in winners],
        "judgment_context": judge_mod._context_hash(
            "prepare", src_dict, a.get("recent_dialogue") or [], plan=plan,
            covered=covered_ctx),
        "plan": plan,
        "covered_context": covered_ctx,
        "speaker_names": a.get("speaker_names"),
        "source_input": {"message_id": source["message_id"],
                         "revision": source["revision"],
                         "body_hash": source["body_hash"]},
        "deadline_at": a.get("deadline_at"),
        # 每分区的用户原话事实约束：交付时按当前记忆状态重跑 facts
        "constraints": {g.event_id: g.constraints for g in groups},
        "deterministic": coverage["deterministic"],
        "tiers": coverage["tiers"],
        "judge_requests_prepare": judge.request_count,
        "abstain": abstain,
        "coverage": coverage,
        "contract_fingerprint": judge.contract_fingerprint,
        "resolved_model": decision.resolved_model,
        # 来源边界审计（仅后端快照，不进任何模型投影，C6）
        "source_boundary": {"excluded": len(blocked_ids),
                            "covered_ranges": len(covered_ranges)},
    }
    status = "prepared" if usable else "empty"
    reason = None
    if not usable:
        reasons = {w.get("skipped_reason") for w in winners} | set(
            abstain.values())
        reason = next(iter(sorted(r for r in reasons if r)), None)
        if run_words:
            stages = [q.get("stage") for q in quote_stage.values()]
            if "incomplete" in stages:
                # 必要来源补查因预算/时间未执行——如实记未完成
                reason = "SURFACE_SUPPLEMENT_INCOMPLETE"
            elif "source_access_blocked" in stages:
                reason = "SURFACE_SUPPLEMENT_BLOCKED"
    capacity_unjudged = sum(a.reason_code == "SURFACE_BODY_TOO_LARGE"
                            for a in decision.assessments)
    if capacity_unjudged:
        coverage["capacity_unjudged"] = capacity_unjudged
    if not usable and any(a.reason_code == "OUTBOUND_NOT_GRANTED" for a in decision.assessments):
        status, reason = "blocked", "SURFACE_OUTBOUND_NOT_GRANTED"
    if run_words and not usable:
        stages = list(quote_stage.values())
        if any(q.get("reason") == "provider_error" for q in stages):
            status, reason = "blocked", "SURFACE_UNKNOWN_OUTCOME"
        elif any(q.get("stage") == "source_access_blocked" for q in stages):
            status, reason = "blocked", "SURFACE_SUPPLEMENT_BLOCKED"
        elif any(q.get("stage") == "incomplete" for q in stages) or (
                not usable and any(c.get("source_context_status") == "incomplete" for c in selection_pool)):
            status, reason = "blocked", "SURFACE_SUPPLEMENT_INCOMPLETE"
    capacity_incomplete = not usable and (
        capacity_unjudged or any(w.get("skipped_reason") == "SURFACE_BODY_TOO_LARGE" for w in winners)
        or any(q.get("reason") == "SURFACE_BODY_TOO_LARGE" for q in quote_stage.values()))
    if capacity_incomplete and reason != "SURFACE_UNKNOWN_OUTCOME":
        status, reason = "blocked", "SURFACE_BODY_TOO_LARGE"
    if allow_missing_only:
        status = "prepared"
    run_id = store.new_surface_run(
        op_key, str(a["conversation_scope"]), status, snapshot, coverage,
        policy["policy_revision"], policy["prompt_prepare"], reason)
    return {**base, "surface_run_id": run_id, "status": status,
            "candidate_snapshot_ref": run_id,
            "selected_count": len(usable), "coverage": coverage,
            "expires_at": _run_expiry(run_id), "reason_code": reason}


def _snapshot_winner(w: dict) -> dict:
    return {k: w.get(k) for k in (
        "event_id", "resource_ref", "memory_id", "content_version",
        "memory_date", "date_confidence", "occurred_start",
        "occurred_end", "event_text", "body_hash", "domain_versions",
        "evidence", "skipped_reason", "judge_reason", "judge_outcome",
        "merged_event_ids", "rank_signal", "tier_hits", "strong_match",
        "kind", "word_id", "speaker", "quote_text", "source_ref", "coverage_ranges",
        "coverage_text_offset",
        "source_id", "source_binding_version", "identity_anchored",
        "source_context_text", "source_context_status", "source_context_version", "source_body_hash",
        "source_context_parts", "context_parts", "participants_consistent")}


def _run_expiry(run_id: str) -> str | None:
    row = store.load_surface_run(run_id)
    return row["expires_at"] if row else None


# --------------------------------------------------------------- validate

def validate(principal, a: dict) -> dict:
    """执行包 P5 §9.4：validate 包装——入口/完成耗时与剩余预算（单调时钟）。"""
    _t0 = time.monotonic()
    _op = str(a.get("operation_id") or "")
    result = _validate_inner(principal, a)
    _SURFACE_STAGE_LOG.info("surface_stage %s", json.dumps(
        {"stage": "validate_done", "op": _op,
         "elapsed_ms": int((time.monotonic() - _t0) * 1000),
         "status": result.get("status"),
         "reason": result.get("reason_code")}, ensure_ascii=False))
    return result


def _validate_inner(principal, a: dict) -> dict:
    policy = surface_policy_snapshot()
    operation_id = str(a["operation_id"])
    op_key = f"surface:validate:{operation_id}"
    phash = store.payload_hash(a)
    replay = store.claim_operation(principal.principal_id, op_key, phash)
    if replay is not None:
        if replay.get("result"):
            return replay["result"]
        if replay.get("status") == "unknown":
            raise OutcomeUnknown("validation already dispatched; reconcile before retry")
        raise Busy()

    base = {"policy_revision": policy["policy_revision"]}
    deadline_at = str(a.get("deadline_at") or "")
    try:
        deadline_ts = float(deadline_at)
    except ValueError:
        from datetime import datetime
        try:
            deadline_ts = datetime.fromisoformat(
                deadline_at.replace("Z", "+00:00")).timestamp()
        except ValueError:
            deadline_ts = 0.0
    import datetime as _dt
    now = _dt.datetime.now(_dt.timezone.utc)
    if deadline_ts and now.timestamp() >= deadline_ts:
        result = {**base, "status": "timed_out",
                  "validation_receipt": None,
                  "as_of": now.isoformat(), "expires_at": None,
                  "items": [], "rejected_count": 0,
                  "reason_code": "SURFACE_TIMEOUT"}
        store.complete_operation(principal.principal_id, op_key, result)
        return result

    run = store.load_surface_run(str(a["candidate_snapshot_ref"]))
    if run is None or run["status"] not in ("prepared", "empty"):
        result = {**base, "status": "rejected", "validation_receipt": None,
                  "as_of": now.isoformat(), "expires_at": None,
                  "items": [], "rejected_count": 0,
                  "reason_code": "SURFACE_PREPARE_NOT_READY"}
        store.complete_operation(principal.principal_id, op_key, result)
        return result
    if run["expires_at"] < now.isoformat():
        result = {**base, "status": "rejected", "validation_receipt": None,
                  "as_of": now.isoformat(), "expires_at": None,
                  "items": [], "rejected_count": 0,
                  "reason_code": "SURFACE_VERSION_STALE"}
        store.complete_operation(principal.principal_id, op_key, result)
        return result
    if run["policy_revision"] != policy["policy_revision"]:
        result = {**base, "status": "rejected", "validation_receipt": None,
                  "as_of": now.isoformat(), "expires_at": None,
                  "items": [], "rejected_count": 0,
                  "reason_code": "SURFACE_POLICY_CHANGED"}
        store.complete_operation(principal.principal_id, op_key, result)
        return result
    if run["conversation_scope"] != str(a["conversation_scope"]):
        result = {**base, "status": "rejected", "validation_receipt": None,
                  "as_of": now.isoformat(), "expires_at": None,
                  "items": [], "rejected_count": 0,
                  "reason_code": "SURFACE_SCOPE_DENIED"}
        store.complete_operation(principal.principal_id, op_key, result)
        return result

    prepared_winners = run["snapshot"].get("winners") or []
    winners = [w for w in prepared_winners if not w.get("skipped_reason")]
    allow_missing_only = run["snapshot"].get("allow_missing_only") is True
    if not winners and not allow_missing_only:
        result = {**base, "status": "empty", "validation_receipt": None,
                  "as_of": now.isoformat(), "expires_at": None,
                  "items": [], "rejected_count": 0, "reason_code": None}
        store.complete_operation(principal.principal_id, op_key, result)
        return result

    source_input = run["snapshot"].get("source_input") or {}
    source_ref = a["source_input_ref"]
    target = a["target_input"]
    if (source_ref.get("message_id") != source_input.get("message_id")
            or source_ref.get("revision") != source_input.get("revision")
            or target.get("message_id") != source_input.get("message_id")
            or target.get("revision") != source_input.get("revision")
            or target.get("body_hash") != source_input.get("body_hash")):
        result = {**base, "status": "rejected", "validation_receipt": None,
                  "as_of": now.isoformat(), "expires_at": None,
                  "items": [], "rejected_count": 0,
                  "reason_code": "SURFACE_TARGET_MISMATCH"}
        store.complete_operation(principal.principal_id, op_key, result)
        return result

    jp, reason = _surface_access_gates()
    if reason:
        result = {**base, "status": "blocked", "validation_receipt": None,
                  "as_of": now.isoformat(), "expires_at": None,
                  "items": [], "rejected_count": 0,
                  "reason_code": reason}
        store.complete_operation(principal.principal_id, op_key, result)
        return result

    started = time.monotonic()
    try:
        # P5 §9.2：交付验证同受任务级截止约束（两处 deadline_at 中较早者）；静态 cap 只护无截止调用
        deadline = min(_deadline(a.get("deadline_at"), started, config.SURFACE_DELIVERY_VALIDATION_DEADLINE_MS),
                       _deadline(run["snapshot"].get("deadline_at"), started, config.SURFACE_DELIVERY_VALIDATION_DEADLINE_MS))
        _before_deadline(deadline)
        _log_stage("validate_enter", str(a.get("operation_id") or ""), started, deadline)
    except SurfaceBlocked:
        result = {**base, "status": "timed_out", "validation_receipt": None,
                  "as_of": now.isoformat(), "expires_at": None, "items": [],
                  "rejected_count": 0, "reason_code": "SURFACE_TIMEOUT"}
        store.complete_operation(principal.principal_id, op_key, result)
        return result
    judge = SurfaceJudge(jp["provider"], policy,
                         deadline_monotonic=deadline, operation_key=op_key, phase="delivery")
    constraints_by_event = run["snapshot"].get("constraints") or {}
    _covered_ctx = run["snapshot"].get("covered_context") or []
    speaker_names = a.get("speaker_names") or run["snapshot"].get("speaker_names")
    same_context = run["snapshot"].get("judgment_context") == judge_mod._context_hash(
        "prepare", {**target, "speaker_names": speaker_names}, a.get("recent_dialogue") or [],
        plan=run["snapshot"].get("plan"), covered=_covered_ctx)
    try:
        decision = judge.judge_delivery(
            {"message_id": source_input["message_id"],
             "revision": source_input["revision"],
             "body_hash": source_input["body_hash"],
             "speaker_names": speaker_names},
            a.get("recent_dialogue") or [], a["target_input"],
            run["snapshot"].get("plan"), winners,
            constraints_by_event, reuse_prepare=same_context,
            covered_context=_covered_ctx)
    except SurfaceBlocked as sb:
        store.record_judge_requests(op_key, "delivery", jp["provider"],
                                    judge.request_count, None, "blocked")
        result = {**base, "status": "blocked", "validation_receipt": None,
                  "as_of": now.isoformat(), "expires_at": None,
                  "items": [], "rejected_count": 0,
                  "reason_code": sb.code}
        store.complete_operation(principal.principal_id, op_key, result)
        return result
    store.record_judge_requests(
        op_key, "delivery", jp["provider"], judge.request_count,
        None, "completed")

    items: list[dict] = []
    rejected = 0
    reason_code = None
    names = speaker_names or {}
    labels = {"qiaosheng": names.get("owner", "用户"), "jiaming": names.get("assistant", "助手")}
    access_blocked_needs = set()
    delivered_quotes = set()
    grants = jp.get("allowed_data") or {}
    memory_view = a.get("words_view") == "memory_with_words"
    include_words = bool(grants.get(judge_mod.candidate_grant("words"))) if memory_view else None
    delivery_budget = a.get("delivery_budget_bytes")
    queries = run["snapshot"]["plan"]["queries"]
    raw_needs = {f"ev_{i}" for i, query in enumerate(queries, 1)
                 if query.get("source_mode") == "raw_context"}

    for w, asm in zip(winners, decision.assessments):
        needs = {w["event_id"], *(w.get("merged_event_ids") or [])}
        word_hit = w.get("kind") == "words"
        raw_matches = needs & raw_needs if cand_mod.verified_raw_context(w) else set()
        # A verified raw-context request delivers the exact quote and its
        # approved source fragments. Saved words can use the parent memory view.
        use_bundle = memory_view and not raw_matches
        if not grants.get(judge_mod.candidate_grant(w.get("kind") or "event")):
            access_blocked_needs.update(needs)
            rejected += 1
            reason_code = reason_code or "SURFACE_OUTBOUND_NOT_GRANTED"
            continue
        if w.get("source_ref") and not cand_mod.source_evidence_current(w):
            rejected += 1
            reason_code = reason_code or "SURFACE_VERSION_STALE"
            continue
        # 同一份合同：delivery 语义 + relevant_now（contract.admit 内）
        if not asm.strictly_confirmed():
            rejected += 1
            reason_code = reason_code or (
                "SURFACE_NOT_RELEVANT_NOW"
                if asm.reason_code == "TOPIC_CHANGED" else
                "SURFACE_UNCERTAIN")
            continue
        parts = w.get("source_context_parts") or []
        selected_indices = [] if use_bundle and word_hit else asm.checks.get("context_parts", [])
        selected_parts = [parts[i] for i in selected_indices if i < len(parts)]
        if selected_parts or raw_matches or w.get("kind") == "source":
            from ..retrieval import raw_access
            if (not raw_access.raw_search_authorized()
                    or not raw_access.judge_outbound_authorization(jp)[0]):
                access_blocked_needs.update(needs)
                rejected += 1
                reason_code = reason_code or "SURFACE_OUTBOUND_NOT_GRANTED"
                continue
        if (raw_matches and delivery_budget
                and sel_mod.wire_estimate_bytes({**w, "context_parts": selected_indices}) > delivery_budget):
            rejected += 1
            reason_code = reason_code or "SURFACE_BUDGET_NO_ROOM"
            continue
        quote_needs = (needs - raw_needs) | raw_matches
        raw_projection = {"raw_context_needs": sorted(raw_matches)} if raw_matches else {}
        # Only the source fragments whose necessity was checked enter the main
        # request. The background judgment window itself is never projected.
        context_parts = [{**p, "speaker": labels.get(p["speaker"], p["speaker"])}
                         for p in selected_parts]
        context_text = "\n".join(f"{p['speaker']}({p['date']})：{p['text']}" for p in context_parts)
        context_ranges = [r for p in context_parts for r in p.get("coverage_ranges") or []]
        if w.get("kind") == "source":
            # source-only 证据：来源消息仍存在且已发布、正文仍在当前状态
            with db.formal() as conn:
                cur = cand_mod.source_current_state(
                    conn, str(w.get("source_id") or ""))
            if cur is None:
                rejected += 1
                reason_code = reason_code or "SURFACE_VERSION_STALE"
                continue
            # 交付正文取当前来源状态（快照 hash 仅作漂移核对）
            full_text = cur["text"] or ""
            if not full_text or _hash(full_text) != w["body_hash"]:
                rejected += 1
                reason_code = reason_code or "SURFACE_VERSION_STALE"
                continue
            facts_now = cand_mod.source_facts(w)
            adm_now = contract.admit(
                asm.semantic, facts_now,
                relevant_now=asm.checks.get("relevant_now"),
                require_relevance=True)
            if not adm_now.deliverable:
                rejected += 1
                reason_code = reason_code or (
                    "SURFACE_NOT_RELEVANT_NOW"
                    if adm_now.reason_code == "TOPIC_CHANGED" else
                    "SURFACE_UNCERTAIN")
                continue
            detail_ref = "sdr_" + secrets.token_hex(16)
            # R5（裁定 2026-11-03）：原文模式交付体=候选自带的命中处
            # ±300 节选（快照 hash 核对的就是生成节选的那份全文）；
            # 不再投递整条消息全文，也不再携带多消息展开窗。
            items.append({
                "resource_ref": w.get("resource_ref"),
                "kind": "source",
                "event_id": None,
                "source_id": w.get("source_id"),
                "memory_id": None,
                "memory_version": None,
                "domain_versions": {},
                "memory_date": cur.get("occurred_date"),
                "date_confidence": None,
                "event_text": w.get("quote_text") or full_text,
                "body_hash": w["body_hash"],
                "detail_ref": detail_ref,
                "speaker": cur.get("speaker") or w.get("speaker"),
                "quote_text": w.get("quote_text"),
                "source_ref": w.get("source_ref"),
                "coverage_ranges": w.get("coverage_ranges") or [],
                **raw_projection,
                **({"coverage_text_offset": w["coverage_text_offset"]}
                   if w.get("coverage_text_offset") else {}),
            })
            items[-1].update({key: w.get(key) for key in (
                "source_context_text", "source_context_version", "source_body_hash")})
            # Preserve the primary source excerpt and only the selected
            # necessary real neighbouring lines.
            items[-1]["source_context_text"] = context_text or None
            if context_ranges:
                items[-1]["source_context_ranges"] = context_ranges
                items[-1]["source_context_parts"] = context_parts
            delivered_quotes.update(quote_needs)
            continue
        if use_bundle and not grants.get(judge_mod.candidate_grant("event")):
            access_blocked_needs.update(needs)
            rejected += 1
            reason_code = reason_code or "SURFACE_OUTBOUND_NOT_GRANTED"
            continue
        # The judged hit and the primary model's display material must agree
        # within a single read transaction. Display fields never go to the judge.
        try:
            with db.formal() as conn:
                conn.execute("BEGIN")
                word = cand_mod.words_current_state(conn, str(w["word_id"])) if word_hit else None
                memory = (cand_mod.memory_current_state(
                    conn, w["memory_id"], include_words=include_words if use_bundle else None)
                    if use_bundle or not word_hit else None)
        except NotFound:
            rejected += 1
            reason_code = reason_code or "SURFACE_VERSION_STALE"
            continue
        bundle = memory.get("bundle") if memory else None
        if use_bundle:
            if bundle is None or (word_hit and (not word or word["memory_id"] != w["memory_id"])):
                rejected += 1
                reason_code = reason_code or "SURFACE_VERSION_STALE"
                continue
            size = len(json.dumps(bundle["matched_memory"], ensure_ascii=False,
                                  separators=(",", ":")).encode("utf-8"))
            limit = int(policy.get("max_event_body_bytes") or config.SURFACE_MAX_EVENT_BODY_BYTES)
            if size > min(limit, int(delivery_budget or limit)):
                rejected += 1
                reason_code = reason_code or "SURFACE_BODY_TOO_LARGE"
                continue
        if word_hit:
            cur = word
            if cur is None:
                rejected += 1
                reason_code = reason_code or "SURFACE_VERSION_STALE"
                continue
            stale = (_hash(cur["quote_text"]) != w["body_hash"]
                     or cur["speaker"] != w.get("speaker")
                     or str(cur["source_binding_version"] or "")
                     != str(w.get("source_binding_version") or ""))
            if stale:
                rejected += 1
                reason_code = reason_code or "SURFACE_VERSION_STALE"
                continue
            facts_now = cand_mod.words_facts(w)
            adm_now = contract.admit(
                asm.semantic, facts_now,
                relevant_now=asm.checks.get("relevant_now"),
                require_relevance=True)
            if not adm_now.deliverable:
                rejected += 1
                reason_code = reason_code or (
                    "SURFACE_NOT_RELEVANT_NOW"
                    if adm_now.reason_code == "TOPIC_CHANGED" else
                    "SURFACE_UNCERTAIN")
                continue
            detail_ref = "sdr_" + secrets.token_hex(16)
            items.append({
                "resource_ref": w.get("resource_ref"),
                "kind": "words",
                "event_id": w["event_id"],
                "word_id": w.get("word_id"),
                "memory_id": w.get("memory_id"),
                "memory_version": str(cur.get("memory_version") or ""),
                "domain_versions": {"words": str(
                    cur.get("source_binding_version") or "")},
                "memory_date": w.get("memory_date"),
                "date_confidence": None,
                "event_text": w.get("quote_text") or w["event_text"],
                "body_hash": w["body_hash"],
                "detail_ref": detail_ref,
                "speaker": w.get("speaker"),
                "quote_text": w.get("quote_text"),
                "source_ref": w.get("source_ref"),
                "coverage_ranges": w.get("coverage_ranges") or [],
                # The judge may select necessary lines from the authorised
                # source without projecting its full review window.
                "source_context_text": context_text or None,
                **({"source_context_ranges": context_ranges, "source_context_parts": context_parts}
                   if context_ranges else {}),
                **raw_projection,
                "source_context_version": w.get("source_context_version"),
                "source_body_hash": w.get("source_body_hash"),
            })
            if bundle is not None:
                items[-1].update(bundle, memory_date=memory["memory_date"],
                                 date_confidence=memory["date_confidence"])
                # The automatic words view contains saved material from the parent,
                # without the separate raw-message review context.
                for field in ("source_context_text", "source_context_parts", "source_context_ranges"):
                    items[-1].pop(field, None)
            delivered_quotes.update(quote_needs)
            continue
        # 版本/正文/跨域向量复核：赢家与当前正式状态不一致 → 该事件
        # 零注入（不退第二名，R23/R34）
        cur = memory
        stale = (str(cur["content_version"]) != str(w["content_version"])
                 or _hash(cur["event_text"]) != w["body_hash"]
                 or cur["domain_versions"] != (w.get("domain_versions")
                                               or {}))
        if stale:
            rejected += 1
            reason_code = reason_code or "SURFACE_VERSION_STALE"
            continue
        # 事实按**当前状态**重走同一份合同（她 1020：交付前事实/版本/
        # 权限基于当前状态重验，不只读 prepare 时的确认标记）
        facts_now = facts.hard_checks(
            {**w, **cur}, constraints_by_event.get(w["event_id"]) or {})
        if (facts_now["participants"]["status"] == "unknown"
                and asm.checks.get("participants_consistent") is True):
            # The exact authored revision and its body were verified just above.
            facts_now["participants"]["status"] = "pass"
        adm_now = contract.admit(
            asm.semantic, facts_now,
            relevant_now=asm.checks.get("relevant_now"),
            require_relevance=True)
        if not adm_now.deliverable:
            rejected += 1
            reason_code = reason_code or (
                "SURFACE_NOT_RELEVANT_NOW"
                if adm_now.reason_code == "TOPIC_CHANGED" else
                "SURFACE_UNCERTAIN")
            continue
        detail_ref = "sdr_" + secrets.token_hex(16)
        items.append({
            "resource_ref": w.get("resource_ref"),
            "kind": "event",
            "event_id": w["event_id"],
            "memory_id": w["memory_id"],
            "memory_version": str(w["content_version"]),
            "domain_versions": cur["domain_versions"],
            "memory_date": w.get("memory_date"),
            "date_confidence": w.get("date_confidence"),
            "event_text": w["event_text"],
            "body_hash": w["body_hash"],
            "coverage_ranges": w.get("coverage_ranges") or [],
            "detail_ref": detail_ref,
            **(bundle or {}),
        })

    # Deduplicate full bucket projections. Raw evidence has its own source
    # and version coverage even when its quote belongs to the same bucket.
    word_buckets = {item["memory_id"] for item in items
                    if item.get("kind") == "words" and "matched_memory" in item}
    if word_buckets:
        unique_items = []
        sent_buckets = set()
        for item in items:
            mid = item.get("memory_id")
            if mid in word_buckets and "matched_memory" in item:
                if item.get("kind") != "words" or mid in sent_buckets:
                    continue
                sent_buckets.add(mid)
            unique_items.append(item)
        items = unique_items

    # Local version/fact checks also consume the same phase budget. Never
    # issue a fresh receipt for a result already outside its delivery deadline.
    if time.monotonic() >= judge.deadline_monotonic:
        result = {**base, "status": "timed_out", "validation_receipt": None,
                  "as_of": now.isoformat(), "expires_at": None, "items": [],
                  "rejected_count": rejected, "reason_code": "SURFACE_TIMEOUT"}
        store.complete_operation(principal.principal_id, op_key, result)
        return result
    missing = []
    if items or allow_missing_only or (memory_view and raw_needs):
        stages = run["snapshot"].get("coverage", {}).get("quote_supplement", {})
        for i, query in enumerate(queries, 1):
            ev = f"ev_{i}"
            stage = stages.get(ev, {}).get("stage")
            if query["need_kind"] != "words" or ev in delivered_quotes or stage == "already_in_window":
                continue
            if not (items or allow_missing_only or ev in raw_needs):
                continue
            if stage == "source_access_blocked" or ev in access_blocked_needs:
                missing_status = "access_blocked"
            elif stage in ("supplemented_no_match", "supplemented", "source_limited") and not any(
                    w["event_id"] == ev or ev in (w.get("merged_event_ids") or []) for w in prepared_winners):
                missing_status = "no_match"
            else:
                missing_status = "incomplete"
            missing.append({"kind": query.get("source_mode") or "words", "status": missing_status})
    status = "ready" if items or missing else (
        "rejected" if rejected else "empty")
    ttl = max(1, int(config.SURFACE_CANDIDATE_TTL_SECONDS))
    receipt_id = None
    expires = None
    if status == "ready":
        receipt_id = store.save_validation_receipt(
            run["surface_run_id"], str(a["conversation_scope"]),
            str(a["target_input"]["message_id"]),
            int(a["target_input"]["revision"]), str(a["window_id"]),
            str(a["target_input"]["body_hash"]), items,
            policy["policy_revision"], "issued" if items else "issued_missing", ttl)
        expires = store.load_validation_receipt(receipt_id)["expires_at"]
    result = {**base, "status": status, "validation_receipt": receipt_id,
              "as_of": now.isoformat(), "expires_at": expires,
              "items": items, "rejected_count": rejected,
              "reason_code": reason_code}
    if missing:
        result["missing"] = missing
    store.complete_operation(principal.principal_id, op_key, result)
    return result


def _hash(text: str) -> str:
    import hashlib
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


# --------------------------------------------------------------- check

def check(principal, a: dict) -> dict:
    """纯本地版本/权限/政策校验（无检索、无 judge、无网络）。

    as-of 校验非跨服务锁：check→发送超过 max_receipt_age_ms 需重检。
    """
    import datetime as _dt
    now = _dt.datetime.now(_dt.timezone.utc)
    policy = surface_policy_snapshot()
    receipt = store.load_validation_receipt(str(a["validation_receipt"]))
    invalid = lambda code: {          # noqa: E731
        "valid": False, "as_of": now.isoformat(), "expires_at": None,
        "accepted_detail_refs": [], "reason_code": code}
    jp, reason = _surface_access_gates()
    if reason:
        return invalid(reason)
    if receipt is None or receipt["status"] not in ("issued", "issued_missing"):
        return invalid("DETAIL_REF_NOT_SEEN"
                       if receipt is None else "SURFACE_TARGET_CHANGED")
    if receipt["conversation_scope"] != str(a["conversation_scope"]):
        return invalid("SURFACE_SCOPE_DENIED")
    if (receipt["target_message_id"] != str(a["target_message_id"])
            or int(receipt["target_revision"]) != int(a["target_revision"])):
        return invalid("SURFACE_TARGET_MISMATCH")
    if receipt["window_id"] != str(a["window_id"]):
        return invalid("SURFACE_TARGET_CHANGED")
    if receipt["policy_revision"] != policy["policy_revision"]:
        return invalid("SURFACE_POLICY_CHANGED")
    if receipt["expires_at"] < now.isoformat():
        return invalid("SURFACE_TIMEOUT")

    accepted: list[str] = []
    grant_denied = False
    for item in receipt["items"]:
        if not (jp.get("allowed_data") or {}).get(judge_mod.candidate_grant(item.get("kind") or "event")):
            grant_denied = True
            continue
        if item.get("source_ref") and not cand_mod.source_evidence_current(item):
            continue
        if item.get("source_context_text") or item.get("raw_context_needs") or item.get("kind") == "source":
            from ..retrieval import raw_access
            if (not raw_access.raw_search_authorized()
                    or not raw_access.judge_outbound_authorization(jp)[0]):
                grant_denied = True
                continue
        view = item.get("matched_memory")
        grants = jp.get("allowed_data") or {}
        words_granted = bool(grants.get(judge_mod.candidate_grant("words")))
        if view is not None and (not grants.get(judge_mod.candidate_grant("event"))
                                 or (view["our_words"] and not words_granted)):
            grant_denied = True
            continue
        with db.formal() as conn:
            conn.execute("BEGIN")
            if item.get("kind") == "source":
                cur = cand_mod.source_current_state(conn, str(item.get("source_id") or ""))
                if cur is not None and _hash(cur["text"]) == item["body_hash"]:
                    accepted.append(item["detail_ref"])
                continue
            if item.get("kind") == "words":
                word = cand_mod.words_current_state(conn, str(item.get("word_id") or ""))
                if word is None or _hash(word["quote_text"]) != item["body_hash"]:
                    continue
                if view is None:
                    accepted.append(item["detail_ref"])
                    continue
                if word["memory_id"] != item["memory_id"]:
                    continue
            try:
                cur = cand_mod.memory_current_state(conn, item["memory_id"],
                      include_words=words_granted if view is not None else None)
            except NotFound:
                continue
        if cur["content_version"] != item["memory_version"]:
            continue
        if item.get("kind") != "words" and _hash(cur["event_text"]) != item["body_hash"]:
            continue
        if view is not None:
            current = cur["bundle"]
            if current is None:
                continue
            if "mood_tags" not in view:
                # Existing receipts froze just text and words. Validate their
                # exact historical projection without inventing new fields.
                current["matched_memory"].pop("mood_tags", None)
                current["matched_memory"].pop("title", None)
            elif cur["memory_date"] != item["memory_date"] or cur["date_confidence"] != item["date_confidence"]:
                continue
            if any(current[key] != item[key] for key in current):
                continue
        accepted.append(item["detail_ref"])
    if not accepted and receipt["status"] != "issued_missing":
        return invalid("SURFACE_OUTBOUND_NOT_GRANTED" if grant_denied else "SURFACE_VERSION_STALE")
    age_ms = max(1, int(config.SURFACE_MAX_RECEIPT_AGE_MS))
    expires = (_dt.datetime.now(_dt.timezone.utc)
               + _dt.timedelta(milliseconds=age_ms)).isoformat()
    return {"valid": True, "as_of": now.isoformat(), "expires_at": expires,
            "accepted_detail_refs": accepted, "reason_code": None}


# --------------------------------------------------------------- detail

def detail_read(principal, a: dict) -> dict:
    page = memory_detail.read_page(principal, a)
    if a.get("view") == "model":
        from ..memory.model_projection import detail_view
        # Resolve history labels from the complete private snapshot, not just
        # this page. Never expose bare supersedes IDs or mislabel an old version.
        snap = store.load_detail_snapshot_by_ref(memory_detail.snapshot_key(str(a["detail_ref"]), a.get("section"))) or {}
        historical = {r.get("supersedes") for p in snap.get("pages", [])
                      for r in (p.get("sections", {}).get("recollections") or [])
                      if isinstance(r, dict) and r.get("supersedes")}
        out = detail_view(page, historical)
        # F4d：source-only 深读页身份（kind=source）穿透投影——模型/前端
        # 需区分"来源消息"与记忆桶页
        if page.get("kind"):
            out["kind"] = page["kind"]
        section = a.get("section")
        if section in ("source", "relations") and page.get("section_status", {}).get(section) == "empty":
            out[section] = []
        return out
    return page
