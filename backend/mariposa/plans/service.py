"""计划（§11.1 / spec_v2 R12、D05、§7.2；2026-11-27 日历统一映射裁定）。

计划与事件桶彼此独立；v1.7 阶段：未终态 plan → WIDE；done/cancelled
于状态变更当天直接进入 CORE（无 20 日到期，阅读不续期）。
2026-11-27 定稿：
- plan_versions.due_at 是唯一权威业务 DDL（支持 YYYY-MM-DD 全天日期或带时区 ISO 时刻）；
- plans.due_date 保持旧终态生命周期兼容职责，不作业务 DDL；
- 新建必填有效 DDL，更新不可清空，历史无 DDL 计划仍可访问/完成/取消/编辑正文；
- 终态切换（含 done <-> cancelled）精确维护 completed_at / abandoned_at / terminal_date / terminal_revision。
"""
from __future__ import annotations

import re
import uuid
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from .. import audit, biztime, config, db
from ..canonical import canonical_hash
from ..errors import Forbidden, NotFound

STATES = {"planned", "active", "waiting", "blocked", "done", "cancelled"}
OPEN_STATES = {"active", "waiting", "blocked"}
TERMINAL_STATES = {"done": "completed_at", "cancelled": "abandoned_at"}
ORIGIN_TRIGGERS = frozenset({"chat", "direct", "heartbeat", "autonomous", "unknown"})
EXCLUDED_CALENDAR_ORIGINS = frozenset({"heartbeat", "autonomous"})

_UNSET = object()
_BUSINESS_TZ_NAME = "Asia/Shanghai"
_BUSINESS_TZ = ZoneInfo(_BUSINESS_TZ_NAME)
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TZ_DATETIME_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T(\d{2}):(\d{2})(?::(\d{2})(?:\.\d{1,6})?)?(Z|z|([+-])(\d{2}):(\d{2}))$"
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_timezone(tzname: str | None) -> str:
    if tzname is None:
        return _BUSINESS_TZ_NAME
    if not isinstance(tzname, str) or not tzname.strip():
        raise Forbidden("timezone 必须是非空 IANA 时区名", code="INVALID_TIMEZONE")
    cleaned = tzname.strip()
    try:
        ZoneInfo(cleaned)
    except Exception:
        raise Forbidden(f"非法时区：{cleaned}", code="INVALID_TIMEZONE", got=cleaned)
    return cleaned


def _tz_of(v) -> str:
    raw = v["timezone"]
    if raw:
        try:
            ZoneInfo(raw)
            return raw
        except Exception:
            pass
    return _BUSINESS_TZ_NAME


def _terminal_anchors(now: str, tzname: str) -> dict:
    """终结自然日（v1.7：终态 plan 状态变更当天即 CORE；本列仅历史留痕）。"""
    try:
        ZoneInfo(tzname)
    except Exception:
        tzname = _BUSINESS_TZ_NAME
    t_date = biztime.local_date(now, tzname)
    return {"terminal_date": t_date.isoformat()}


def _parse_single_due(raw: str, *, field_name: str = "due_at") -> dict:
    """严格校验单个 DDL 值：支持 YYYY-MM-DD（全天）或带显式时区 offset 的 ISO 时刻。"""
    if not isinstance(raw, str):
        raise Forbidden(
            f"{field_name} 必须是日期（YYYY-MM-DD）或带时区的 ISO 日期时间",
            code="INVALID_DUE_AT", field=field_name,
        )
    s = raw.strip()
    if not s:
        raise Forbidden(f"{field_name} 不能为空", code="DUE_AT_REQUIRED", field=field_name)
    if _DATE_ONLY_RE.match(s):
        try:
            d = date.fromisoformat(s)
        except ValueError:
            raise Forbidden(
                f"{field_name} 不是真实存在的日历日期：{s}",
                code="INVALID_DUE_AT", field=field_name, got=s,
            )
        if d.isoformat() != s:
            raise Forbidden(
                f"{field_name} 必须为严格的 YYYY-MM-DD 格式：{s}",
                code="INVALID_DUE_AT", field=field_name, got=s,
            )
        return {
            "due_at": s,
            "deadline_date": s,
            "due_precision": "date",
            "all_day": True,
            "utc_dt": None,
        }
    m = _TZ_DATETIME_RE.match(s)
    if not m:
        raise Forbidden(
            f"{field_name} 必须是 YYYY-MM-DD 或带显式时区的 ISO 日期时间（不接受无时区时刻）：{s}",
            code="INVALID_DUE_AT", field=field_name, got=s,
        )
    if m.group(5) is not None:
        off_h, off_m = int(m.group(6)), int(m.group(7))
        if not (0 <= off_h <= 23 and 0 <= off_m <= 59):
            raise Forbidden(
                f"{field_name} 时区偏移非法（小时须 00..23、分钟须 00..59）：{s}",
                code="INVALID_DUE_AT", field=field_name, got=s,
            )
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        raise Forbidden(
            f"{field_name} 不是合法的日期时间：{s}",
            code="INVALID_DUE_AT", field=field_name, got=s,
        )
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise Forbidden(
            f"{field_name} 缺少时区偏移，拒绝默猜时区：{s}",
            code="INVALID_DUE_AT", field=field_name, got=s,
        )
    # 业务日恒按 Asia/Shanghai 换算（不受执行机/MARIPOSA_TZ 影响）
    local_day = dt.astimezone(_BUSINESS_TZ).date().isoformat()
    return {
        "due_at": s,
        "deadline_date": local_day,
        "due_precision": "datetime",
        "all_day": False,
        "utc_dt": dt.astimezone(timezone.utc),
    }


