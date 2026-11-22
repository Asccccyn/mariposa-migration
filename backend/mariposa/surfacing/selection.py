"""surface 严格选择 v5：按用途选证据（SOL_RECALL_REFACTOR 2026-10-30）。

- 只消费 contract.admit 的 outcome：CONFIRMED_*（serves_purpose 确认）
  才能当赢家；分数只排序已准入者（R35 不变）。
- 歧义门按用途改造（旧 v2 的三处全局拒绝退役）：
  * 同分区 UNKNOWN 竞争者不再一票弃权——related/非定位场景下未知候选
    不能全盘否定已合格结果；
  * ≥2 个不同桶合格不再自动 SURFACE_EVENT_AMBIGUOUS——只有当它们
    **都被 identity_anchored**（用户在定位某次指定事件且各自锚定）时
    才是真实对象歧义；
  * related 允许多个互补合格证据一起入选（预算内），single 只取一份
    够用的证据（"讲件开心小事"不要求全库唯一）。
- 跨分区同一 resource_ref 的赢家合并为一条（分区只是竞争域）。
- 选定后发现已覆盖/超预算/已修订/复核失败：该条零注入，不退第二名
  （R34 不变）。
"""
from __future__ import annotations

from .. import config
from . import contract
from .candidates import candidate_key, verified_raw_context


def choose_winners(groups: list[dict], assessments: list[dict],
                   pool: list[dict],
                   plan: dict | None = None,
                   locked_refs: set[tuple[str, str]] | None = None) -> tuple[list[dict], dict]:
    """按 Sol plan 的 breadth 选择证据规模，返回 (winners, abstain)。

    breadth=single：每个分区至多一份证据；仅当同分区出现**多个被锚定的
    不同桶**（真实定位歧义）时弃权该分区。breadth=related：同分区所有
    合格互补证据都保留，未知竞争者不否决；总量由 related 预算裁剪
    （排序后取前 N，不虚构"只有 N 件历史"）。

    locked_refs（SOL_R31/R04）：原文补查后的重选不得推翻已满足需要
    的赢家——锁定者原样保留（不重新竞争、不被预算裁掉、不因新来源
    候选高分让位）；竞争只对未满足需要的分区与候选开放。
    """
    by_ref = {candidate_key(c): c for c in pool}
    related = bool(plan and plan.get("breadth") == "related")
    budget = int((plan or {}).get("_related_budget")
                 or config.SURFACE_RELATED_DELIVERY_BUDGET)
    locked = set(locked_refs or ())
    abstain: dict[str, str] = {}
    winners: list[dict] = []
    for g in groups:
        ev = g["event_id"]
        assessed = [a for a in assessments if a["event_id"] == ev]
        if not assessed:
            abstain[ev] = "SURFACE_UNCERTAIN"
            continue
        pool_refs = {candidate_key(c) for c in _event_pool(pool, g)}
        relevant = [a for a in assessments if a["event_id"] == ev
                    and a["candidate_ref"] in pool_refs]
        eligible = [a for a in relevant
                    if a["outcome"] in contract.CONFIRMED_OUTCOMES
                    and a.get("reason_code") != "TOPIC_CHANGED"]
        if not eligible:
            reasons = {a.get("reason_code") for a in relevant}
            abstain[ev] = ("SURFACE_NOT_RELEVANT_NOW"
                           if relevant and reasons == {"TOPIC_CHANGED"}
                           else "SURFACE_UNCERTAIN")
            continue

        if g.get("raw_context"):
            complete = [a for a in eligible
                        if verified_raw_context(by_ref[a["candidate_ref"]])]
            if complete:
                eligible = complete

        def sort_key(a):
            cand = by_ref[a["candidate_ref"]]
            return (-float(a.get("rank_signal") or 0.0),
                    -_evidence_priority(cand),
                    -int(bool(cand.get("event_text")
                              or cand.get("quote_text"))),
                    cand["resource_ref"])

        eligible = sorted(eligible, key=sort_key)
        if g.get("latest"):
            eligible.sort(key=lambda item: by_ref[item["candidate_ref"]].get("memory_date") or "",
                          reverse=True)
        # R04：该分区已有锁定赢家（补查前已满足的需要）→ 原样保留，
        # 不与补查新增候选重新竞争
        locked_here = [a for a in eligible
                       if (ev, a["candidate_ref"]) in locked]
        if locked_here:
            picked = locked_here
        elif g.get("latest"):
            picked = eligible[:1]
        elif related:
            # related：全部合格互补证据入选（跨分区去重后仍受总预算约束）
            picked = eligible
        else:
            # single：一份够用的证据。真实对象歧义 = 多个不同桶都被
            # 锚定为"用户正在定位的那一次"（此时无法确定选哪个）。
            anchored_refs = {a["candidate_ref"] for a in eligible
                             if a.get("identity_anchored")}
            if len(anchored_refs) > 1:
                abstain[ev] = "SURFACE_EVENT_AMBIGUOUS"
                continue
            picked = eligible[:1]
        for best in picked:
            cand = dict(by_ref[best["candidate_ref"]])
            cand["event_id"] = ev
            cand["judge_reason"] = best.get("reason_code")
            cand["judge_outcome"] = best["outcome"]
            cand["rank_signal"] = best.get("rank_signal")
            cand["identity_anchored"] = bool(best.get("identity_anchored"))
            checks = best.get("checks") or {}
            cand["context_parts"] = checks.get("context_parts") or []
            cand["participants_consistent"] = checks.get("participants_consistent")
            winners.append(cand)

    merged: list[dict] = []
    by_winner_ref: dict[str, dict] = {}
    for w in winners:
        ref = candidate_key(w)
        if ref in by_winner_ref:
            previous = by_winner_ref[ref]
            previous.setdefault("merged_event_ids", []).append(w["event_id"])
            previous["context_parts"] = sorted(set(previous["context_parts"]) | set(w["context_parts"]))
            continue
        by_winner_ref[ref] = w
        merged.append(w)
    if related and len(merged) > budget:
        # 预算裁剪（排序优先级已定）：锁定者永不裁掉，其余保留至预算；
        # 这是工程预算，不是"历史只有 N 件"的业务裁定（docs/02 §4）
        locked_keys = {key for _, key in locked}
        kept = [w for w in merged if candidate_key(w) in locked_keys]
        for w in merged:
            if len(kept) >= budget:
                break
            if candidate_key(w) not in locked_keys:
                kept.append(w)
        merged = kept
    return merged, abstain