def normalize_due_at(
    due_at=_UNSET,
    *,
    date_end=_UNSET,
    all_day=_UNSET,
    required: bool = True,
) -> dict | None:
    """唯一 DDL 规范化入口（§5.2-5.4）。

    - 仅支持 plan_versions.due_at 为权威字段；
    - 显式传 due_at=None/空串时在别名归一前即拒绝（绝不静默回退到 date_end）；
    - 兼容旧调用方仅传 date_end 时显式归一到 due_at；
    - 同时传 due_at 与 date_end 时校验表示同一上海截止日，否则报 DUE_AT_CONFLICT；
    - 显式传入 all_day 且与 due_at 精度矛盾时明确报 ALL_DAY_CONFLICT（缺省不覆盖）。
    """
    if due_at is not _UNSET and (
        due_at is None or (isinstance(due_at, str) and not due_at.strip())
    ):
        raise Forbidden(
            "计划截止日期 due_at 不能为空，且不允许显式清空",
            code="DUE_AT_REQUIRED",
            field="due_at",
        )
    if date_end is not _UNSET and due_at is _UNSET and (
        date_end is None or (isinstance(date_end, str) and not date_end.strip())
    ):
        raise Forbidden(
            "计划截止日期 date_end 不能为空，且不允许显式清空",
            code="DUE_AT_REQUIRED",
            field="date_end",
        )
    has_due = due_at is not _UNSET
    has_end = date_end is not _UNSET and date_end is not None and (
        not isinstance(date_end, str) or bool(date_end.strip())
    )

    if not has_due and not has_end:
        if required:
            raise Forbidden(
                "计划必须提供明确的截止日期 due_at（YYYY-MM-DD 或带时区 ISO 日期时间）",
                code="DUE_AT_REQUIRED",
            )
        return None

    parsed_due = _parse_single_due(due_at, field_name="due_at") if has_due else None
    parsed_end = _parse_single_due(date_end, field_name="date_end") if has_end else None

    if parsed_due is not None and parsed_end is not None:
        if parsed_due["deadline_date"] != parsed_end["deadline_date"]:
            raise Forbidden(
                "due_at 与兼容字段 date_end 指向不同的上海截止日，请统一只传 due_at",
                code="DUE_AT_CONFLICT",
                due_at_date=parsed_due["deadline_date"],
                date_end_date=parsed_end["deadline_date"],
            )
        if (parsed_due["due_precision"] == "datetime"
                and parsed_end["due_precision"] == "datetime"
                and parsed_due["utc_dt"] != parsed_end["utc_dt"]):
            raise Forbidden(
                "due_at 与 date_end 指向不同的精确截止时刻",
                code="DUE_AT_CONFLICT",
            )
        if parsed_due["due_precision"] == "date" and parsed_end["due_precision"] == "datetime":
            raise Forbidden(
                "due_at（全天日期）与 date_end（精确时刻）精度冲突，请统一用 due_at",
                code="DUE_AT_CONFLICT",
            )
        chosen = parsed_due
    else:
        chosen = parsed_due if parsed_due is not None else parsed_end

    if all_day is not _UNSET and all_day is not None:
        if not isinstance(all_day, bool):
            raise Forbidden("all_day 必须是布尔值", code="INVALID_ARGUMENT")
        if chosen["due_precision"] == "date" and all_day is False:
            raise Forbidden(
                "日期精度 due_at（YYYY-MM-DD）为全天有效，与 all_day=false 冲突",
                code="ALL_DAY_CONFLICT",
            )
        if chosen["due_precision"] == "datetime" and all_day is True:
            raise Forbidden(
                "带时刻的 due_at 与 all_day=true 冲突",
                code="ALL_DAY_CONFLICT",
            )
    return chosen


def parse_stored_due(due_at: str | None) -> dict | None:
    """只读解析已落库的 plan_versions.due_at；非法/无时区/缺失返回 None（不猜日期）。"""
    if not due_at or not isinstance(due_at, str) or not due_at.strip():
        return None
    try:
        return _parse_single_due(due_at, field_name="due_at")
    except Forbidden:
        return None


def describe_due(
    due_at: str | None,
    *,
    state: str,
    completed_at: str | None = None,
    abandoned_at: str | None = None,
    now_utc: datetime | None = None,
) -> dict:
    """从唯一权威 due_at 派生前端与日历需要的只读字段（§4.4 / §5.2 / §6.5）。"""
    parsed = parse_stored_due(due_at)
    if parsed is None:
        return {
            "deadline_date": None,
            "due_precision": None,
            "deadline_missing": True,
            "all_day": False,
            "overdue": False,
            "completion_timing": None,
        }
    tz = _BUSINESS_TZ
    ref_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    today_sh = ref_now.astimezone(tz).date().isoformat()
    deadline_date = parsed["deadline_date"]
    precision = parsed["due_precision"]

    is_terminal = state in TERMINAL_STATES
    if is_terminal:
        overdue = False
    elif precision == "date":
        # 全天有效：次自然日才算逾期未完成（§5.2）
        overdue = today_sh > deadline_date
    else:
        overdue = ref_now > parsed["utc_dt"]

    timing = None
    if state == "done" and completed_at:
        comp_utc = biztime.parse_ts(completed_at).astimezone(timezone.utc)
        comp_day = comp_utc.astimezone(tz).date().isoformat()
        if comp_day < deadline_date:
            timing = "early"
        elif comp_day > deadline_date:
            timing = "late"
        elif precision == "datetime" and comp_utc > parsed["utc_dt"]:
            timing = "same_day_late"
        else:
            timing = "on_time"
    elif state == "cancelled" and abandoned_at:
        canc_utc = biztime.parse_ts(abandoned_at).astimezone(timezone.utc)
        canc_day = canc_utc.astimezone(tz).date().isoformat()
        if canc_day < deadline_date:
            timing = "early"
        elif canc_day > deadline_date:
            timing = "late"
        elif precision == "datetime" and canc_utc > parsed["utc_dt"]:
            timing = "same_day_late"
        else:
            timing = "on_time"

    return {
        "deadline_date": deadline_date,
        "due_precision": precision,
        "deadline_missing": False,
        "all_day": parsed["all_day"],
        "overdue": overdue,
        "completion_timing": timing,
    }


def _normalize_origin(origin_trigger: str | None) -> str:
    return origin_trigger if origin_trigger in ORIGIN_TRIGGERS else "unknown"


def create(principal_id: str, title: str, content: str | None = None,
           state: str = "planned", starts_at: str | None = None,
           due_at=_UNSET,
           date_start: str | None = None, date_end=_UNSET,
           timezone_name: str | None = None, all_day=_UNSET,
           weight: str | None = None, link_memory_ids: list[str] | None = None,
           *, origin_trigger: str | None = None) -> dict:
    with db.formal() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            result = create_in_tx(
                conn, principal_id, title, content, state, starts_at, due_at,
                date_start, date_end, timezone_name, all_day, weight, link_memory_ids,
                origin_trigger=origin_trigger)
            conn.execute("COMMIT")
            return result
        except Exception:
            conn.execute("ROLLBACK")
            raise


def create_in_tx(conn, principal_id: str, title: str, content: str | None = None,
                 state: str = "planned", starts_at: str | None = None,
                 due_at=_UNSET,
                 date_start: str | None = None, date_end=_UNSET,
                 timezone_name: str | None = None, all_day=_UNSET,
                 weight: str | None = None, link_memory_ids: list[str] | None = None,
                 *, now: str | None = None,
                 origin_trigger: str | None = None) -> dict:
    """Create a plan using the caller's formal write transaction."""
    if not title or not str(title).strip():
        raise Forbidden("plan title required")
    if state not in STATES:
        raise Forbidden(f"invalid state: {state}")
    norm = normalize_due_at(due_at, date_end=date_end, all_day=all_day, required=True)
    assert norm is not None
    canon_due = norm["due_at"]
    derived_end = norm["deadline_date"]
    derived_all_day = norm["all_day"]
    origin = _normalize_origin(origin_trigger)

    pid = f"plan_{uuid.uuid4().hex[:10]}"
    now = now or _now()
    tzname = _validate_timezone(timezone_name)
    stored_tz = tzname if timezone_name is not None else None
    anchors = _terminal_anchors(now, tzname) if state in TERMINAL_STATES else {}
    version_payload = {"title": title, "content": content, "state": state,
                       "starts_at": starts_at, "due_at": canon_due,
                       "date_start": date_start, "date_end": derived_end,
                       "weight": weight}
    conn.execute(
        "INSERT INTO plans(id, current_version_no, state, created_at,"
        " updated_at, completed_at, terminal_date, due_date,"
        " policy_timezone, terminal_revision, origin_trigger)"
        " VALUES(?,1,?,?,?,?,?,?,?,?,?)",
        (pid, state, now, now,
         now if state == "done" else None,
         anchors.get("terminal_date"), anchors.get("due_date"),
         tzname, 1 if state in TERMINAL_STATES else 0, origin))
    if state == "cancelled":
        conn.execute(
            "UPDATE plans SET completed_at=NULL, abandoned_at=? WHERE id=?",
            (now, pid))
    conn.execute(
        "INSERT INTO plan_versions(plan_id, version_no, title, content, state,"
        " starts_at, due_at, date_start, date_end, timezone, all_day, weight,"
        " payload_hash, created_by, created_at)"
        " VALUES(?,1,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (pid, title, content, state, starts_at, canon_due, date_start,
         derived_end, stored_tz, int(derived_all_day), weight,
         canonical_hash(version_payload), principal_id, now))
    for mid in link_memory_ids or []:
        exists = conn.execute(
            "SELECT 1 FROM memories WHERE memory_id=?", (mid,)).fetchone()
        if not exists:
            raise NotFound("linked memory not found", memory_id=mid)
        conn.execute(
            "INSERT OR IGNORE INTO plan_memory_links(link_id,"
            " plan_id, memory_id) VALUES(?,?,?)",
            (f"pml_{uuid.uuid4().hex[:16]}", pid, mid))
    audit.record(conn, "plan.changed", principal_id, resource_id=pid,
                 resource_version=1,
                 payload={"action": "create", "state": state,
                          "due_at": canon_due, "origin_trigger": origin})
    return {
        "plan_id": pid,
        "version": 1,
        "state": state,
        "due_at": canon_due,
        "deadline_date": norm["deadline_date"],
        "due_precision": norm["due_precision"],
        "origin_trigger": origin,
    }