def _event_pool(pool: list[dict], group: dict) -> list[dict]:
    hyp = set(group.get("hypothesis_ids") or [])
    return [c for c in pool
            if hyp & set(c.get("hypotheses") or [])]


def _evidence_priority(cand: dict) -> int:
    """明确证据优先：authored_event > approved_summary > 无。

    生产证据条目键名是 evidence_kind（retrieval/evidence.make_evidence）；
    旧实现读 kind 使本并列打破从未生效——兼容两种键名。
    """
    ev = cand.get("evidence") or []
    kinds = {(e.get("evidence_kind") or e.get("kind"))
             for e in ev if isinstance(e, dict)}
    if "authored_event" in kinds:
        return 2
    if "approved_summary" in kinds:
        return 1
    return 0


def wire_estimate_bytes(w: dict) -> int:
    """E 最终投影的近似计量（R1/R3，裁定 2026-11-03：跨线统一 UTF-8
    bytes，量的是最终投影对象——NOTICE+JSON 包装+正文）。

    按 E 端 renderAugmentation 同形估算：{memory_ref,kind,date,
    speaker,text}，memory_ref 以短 handle 计，包装/NOTICE 以固定 256B
    常量计入（E 对整包只计一次 NOTICE，此处逐条保守偏高）。E 终检
    仍是权威；此估算只用于 M 侧按预算选完整条目，避免为注定装不下
    的条目付复核成本。"""
    import json as _json
    payload = {
        "memory_ref": "sf_" + "0" * 16,
        "kind": w.get("kind") or "event",
        "date": w.get("memory_date"),
        "speaker": (w.get("speaker")
                    if w.get("kind") in ("words", "source") else None),
        # Quote and source evidence carry only the selected neighboring lines.
        "text": w.get("quote_text") or w.get("event_text") or "",
    }
    parts = w.get("source_context_parts") or []
    context = [parts[i]["text"] for i in w.get("context_parts") or [] if i < len(parts)]
    if context:
        payload["context"] = "\n".join(context)
    return 256 + len(_json.dumps(
        payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def finalize_prepare(winners: list[dict], policy: dict,
                     delivery_budget_bytes: int | None = None) -> list[dict]:
    """prepare 出口过滤（不退补）：

    - 正文/引语超 max_event_body_bytes → 该条 skipped（SURFACE_BODY_
      LARGE），不改摘要/不换次优桶；words 证据按引语原文计；
    - 正文为空 → 该条 skipped；
    - R1（2026-11-03）：E 下发的本轮剩余投递预算（最终投影 bytes）内
      按序装完整条目；放不下的整条 skipped（SURFACE_BUDGET_NO_ROOM，
      不截断/不缩样），不占用预算，后续更小条目仍可入选。
    返回仍带 skipped_reason 字段的赢家列表（reason=None 表示入选）。
    """
    max_bytes = int(policy.get("max_event_body_bytes")
                    or config.SURFACE_MAX_EVENT_BODY_BYTES)
    budget_left = (int(delivery_budget_bytes)
                   if isinstance(delivery_budget_bytes, (int, float))
                   and int(delivery_budget_bytes) > 0 else None)
    for w in winners:
        body = w.get("quote_text") or w.get("event_text") or ""
        if not body:
            w["skipped_reason"] = "SURFACE_BODY_TOO_LARGE"
        elif len(body.encode("utf-8")) > max_bytes:
            w["skipped_reason"] = "SURFACE_BODY_TOO_LARGE"
        elif budget_left is not None and wire_estimate_bytes(w) > budget_left:
            w["skipped_reason"] = "SURFACE_BUDGET_NO_ROOM"
        else:
            if budget_left is not None:
                budget_left -= wire_estimate_bytes(w)
            w["skipped_reason"] = None
    return winners