def _current(conn, plan_id: str):
    row = conn.execute("SELECT * FROM plans WHERE id=?", (plan_id,)).fetchone()
    if row is None:
        raise NotFound("plan not found", plan_id=plan_id)
    v = conn.execute(
        "SELECT * FROM plan_versions WHERE plan_id=? AND version_no=?",
        (plan_id, row["current_version_no"])).fetchone()
    return row, v


def update(principal_id: str, plan_id: str, expected_version: int, **changes) -> dict:
    """版本冲突保护：expected_version != current -> VERSION_CONFLICT。

    2026-11-27 裁定（§5.5 / §6.3-6.4）：
    - 缺席 due_at/date_end 保留现值（含历史无 DDL 计划，允许继续完成/取消/改正文）；
    - 显式传 due_at=None/空串 或清空 date_end → 拒绝 DUE_AT_REQUIRED；
    - 非终态→done/cancelled：落对应终结时间并清另一终结时间，更新 terminal_date 与 terminal_revision+1；
    - done <-> cancelled 互换：清旧时间、落新终结时间，更新 terminal_date 与 terminal_revision+1；
    - 同终态重复保存（done→done / cancelled→cancelled）：锚点与时间不动；
    - 终态→活跃：清除全部终结锚点与旧 due_date，推进 terminal_revision；
    - 仅改标题/正文/DDL（状态不变）：不触碰终结时间。
    """
    with db.formal() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row, v = _current(conn, plan_id)
            if row["current_version_no"] != expected_version:
                raise Forbidden("plan version conflict",
                                code="VERSION_CONFLICT",
                                expected=expected_version,
                                current=row["current_version_no"])
            new_state = changes.get("state", v["state"])
            if new_state not in STATES:
                raise Forbidden(f"invalid state: {new_state}")

            due_supplied = "due_at" in changes
            end_supplied = "date_end" in changes
            all_day_supplied = "all_day" in changes

            if due_supplied or end_supplied:
                raw_due = changes["due_at"] if due_supplied else _UNSET
                raw_end = changes["date_end"] if end_supplied else _UNSET
                raw_all_day = changes["all_day"] if all_day_supplied else _UNSET
                # 显式传 null / 空串清空 DDL → 拒绝（§5.5）
                norm = normalize_due_at(
                    raw_due, date_end=raw_end, all_day=raw_all_day, required=True
                )
                assert norm is not None
                new_due = norm["due_at"]
                new_end = norm["deadline_date"]
                new_all_day = int(norm["all_day"])
            else:
                new_due = v["due_at"]
                parsed_existing = parse_stored_due(new_due)
                new_end = parsed_existing["deadline_date"] if parsed_existing else v["date_end"]
                if all_day_supplied and changes["all_day"] is not None:
                    if parsed_existing is not None:
                        normalize_due_at(new_due, all_day=changes["all_day"], required=True)
                    new_all_day = int(bool(changes["all_day"]))
                else:
                    new_all_day = int(parsed_existing["all_day"]) if parsed_existing else v["all_day"]

            old_due_parsed = parse_stored_due(v["due_at"])
            new_due_parsed = parse_stored_due(new_due)

            merged = {
                "title": changes.get("title", v["title"]),
                "content": changes.get("content", v["content"]),
                "state": new_state,
                "starts_at": changes.get("starts_at", v["starts_at"]),
                "due_at": new_due,
                "date_start": changes.get("date_start", v["date_start"]),
                "date_end": new_end,
                "weight": changes.get("weight", v["weight"]),
            }
            new_version = row["current_version_no"] + 1
            now = _now()
            if "timezone" in changes and changes["timezone"] is not None:
                tzname = _validate_timezone(changes["timezone"])
                stored_tz = tzname
            else:
                tzname = _tz_of(v)
                stored_tz = v["timezone"]
            old_state = v["state"]
            was_terminal = old_state in TERMINAL_STATES
            now_terminal = new_state in TERMINAL_STATES
            plans_update: dict = {"state": new_state}
            if not was_terminal and now_terminal:
                anchors = _terminal_anchors(now, tzname)
                plans_update.update({
                    "completed_at": now if new_state == "done" else None,
                    "abandoned_at": now if new_state == "cancelled" else None,
                    "terminal_date": anchors["terminal_date"],
                    "policy_timezone": tzname,
                    "terminal_revision": row["terminal_revision"] + 1,
                })
            elif was_terminal and now_terminal and old_state != new_state:
                # §6.3c/d & §6.4：done <-> cancelled 互换清除旧终结时间并落新终结时间
                anchors = _terminal_anchors(now, tzname)
                plans_update.update({
                    "completed_at": now if new_state == "done" else None,
                    "abandoned_at": now if new_state == "cancelled" else None,
                    "terminal_date": anchors["terminal_date"],
                    "policy_timezone": tzname,
                    "terminal_revision": row["terminal_revision"] + 1,
                })
            elif was_terminal and not now_terminal:
                # 明确重启执行：取消旧终结周期；只有状态更新能到这里
                plans_update.update({
                    "completed_at": None, "abandoned_at": None,
                    "terminal_date": None, "due_date": None,
                    "terminal_revision": row["terminal_revision"] + 1,
                })
            # was_terminal and now_terminal and old_state == new_state：重复操作锚点不动

            sets = ", ".join(f"{k}=?" for k in plans_update)
            conn.execute(
                "INSERT INTO plan_versions(plan_id, version_no, title, content, state,"
                " starts_at, due_at, date_start, date_end, timezone, all_day, weight,"
                " payload_hash, created_by, created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (plan_id, new_version, merged["title"], merged["content"],
                 merged["state"], merged["starts_at"], merged["due_at"],
                 merged["date_start"], merged["date_end"], stored_tz,
                 new_all_day, merged["weight"], canonical_hash(merged),
                 principal_id, now))
            conn.execute(
                f"UPDATE plans SET current_version_no=?, updated_at=?, {sets}"
                " WHERE id=?",
                (new_version, now, *plans_update.values(), plan_id))
            audit.record(conn, "plan.changed", principal_id, resource_id=plan_id,
                         resource_version=new_version,
                         payload={"action": "update", "state": new_state,
                                  "terminal_transition":
                                   f"{old_state}->{new_state}"
                                   if (was_terminal or now_terminal) and old_state != new_state else None})
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    affected_dates = []
    if old_due_parsed:
        affected_dates.append(old_due_parsed["deadline_date"])
    if new_due_parsed and new_due_parsed["deadline_date"] not in affected_dates:
        affected_dates.append(new_due_parsed["deadline_date"])
    return {
        "plan_id": plan_id,
        "version": new_version,
        "state": merged["state"],
        "due_at": merged["due_at"],
        "deadline_date": new_due_parsed["deadline_date"] if new_due_parsed else None,
        "previous_deadline_date": old_due_parsed["deadline_date"] if old_due_parsed else None,
        "affected_dates": affected_dates,
    }


def _row_origin(row) -> str:
    keys = row.keys() if hasattr(row, "keys") else ()
    if "origin_trigger" in keys and row["origin_trigger"] in ORIGIN_TRIGGERS:
        return row["origin_trigger"]
    return "unknown"


def get(conn, plan_id: str, *, include_links: bool = False,
        now_utc: datetime | None = None) -> dict:
    """读取计划详情：纯只读，不写任何终结字段（plan 阅读永不续期）。"""
    row, v = _current(conn, plan_id)
    due_meta = describe_due(
        v["due_at"],
        state=v["state"],
        completed_at=row["completed_at"],
        abandoned_at=row["abandoned_at"],
        now_utc=now_utc,
    )
    out = {
        "plan_id": plan_id,
        "version": row["current_version_no"],
        "title": v["title"],
        "content": v["content"],
        "state": v["state"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "origin_trigger": _row_origin(row),
        "starts_at": v["starts_at"],
        "due_at": v["due_at"],
        "deadline_date": due_meta["deadline_date"],
        "due_precision": due_meta["due_precision"],
        "deadline_missing": due_meta["deadline_missing"],
        "overdue": due_meta["overdue"],
        "completion_timing": due_meta["completion_timing"],
        "date_start": v["date_start"],
        "date_end": due_meta["deadline_date"] if due_meta["deadline_date"] is not None else v["date_end"],
        "timezone": _tz_of(v),
        "all_day": due_meta["all_day"] if not due_meta["deadline_missing"] else bool(v["all_day"]),
        "weight": v["weight"],
        "completed_at": row["completed_at"],
        "abandoned_at": row["abandoned_at"],
        "terminal_date": row["terminal_date"],
        "due_date": row["due_date"],
        "terminal_revision": row["terminal_revision"],
        "forgetting_note": "v1.7：完成/放弃当天即进入 CORE；查看不续期",
    }
    if include_links:
        from ..memory import our_words as ow_mod
        links = []
        for r in conn.execute(
            "SELECT l.link_id, l.plan_id, l.memory_id, m.memory_date, v.original_title,"
            " (SELECT count(*) FROM memory_source_bindings b WHERE b.memory_id=l.memory_id) AS source_count"
            " FROM plan_memory_links l"
            " LEFT JOIN memories m ON m.memory_id=l.memory_id"
            " LEFT JOIN memory_versions v ON v.memory_id=m.memory_id AND v.version_no=m.current_version_no"
            " WHERE l.plan_id=? ORDER BY l.link_id",
            (plan_id,),
        ):
            item = {
                "link_id": r["link_id"],
                "plan_id": r["plan_id"],
                "memory_id": r["memory_id"],
                "memory_date": r["memory_date"],
                "memory_title": r["original_title"],
                "source_count": r["source_count"] or 0,
            }
            try:
                words = ow_mod.list_for(r["memory_id"])
            except Exception:
                words = []
            if words:
                item["our_words"] = words
            links.append(item)
        out["links"] = links
    return out


def list_plans(states: list[str] | None = None, conn=None, *,
               missing_due_only: bool = False) -> list[dict]:
    """P1 复审（2026-10-02 接续）：conn 由 Bootstrap 同事务装配传入。"""
    if conn is not None:
        return _list_plans_on(conn, states, missing_due_only=missing_due_only)
    with db.formal() as c:
        return _list_plans_on(c, states, missing_due_only=missing_due_only)


def _list_plans_on(conn, states: list[str] | None = None, *,
                   missing_due_only: bool = False) -> list[dict]:
    if states:
        marks = ",".join("?" * len(states))
        rows = conn.execute(
            f"SELECT id FROM plans WHERE state IN ({marks}) ORDER BY updated_at DESC",
            tuple(states)).fetchall()
    else:
        rows = conn.execute(
            "SELECT id FROM plans ORDER BY updated_at DESC").fetchall()
    items = [get(conn, r["id"]) for r in rows]
    if missing_due_only:
        items = [p for p in items if p["deadline_missing"]]
    return items


def _local_date_string(anchor: str) -> str:
    """时间戳锚（可带 offset/无 offset/纯日期）→ 固定上海业务自然日。"""
    try:
        dt = datetime.fromisoformat(anchor.replace("Z", "+00:00"))
    except ValueError:
        return anchor[:10]
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_BUSINESS_TZ).date().isoformat()


def bootstrap_plans(now_local_date, upcoming_days: int = 3,
                    conn=None) -> list[dict]:
    """v2 开窗计划池（BOOT-08/PLAN-06；§5.10 与规范化 due_at 对齐）。

    - active/waiting/blocked（进行中/需执行）全取；
    - planned：显式 starts_at/date_start 或规范化 deadline_date 在 0..upcoming_days
      或逾期（< today）时纳入；不把 date_end 作为独立 fallback；
    - done/cancelled 不进开窗（终态计划在日历另行可见）。
    """
    from datetime import timedelta
    horizon = (now_local_date + timedelta(days=upcoming_days)).isoformat()
    _BOOT_KEYS = (
        "plan_id", "version", "title", "content", "state",
        "starts_at", "due_at", "deadline_date", "date_start", "date_end",
        "timezone", "all_day", "weight", "overdue",
    )

    def _compact(item: dict) -> dict:
        return {k: item[k] for k in _BOOT_KEYS if k in item}

    out = []
    for p in list_plans(conn=conn):
        if p["state"] in OPEN_STATES:
            out.append(_compact(p))
        elif p["state"] == "planned":
            anchors = []
            if p.get("starts_at"):
                anchors.append(_local_date_string(p["starts_at"]))
            if p.get("date_start"):
                anchors.append(_local_date_string(p["date_start"]))
            if p.get("deadline_date"):
                anchors.append(p["deadline_date"])
            if not anchors:
                continue
            if min(anchors) <= horizon:
                out.append(_compact(p))
    return out


def unlinked_plan_buckets(limit: int = 50, after: str | None = None, conn=None) -> dict:
    """§7.1：历史带 plan 分类但无有效 plan_memory_links 的桶（PLAN_MAPPING_GAP 同源入口，支持续查）。"""
    limit = max(1, min(int(limit or 50), 200))

    def _run(c):
        total = c.execute(
            "SELECT count(*) FROM memories m"
            " WHERE m.visibility='active'"
            " AND EXISTS (SELECT 1 FROM memory_categories mc WHERE mc.memory_id=m.memory_id AND mc.category='plan')"
            " AND NOT EXISTS (SELECT 1 FROM plan_memory_links l WHERE l.memory_id=m.memory_id)"
        ).fetchone()[0]
        rows = c.execute(
            "SELECT m.memory_id, m.memory_date, m.created_at, v.original_title AS title"
            " FROM memories m"
            " JOIN memory_versions v ON v.memory_id=m.memory_id AND v.version_no=m.current_version_no"
            " WHERE m.visibility='active'"
            " AND EXISTS (SELECT 1 FROM memory_categories mc WHERE mc.memory_id=m.memory_id AND mc.category='plan')"
            " AND NOT EXISTS (SELECT 1 FROM plan_memory_links l WHERE l.memory_id=m.memory_id)"
            " AND m.memory_id > ?"
            " ORDER BY m.memory_id ASC LIMIT ?",
            (after or "", limit + 1),
        ).fetchall()
        page = [dict(r) for r in rows[:limit]]
        next_cursor = page[-1]["memory_id"] if len(rows) > limit and page else None
        return {
            "total": total,
            "items": page,
            "next_cursor": next_cursor,
            "has_more": next_cursor is not None,
        }

    if conn is not None:
        return _run(conn)
    with db.formal() as c:
        return _run(c)


def calendar(period: str, after: str | None = None, limit: int = 50,
             origin_group: str = "normal", conn=None,
             now_utc: datetime | None = None) -> dict:
    """§3.5 / §5 / §11.7：按规范化 due_at（上海自然日）读取计划月计数与日分页。

    - 包含所有状态（含 done/cancelled），不复用 bootstrap_plans；
    - 排除 origin_trigger IN ('heartbeat', 'autonomous')；
    - 区分已确认正常来源（chat/direct）与待核实历史来源（unknown）；
    - 先轻量筛选与分页，再仅对当页计划装配关联详情（P2-2）；
    - 同时暴露 missing_due_count（待补计划日期）与 unlinked_plan_buckets_count（待补计划关联）。
    """
    try:
        datetime.strptime(period, "%Y-%m" if len(period) == 7 else "%Y-%m-%d")
    except ValueError:
        raise Forbidden("无效日历日期", code="INVALID_ARGUMENT")
    if origin_group not in ("normal", "unverified"):
        raise Forbidden("origin_group 必须是 normal 或 unverified", code="INVALID_ARGUMENT")
    limit = max(1, min(int(limit or 50), 200))

    def _run(c):
        rows = c.execute(
            "SELECT p.id, p.origin_trigger, v.due_at"
            " FROM plans p"
            " JOIN plan_versions v ON v.plan_id=p.id AND v.version_no=p.current_version_no"
            " ORDER BY p.id ASC"
        ).fetchall()
        missing_due = 0
        unlinked_cnt = unlinked_plan_buckets(limit=1, conn=c)["total"]

        if len(period) == 7:
            day_buckets: dict[str, dict[str, int]] = {}
            prefix = period + "-"
            for r in rows:
                origin = _row_origin(r)
                if origin in EXCLUDED_CALENDAR_ORIGINS:
                    continue
                parsed = parse_stored_due(r["due_at"])
                if parsed is None:
                    missing_due += 1
                    continue
                dd = parsed["deadline_date"]
                if not dd.startswith(prefix):
                    continue
                slot = day_buckets.setdefault(dd, {"total": 0, "unverified": 0})
                if origin == "unknown":
                    slot["unverified"] += 1
                else:
                    slot["total"] += 1
            days = [
                {"date": d, "total": v["total"], "unverified": v["unverified"]}
                for d, v in sorted(day_buckets.items())
            ]
            return {
                "days": days,
                "missing_due_count": missing_due,
                "unlinked_plan_buckets_count": unlinked_cnt,
            }

        normal_ids: list[str] = []
        unverified_ids: list[str] = []
        for r in rows:
            origin = _row_origin(r)
            if origin in EXCLUDED_CALENDAR_ORIGINS:
                continue
            parsed = parse_stored_due(r["due_at"])
            if parsed is None:
                missing_due += 1
                continue
            if parsed["deadline_date"] != period:
                continue
            if origin == "unknown":
                unverified_ids.append(r["id"])
            else:
                normal_ids.append(r["id"])

        pool_ids = normal_ids if origin_group == "normal" else unverified_ids
        if after:
            pool_ids = [pid for pid in pool_ids if pid > after]
        page_ids = pool_ids[:limit]
        next_cursor = page_ids[-1] if len(pool_ids) > limit and page_ids else None
        page = [get(c, pid, include_links=True, now_utc=now_utc) for pid in page_ids]
        return {
            "date": period,
            "origin_group": origin_group,
            "items": page,
            "next_cursor": next_cursor,
            "has_more": next_cursor is not None,
            "unverified_count": len(unverified_ids),
            "missing_due_count": missing_due,
            "unlinked_plan_buckets_count": unlinked_cnt,
        }

    if conn is not None:
        return _run(conn)
    with db.formal() as c:
        return _run(c)


def normalize_legacy_date_end_in_tx(conn) -> dict:
    """§5.9 复审 P1-3：复用唯一权威 parse_stored_due，将历史 due_at IS NULL 且含合法
    date_end（全天 YYYY-MM-DD 或带时区 ISO 时刻）的 plan_versions 归一到 due_at，
    保留原精度；仅含 starts_at 或非法/无时区值保持 due_at IS NULL（待补）。
    幂等，可在任意已跑过 v45 的库上安全重复执行。
    """
    rows = conn.execute(
        "SELECT plan_id, version_no, date_end FROM plan_versions"
        " WHERE due_at IS NULL AND date_end IS NOT NULL"
    ).fetchall()
    converted = 0
    skipped = 0
    for r in rows:
        parsed = parse_stored_due(r["date_end"])
        if parsed is None:
            skipped += 1
            continue
        conn.execute(
            "UPDATE plan_versions SET due_at=?, date_end=?, all_day=?"
            " WHERE plan_id=? AND version_no=? AND due_at IS NULL",
            (parsed["due_at"], parsed["deadline_date"], int(parsed["all_day"]),
             r["plan_id"], r["version_no"]),
        )
        converted += 1
    return {"converted": converted, "skipped": skipped}


def audit_legacy_plan_dates(conn) -> dict:
    """§5.9：只读盘点历史计划日期形态（用于 dry-run 报告，不写库）。"""
    rows = conn.execute(
        "SELECT p.id, p.created_at, p.origin_trigger, v.due_at, v.date_end, v.starts_at, v.date_start"
        " FROM plans p JOIN plan_versions v ON v.plan_id=p.id AND v.version_no=p.current_version_no"
    ).fetchall()
    report = {
        "total": len(rows),
        "valid_due_at": 0,
        "valid_due_at_with_date_end_diff": 0,
        "only_date_end_convertible": 0,
        "only_start_date": 0,
        "missing_or_invalid_due": 0,
        "missing_created_at": 0,
        "origin_counts": {},
    }
    for r in rows:
        o = r["origin_trigger"] if "origin_trigger" in r.keys() else "unknown"
        report["origin_counts"][o] = report["origin_counts"].get(o, 0) + 1
        if not r["created_at"]:
            report["missing_created_at"] += 1
        p_due = parse_stored_due(r["due_at"])
        p_end = parse_stored_due(r["date_end"])
        if p_due is not None:
            report["valid_due_at"] += 1
            if p_end is not None and p_end["deadline_date"] != p_due["deadline_date"]:
                report["valid_due_at_with_date_end_diff"] += 1
        elif p_end is not None:
            report["only_date_end_convertible"] += 1
        elif r["starts_at"] or r["date_start"]:
            report["only_start_date"] += 1
            report["missing_or_invalid_due"] += 1
        else:
            report["missing_or_invalid_due"] += 1
    return report


def correct_memory_link(principal_id: str, link_id: str,
                        correction_action: str, note: str | None = None,
                        replacement: dict | None = None,
                        conn=None) -> dict:
    """Plan↔Memory 链接纠错（§P-R02/§5.5 Plan）。

    Plan 状态变化从不解绑（P-R01）——本函数是唯一的链接退出路径。
    最后一条错误链接可纠正；桶仍带 plan 分类时阶段读取按既定
    PLAN_MAPPING_GAP 暴露（不伪装终态/自动改分类）。
    """
    from .. import db as _db
    from ..errors import Forbidden, NotFound
    from ..relations.corrections import record_correction
    if correction_action not in ("remove_wrong_binding",
                                 "replace_wrong_binding"):
        raise Forbidden("correction_action must be remove_wrong_binding/"
                        "replace_wrong_binding")
    if correction_action == "remove_wrong_binding" and replacement:
        raise Forbidden("remove_wrong_binding 不接受 replacement（移除"
                        "语义；改绑请用 replace_wrong_binding）",
                        code="INVALID_ARGUMENT")
    if correction_action == "replace_wrong_binding" and not replacement:
        raise Forbidden("replace_wrong_binding 必须携带完整 replacement"
                        "（plan_id/memory_id）——缺新关系的替换即解绑",
                        code="INVALID_ARGUMENT")

    def _do(conn):
        row = conn.execute(
            "SELECT * FROM plan_memory_links WHERE link_id=?",
            (link_id,)).fetchone()
        if row is None:
            raise NotFound("plan link not found", link_id=link_id)
        conn.execute("DELETE FROM plan_memory_links WHERE link_id=?",
                     (link_id,))
        replacement_id = None
        if replacement:
            new_plan = replacement.get("plan_id", "")
            new_mem = replacement.get("memory_id", row["memory_id"])
            if not conn.execute("SELECT 1 FROM plans WHERE id=?",
                                (new_plan,)).fetchone():
                raise NotFound("plan not found", plan_id=new_plan)
            if not conn.execute("SELECT 1 FROM memories WHERE memory_id=?",
                                (new_mem,)).fetchone():
                raise NotFound("memory not found", memory_id=new_mem)
            dup = conn.execute(
                "SELECT link_id FROM plan_memory_links WHERE plan_id=?"
                " AND memory_id=?", (new_plan, new_mem)).fetchone()
            if dup:
                replacement_id = dup["link_id"]
            else:
                import uuid as _u
                replacement_id = f"pml_{_u.uuid4().hex[:16]}"
                conn.execute(
                    "INSERT INTO plan_memory_links(link_id, plan_id,"
                    " memory_id) VALUES(?,?,?)",
                    (replacement_id, new_plan, new_mem))
        cid = record_correction(
            conn, domain="plan_link", original_instance_id=link_id,
            endpoint_a=row["plan_id"], endpoint_b=row["memory_id"],
            original_meta={},
            original_created_by=None, original_created_at=None,
            corrected_by=principal_id, note=note,
            replacement_instance_id=replacement_id)
        return {"correction_id": cid, "removed_link_id": link_id,
                "replacement_link_id": replacement_id,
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
