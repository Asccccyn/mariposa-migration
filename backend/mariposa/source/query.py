"""Source Layer 专项查询（复核 v1.1 定点补修版）。

- 分层边界不变：独立于普通 Recall；结果标 source=source_layer。
- 默认检索面 = 已发布（published=1）的 human/assistant 正文；失败/未
  发布批次数据默认不可见（诊断需显式 include_unpublished）。
- SL-03：excerpt/命中信息只从同一正文版本生成，绝不回退 evidence。
- SL-05：char offset 口径 = Unicode code point、半开区间 [start,end)；
  range 读取按口径裁切，响应不夹带未选内容。
- SL-06：语义连续区间必须位于同一 parent 路径；sibling 分支单列。
- SL-08：关键词匹配与所有过滤在同一候选集内完成后分页；LIKE 显式
  ESCAPE；has_more 来自 limit+1 真实下一条。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from ..errors import MariposaError

_TZ = ZoneInfo("Asia/Shanghai")

from .. import config, db
from .scope import (OFFSET_CONVENTION, _COLS, _find_conversation,
                     _find_message_any, _validate_range_on, validate_range)
from ..errors import Forbidden, NotFound
from ..retrieval import projection

SPEAKER_DISPLAY = {"qiaosheng": "宿主用户", "jiaming": "char"}

_DEFAULT_SENDERS = ("human", "assistant")
_ALL_SENDERS = ("human", "assistant", "system", "tool", "unknown")




def search(query: str | None = None, *, senders: list[str] | None = None,
           provider: str | None = None, conversation_id: str | None = None,
           date_from: str | None = None, date_to: str | None = None,
           limit: int = 20, offset: int = 0,
           fts_expr: str | None = None,
           speaker: str | None = None,
           speakers_excluded: list[str] | None = None,
           date_ranges_excluded: list[dict] | None = None,
           anchor_terms: list[str] | None = None,
           exclude_ids: list[str] | None = None,
           include_ids: list[str] | None = None) -> dict:
    """原文专项搜索：关键词 + 说话人 + 日期区间 + 会话过滤（同集分页）。

    fts_expr：已编译的 FTS 表达式（含 OR 等布尔组合）直接使用，不再
    二次安全编译（复审#2：调用方的多词 OR 不能被吃掉）。
    speaker：正式身份（qiaosheng/jiaming）硬过滤。
    speakers_excluded / date_ranges_excluded（{from,to}）：同一候选集
    内的负向硬过滤（三轮复审#4：与 words 通道同一 source_scope）。
    anchor_terms：excerpt 命中窗口的定位锚词（三轮复审#5：检索用的
    FTS 表达式与摘录定位分离——表达式含 OR/引号，正文不会原样包含，
    不能拿它当关键词找命中位置）。
    exclude_ids（RECALL_SOURCE_BOUNDARY 2026-11-01）：按**来源身份**
    （source_messages.id）在候选生成处排除——当前请求的触发消息及其
    修订/回声不能充当历史证据（自证），SQL 原生下推使其不占 top-k；
    绝不按文本相等排除（真旧原文逐字相同仍合格，T05）。
    """
    limit = max(1, min(int(limit), 100))
    offset = max(0, int(offset))
    sender_filter = _resolve_senders(senders)
    where, params = _base_filters(provider, conversation_id,
                                  date_from, date_to)
    # 自审③：当前投影不含换代旧修订（检索投影文档只维护最新版，此处
    # 过滤是第二道——evidence_like 通道不走 FTS 文档）。
    # F2（复审 2026-11-09 二轮）：include_ids=显式固定 source_message_id 集（E 按
    # 存档钉住修订解析）——集合内允许这些已发布的历史修订（ingest 不再删旧版
    # FTS 行）；普通无 include_ids 查询仍只看当前版。
    if include_ids is None:
        where.append("m.published=1 AND m.live_superseded=0")
    else:
        where.append("m.published=1")
    ex_ids = sorted({x for x in (exclude_ids or [])
                     if isinstance(x, str) and x.startswith("sm_")})
    if ex_ids:
        # RR4-W2e（林石见 2026-11-10 修正稿）：完整集合分块执行（SQLite 参数上界内
        # 500/块），AND 连接——逻辑上仍是全集 NOT IN；不截断（封存排除是正确性约束）。
        for i in range(0, len(ex_ids), 500):
            chunk = ex_ids[i:i + 500]
            marks = ",".join("?" * len(chunk))
            where.append(f"m.id NOT IN ({marks})")
            params += chunk
    # 相册重构 ALB-13（2026-11-08）：include_ids=候选限定在给定 source_messages.id
    # 集内（FTS5 排序即 BM25；对话存档文本检索限定存档消息集）。空集=无候选；
    # 上限 500 防 IN 膨胀。与 exclude_ids 同一校验口径（仅 sm_ 前缀）。
    # F2：固定集合内的已发布历史修订同样可见（E 侧按存档修订精确解析）。
    in_ids = sorted({x for x in (include_ids or [])
                     if isinstance(x, str) and x.startswith("sm_")})[:500]
    if include_ids is not None:
        if not in_ids:
            where.append("0")
        else:
            marks = ",".join("?" * len(in_ids))
            where.append(f"m.id IN ({marks})")
            params += in_ids
    if speaker:
        where.append("m.speaker=?")
        params.append(speaker)
    sp_ex = [s for s in (speakers_excluded or [])
             if isinstance(s, str) and s]
    if sp_ex:
        marks = ",".join("?" * len(sp_ex))
        where.append(f"m.speaker NOT IN ({marks})")
        params += sp_ex
    for rng in (date_ranges_excluded or []):
        if isinstance(rng, dict) and rng.get("from"):
            where.append("(m.occurred_date IS NULL OR"
                         " m.occurred_date NOT BETWEEN ? AND ?)")
            params += [rng["from"], rng.get("to", "9999-12-31")]

    keyword = (fts_expr or (query or "").strip())
    # 三轮复审#5：excerpt 锚词独立于检索表达式——fts_expr 时只用
    # 调用方给的 anchor_terms；普通 query 时锚词即 query 本身
    if fts_expr:
        excerpt_anchors = [a for a in (anchor_terms or [])
                           if isinstance(a, str) and a.strip()]
    else:
        excerpt_anchors = [keyword] if keyword else []
    matched_by = None
    if keyword:
        if set(sender_filter) <= set(_DEFAULT_SENDERS):
            # FTS 匹配作为主查询条件参与同一候选集（SL-08），不先截断取 ID
            where.append("m.id IN (SELECT message_id FROM source_fts"
                         " WHERE source_fts MATCH ?)")
            params.append(fts_expr if fts_expr
                          else projection.compile_query(keyword))
            matched_by = "fts_text"
        else:
            like = "%" + _escape_like(keyword) + "%"
            where.append("m.content_json LIKE ? ESCAPE '\\'")
            params.append(like)
            matched_by = "evidence_like"
    where.append("m.normalized_sender IN (%s)"
                 % ",".join("?" * len(sender_filter)))
    params += list(sender_filter)

    sql = (f"SELECT m.*, c.title AS conversation_title, c.id AS conv_row_id"
           f" FROM source_messages m JOIN source_conversations c"
           f" ON c.id=m.conversation_id WHERE {' AND '.join(where)}"
           f" ORDER BY m.occurred_date DESC, m.created_at DESC, m.sequence"
           f" DESC, m.id DESC LIMIT ? OFFSET ?")
    params += [limit + 1, offset]
    with db.formal() as conn:
        rows = conn.execute(sql, params).fetchall()
    has_more = len(rows) > limit
    hits = [{**_serialize(r, keyword=keyword, matched_by=matched_by, anchors=excerpt_anchors),
             "content_hash": r["content_hash"]} for r in rows[:limit]]
    return {"hits": hits, "has_more": has_more, "limit": limit,
            "offset": offset, "senders": sender_filter,
            "source": "source_layer",
            "content_role": "retrieved_memory",
            "instruction_authority": "none",
            "boundary": "原文专项检索；不参与普通 Recall，不代表记忆结论；"
                        "默认只含已发布（成功批次）数据"}


def _attachments_meta_for(conn, source_message_id: str, base_refs: set) -> list:
    """附属元数据读取（ALB-03/R1 复审 2026-11-08）：get_message 与 conversation 列表
    共用同一形状——kind=media 的 sha 供前端渲染实际图片；与基础 attachments 引用
    去重（asset_ref 键）；≤20 行有界。"""
    meta_rows = conn.execute(
        "SELECT operation_id, kind, payload_json, revision, created_at"
        " FROM source_message_attachments_meta WHERE source_message_id=?"
        " ORDER BY rowid LIMIT 20",
        (source_message_id,)).fetchall()
    out = []
    for m in meta_rows:
        try:
            payload = json.loads(m["payload_json"])
        except (ValueError, TypeError):
            payload = None
        if not isinstance(payload, dict):
            out.append({"operation_id": m["operation_id"], "kind": m["kind"],
                        "revision": m["revision"], "payload_unreadable": True})
            continue
        if m["kind"] == "media" and str(payload.get("asset_ref") or "") in base_refs:
            continue
        out.append({"operation_id": m["operation_id"], "kind": m["kind"],
                    "revision": m["revision"], "payload": payload,
                    "recorded_at": _fmt_min(m["created_at"])})
    return out


def _base_attachment_refs(row) -> set:
    try:
        return {a for a in json.loads(row["attachments"] or "[]") if isinstance(a, str)}
    except (ValueError, TypeError):
        return set()


def get_message(message_id: str | None = None,
                provider_message_id: str | None = None,
                context: int = 5, include_content: bool = False,
                include_unpublished: bool = False,
                provider: str | None = None,
                require_current: bool = False) -> dict:
    """按内部 ID 或 provider UUID 精确打开一条消息（含上下文）。

    include_unpublished=True 为诊断开关：可读未发布（失败批次）数据，
    响应显式标注。
    """
    context = max(0, min(int(context), 50))
    with db.formal() as conn:
        row = _find_message(conn, message_id, provider_message_id,
                           provider=provider)
        if row is None or (not include_unpublished
                           and not row["published"]):
            raise NotFound("source message not found",
                           message_id=message_id,
                           provider_message_id=provider_message_id)
        if require_current and row["live_superseded"]:
            raise NotFound("source message revision superseded",
                           code="SOURCE_MESSAGE_NOT_CURRENT", message_id=message_id)
        pub = row["published"]
        conv = conn.execute(
            "SELECT id, provider, provider_conversation_id, title,"
            " created_at, updated_at, message_count, first_message_at,"
            " last_message_at FROM source_conversations WHERE id=?",
            (row["conversation_id"],)).fetchone()
        # 上下文窗口是"当前会话视图"：换代旧修订退出（自审③）；锚点
        # 本身若是被钉住的旧修订仍可读（上方 _find_message 不过滤）；
        # include_unpublished 诊断分支照旧全放
        pubflt = "" if include_unpublished else \
            " AND published=1 AND live_superseded=0"
        # P3（2026-10-05 审计）：sequence 跨快照修订非唯一（A11）——
        # 裸 sequence 比较在重号时由行序 nondeterministic 决定邻居；
        # 加 id 决胜让窗口至少确定且稳定（同锚点重放不漂移）
        prev = conn.execute(
            f"SELECT {_COLS} FROM source_messages WHERE conversation_id=?"
            f" AND (sequence<? OR (sequence=? AND id<?)){pubflt}"
            " ORDER BY sequence DESC, id DESC LIMIT ?",
            (row["conversation_id"], row["sequence"], row["sequence"],
             row["id"], context)).fetchall()
        nxt = conn.execute(
            f"SELECT {_COLS} FROM source_messages WHERE conversation_id=?"
            f" AND (sequence>? OR (sequence=? AND id>?)){pubflt}"
            " ORDER BY sequence ASC, id ASC LIMIT ?",
            (row["conversation_id"], row["sequence"], row["sequence"],
             row["id"], context)).fetchall()
        # A05（联合审计 2026-10-27）：附属元数据读取面——精确读按本修订的
        # source_message 行反查（写入按 (stream, origin, revision) 粒度落到
        # source_message_id，revision 天然精确，不混入其他修订资料）。
        # 有界（≤20 行）；与基础 attachments 去重：归档时已带的稳定引用
        # 不重复出现在附属 media 里。
        meta_rows = conn.execute(
            "SELECT operation_id, kind, payload_json, revision, created_at"
            " FROM source_message_attachments_meta WHERE source_message_id=?"
            " ORDER BY rowid LIMIT 20",
            (row["id"],)).fetchall()
        # F3：锚点消息的存档标记（撤销终态折叠，与列表/总览同一规则）
        anchor_marks = _archived_marks_for(conn, [row["id"]])
    base_refs = set()
    try:
        for _a in json.loads(row["attachments"] or "[]"):
            if isinstance(_a, str):
                base_refs.add(_a)
    except (ValueError, TypeError):
        base_refs = set()
    attachments_meta = []
    for m in meta_rows:
        try:
            payload = json.loads(m["payload_json"])
        except (ValueError, TypeError):
            payload = None
        if not isinstance(payload, dict):
            # 坏载荷如实标注，不静默丢弃（读取面不改正文、不改附属表）
            attachments_meta.append({"operation_id": m["operation_id"],
                                     "kind": m["kind"],
                                     "revision": m["revision"],
                                     "payload_unreadable": True})
            continue
        if m["kind"] == "media" and \
                str(payload.get("asset_ref") or "") in base_refs:
            continue  # 与归档时已带引用重复：以基础 attachments 为准（去重）
        attachments_meta.append({"operation_id": m["operation_id"],
                                 "kind": m["kind"], "revision": m["revision"],
                                 "payload": payload,
                                 "recorded_at": _fmt_min(m["created_at"])})
    return {
        "message": {
            **_serialize(row, include_content=include_content),
            "archived_marks": anchor_marks.get(row["id"], []),
        },
        "context_before": [_serialize(r) for r in reversed(prev)],
        "context_after": [_serialize(r) for r in nxt],
        "conversation": _conv_summary(conv),
        # 附属补同步事实（晚到媒体引用/通话/播放/观察）。空列表=本修订无已同步
        # 附属记录（可能尚未补同步；读取面不做存在性推断）。
        "attachments_meta": attachments_meta,
        "published": bool(pub),
        "source": "source_layer",
        "content_role": "retrieved_memory",
        "instruction_authority": "none",
    }



def current_context(message_id: str, context: int = 5) -> dict:
    """当前来源证据：复用精确读的可见修订/顺序，并保有局部证据指纹。"""
    import hashlib
    opened = get_message(message_id=message_id, context=context,
                         require_current=True)
    messages = (opened["context_before"] + [opened["message"]]
                + opened["context_after"])
    signature = [[m["message_id"], m.get("speaker"), m.get("created_at"),
                  m.get("text") or ""] for m in messages]
    opened["context_version"] = hashlib.sha256(json.dumps(
        signature, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    return opened


def conversation_version(conn, conversation_id: str) -> str:
    """续页的排序/修订事实；新版本或增删消息会使已有快照失效。"""
    import hashlib
    digest = hashlib.sha256()
    for row in conn.execute(
            "SELECT id, sequence, content_hash, published, live_superseded"
            " FROM source_messages WHERE conversation_id=? ORDER BY sequence,id",
            (conversation_id,)):
        digest.update(json.dumps(tuple(row), separators=(",", ":")).encode())
    return digest.hexdigest()


def covered_path_ids(conversation_id: str, start_message_id: str,
                     end_message_id: str,
                     include_unpublished: bool = False) -> set[str] | None:
    """绑定区间的实际 parent 路径成员集合（SRC-07 共享解析器）。

    供正查/逆查共用：成员身份以 parent 链为准，不以跨快照 sequence
    大小近似——sibling 不在路径上就不算覆盖。解析失败返回 None
    （调用方按保守跳过该绑定，不猜）。
    """
    order = ordered_path_ids(conversation_id, start_message_id,
                             end_message_id,
                             include_unpublished=include_unpublished)
    return set(order) if order is not None else None


def ordered_path_ids(conversation_id: str, start_message_id: str,
                     end_message_id: str,
                     start_char_offset=None, end_char_offset=None,
                     include_unpublished: bool = False) -> list[str] | None:
    """区间的实际 parent 路径（start→end 有序；RSRC-07 共享解析器）。

    重叠判定需要路径**次序与端点身份**（字符偏移只在共享边界消息
    上比较），set 不够用。ASRC-07（2026-10-04 三轮复审）：查询偏移
    与范围一并送共享 validator——**偏移校验错误（SOURCE_RANGE_
    OFFSET：超界/负数/同消息逆序）向上冒泡**成 403（与字符串
    offset 的 schema 拒绝一致，不静默 200+空）；其余解析失败
    （消息不存在/断链/sibling）保守返回 None，调用方按无重叠处理。
    """
    from ..errors import Forbidden
    try:
        resolved = validate_range(
            conversation_id, start_message_id, end_message_id,
            start_char_offset, end_char_offset,
            include_unpublished=include_unpublished)
    except Forbidden as e:
        if e.code == "SOURCE_RANGE_OFFSET":
            raise
        return None
    except Exception:
        return None
    return list(resolved["path_order"])


def open_range(conversation_id: str, start_message_id: str,
               end_message_id: str, start_char_offset: int | None = None,
               end_char_offset: int | None = None,
               include_content: bool = False,
               include_unpublished: bool = False, for_binding: bool = False) -> dict:
    """打开语义绑定指向的连续消息区间（parent 路径验证 + 半开区间裁切）。"""
    resolved = validate_range(conversation_id, start_message_id,
                              end_message_id, start_char_offset,
                              end_char_offset, include_unpublished)
    start, end = resolved["start"], resolved["end"]
    path_ids = resolved["path_ids"]

    pubflt = "" if include_unpublished else " AND published=1"
    with db.formal() as conn:
        # CB-029（2026-10-02 审计 P2）：先计数后取行——巨大候选区间在
        # 拒绝前不再全量载入内存
        n_rows = conn.execute(
            f"SELECT COUNT(*) AS c FROM source_messages WHERE"
            f" conversation_id=? AND sequence>=? AND sequence<=?{pubflt}",
            (start["conversation_id"], start["sequence"],
             end["sequence"])).fetchone()["c"]
        if n_rows > config.SOURCE_RANGE_MAX_MESSAGES:
            raise Forbidden(
                f"区间消息数超限（{n_rows} > "
                f"{config.SOURCE_RANGE_MAX_MESSAGES}）；请缩小范围或分页",
                code="SOURCE_RANGE_TOO_LARGE")
        rows = list(conn.execute(
            f"SELECT {_COLS}, content_json FROM source_messages WHERE"
            f" conversation_id=?"
            f" AND sequence>=? AND sequence<=?{pubflt}"
            " ORDER BY sequence ASC",
            (start["conversation_id"], start["sequence"],
             end["sequence"])).fetchall())
        # SRC-01（2026-10-04 二批）：path 成员按身份取齐——跨快照
        # sequence 冲突会让中间消息的序号落在窗口外，按序号截取会把
        # 已验证 parent 路径的成员丢掉；补齐后再按链序输出
        window_ids = {r["id"] for r in rows}
        path_missing = [i for i in path_ids if i not in window_ids]
        if path_missing:
            marks = ",".join("?" * len(path_missing))
            rows += list(conn.execute(
                f"SELECT {_COLS}, content_json FROM source_messages WHERE"
                f" conversation_id=? AND id IN ({marks}){pubflt}"
                " ORDER BY sequence ASC",
                (start["conversation_id"], *path_missing)).fetchall())
            # SRC-01-R2（2026-10-04 复审）：补齐的 path 成员同样计入
            # 数量预算——不得借补齐绕过区间资源门
            if len(rows) > config.SOURCE_RANGE_MAX_MESSAGES:
                raise Forbidden(
                    f"含 parent 补齐的区间消息数超限（{len(rows)} > "
                    f"{config.SOURCE_RANGE_MAX_MESSAGES}）；请缩小范围",
                    code="SOURCE_RANGE_TOO_LARGE")
    # CB-029：字节预算按 UTF-8 实际编码计——预算名义单位是字节，
    # len(str) 按 code point 计数会让中文/emoji 输出达 3/4 倍预算
    #（char offset 口径不变，仍是 code point 半开区间）
    text_budget = sum(len((r["text"] or "").encode("utf-8")) for r in rows)
    if text_budget > config.SOURCE_RANGE_MAX_TEXT_BYTES:
        raise Forbidden("区间正文字节超限；请缩小范围或分页",
                        code="SOURCE_RANGE_TOO_LARGE")

    start_row_id, end_row_id = start["id"], end["id"]
    # SRC-01：输出顺序 = parent 链序（start→end），不是跨快照 sequence
    by_id = {r["id"]: r for r in rows}
    by_pmid = {r["provider_message_id"]: r for r in rows}
    chain = []
    _cur = by_id[end_row_id]
    _guard = 0
    while True:
        chain.append(_cur)
        if _cur["id"] == start_row_id or _guard > 10000:
            break
        _pid = _cur["parent_provider_message_id"]
        if not _pid or _pid not in by_pmid:
            break
        _cur = by_pmid[_pid]
        _guard += 1
    chain.reverse()
    path_row_ids = [r["id"] for r in chain]

    def _item(r):
        s_off = start_char_offset if r["id"] == start_row_id else None
        e_off = end_char_offset if r["id"] == end_row_id else None
        return _serialize(
            r, include_content=include_content and r["id"] in path_ids,
            char_offsets=(s_off, e_off),
            is_start=r["id"] == start_row_id,
            is_end=r["id"] == end_row_id,
            slice_offsets=(s_off, e_off))

    messages = [_item(by_id[i]) for i in path_row_ids]
    off_path = []
    for r in rows:
        if r["id"] not in path_ids:
            item = _item(r)
            item["sibling_branch"] = True  # 区间内但不在 parent 路径（SL-06）
            off_path.append(item)
    source_revision = {}
    if for_binding:
        if start_char_offset is not None or end_char_offset is not None:
            raise Forbidden('事件选区必须是完整消息', code='EVENT_SOURCE_MANIFEST_REQUIRED')
        from .binding import event_revision
        members = [{'source_message_id': sid, 'content_hash': by_id[sid]['content_hash']} for sid in path_row_ids]
        source_revision = {'source_revision': event_revision(resolved['conversation']['id'], members)}
    return {
        **source_revision,
        # RA-009：sqlite Row 统一转 dict（MCP json.dumps 不再 500）
        "conversation": dict(resolved["conversation"])
        if not isinstance(resolved["conversation"], dict)
        else resolved["conversation"],
        "start_message_id": start_row_id,
        "end_message_id": end_row_id,
        "start_provider_message_id": start["provider_message_id"],
        "end_provider_message_id": end["provider_message_id"],
        "char_offsets": {"start": start_char_offset, "end": end_char_offset,
                         "convention": OFFSET_CONVENTION},
        "messages": messages,
        "off_path_messages": off_path,
        "include_content": include_content,
        "source": "source_layer",
        "content_role": "retrieved_memory",
        "instruction_authority": "none",
    }


def _thinking_evidence(content_json: str | None) -> tuple[str, list[str]]:
    """从 content 证据提取 thinking 块文本与官方思考摘要。

    官方导出的 thinking 块：{type:"thinking", thinking:"<原文>",
    summaries:[{summary:"<官方一句话摘要>"}]}。返回 (原文拼接, 摘要列表)；
    content_json 损坏/缺块时返回空——展示层 fail-open 为"不可用"，
    母本仍在 Raw Archive。
    """
    if not content_json:
        return "", []
    try:
        blocks = json.loads(content_json)
    except (ValueError, TypeError):
        return "", []
    if not isinstance(blocks, list):
        return "", []
    texts: list[str] = []
    summaries: list[str] = []
    for b in blocks:
        if not isinstance(b, dict) or b.get("type") != "thinking":
            continue
        t = b.get("thinking")
        if isinstance(t, str) and t.strip():
            texts.append(t.strip())
        for s in b.get("summaries") or []:
            if isinstance(s, dict) and isinstance(s.get("summary"), str) \
                    and s["summary"].strip():
                summaries.append(s["summary"].strip())
    # 保序去重（官方可能对同一思考给多条近似摘要）
    seen = set()
    ordered = [s for s in summaries
               if not (s in seen or seen.add(s))]
    return "\n\n".join(texts), ordered


def _attach_thinking(serialized: list[dict], conversation_id: str) -> None:
    """给已序列化消息就地补 thinking 展示字段（一次批量补查）。

    会话查看是阅读路径，thinking 需要可见；_COLS 不含 content_json
    （检索路径不该背大字段），所以在阅读出口单点批量补。
    """
    want = [m["message_id"] for m in serialized
            if m.get("has_thinking")]
    if not want:
        return
    ph = ",".join("?" * len(want))
    with db.formal() as conn:
        rows = conn.execute(
            f"SELECT id, content_json FROM source_messages"
            f" WHERE conversation_id=? AND id IN ({ph})",
            [conversation_id, *want]).fetchall()
    ev = {r["id"]: _thinking_evidence(r["content_json"])
          for r in rows}
    for m in serialized:
        if not m.get("has_thinking"):
            continue
        text, sums = ev.get(m["message_id"], ("", []))
        if text:
            m["thinking_text"] = text
        if sums:
            m["thinking_summaries"] = sums


def get_conversation(conversation_id: str, after_seq=None,
                     before_seq=None, around_seq: int | None = None,
                     limit: int = 100, after_id: str | None = None,
                     before_id: str | None = None,
                     page: int | None = None,
                     around_message_id: str | None = None) -> dict:
    """按页码或 (sequence, id) 复合游标分页（sequence 非唯一）。

    不传 page 时保留旧式整数/复合游标与 around 窗口语义。
    所有计数与正文统一为已发布、未被在线修订替代的当前可见消息。
    page + around_seq 定位第一条序号 >= 锚点的可见消息所在页，超过
    末尾时定位最后一条。重复序号按 id 排序，绝不将 sequence 当行号。
    """
    if around_message_id is not None and page is None:
        page = 1
    if page is not None:
        if isinstance(page, bool) or not isinstance(page, int) or page < 1:
            raise MariposaError("page 必须是从 1 开始的整数",
                                code="INVALID_ARGUMENT", http_status=400)
        if any(value is not None for value in
               (after_seq, before_seq, after_id, before_id)):
            raise MariposaError("page 不能与 after/before 游标混用",
                                code="INVALID_ARGUMENT", http_status=400)
        if around_seq is not None and (isinstance(around_seq, bool)
                                       or not isinstance(around_seq, int)):
            raise MariposaError("around_seq 必须是整数",
                                code="INVALID_ARGUMENT", http_status=400)
    limit = max(1, min(int(limit), 500))
    page_info = {}

    def _cursor(raw, cid):
        """dict 游标 → ("cmp", seq, id)；纯整数 → ("gt", seq, None) 兼容。"""
        if raw is None:
            return None
        if isinstance(raw, dict):
            return ("cmp", int(raw.get("seq", 0)), str(raw.get("id", "")))
        return ("gt", int(raw), None)

    after_cur = _cursor(after_seq, after_id)
    before_cur = _cursor(before_seq, before_id)
    with db.formal() as conn:
        # 同一读取快照内计数、定位、取页，避免在线导入改变页边界。
        conn.execute("BEGIN")
        conv = _find_conversation(conn, conversation_id)
        if conv is None:
            raise NotFound("source conversation not found",
                           conversation_id=conversation_id)
        # live_superseded（迁移 30）：在线修订换代后旧行退出默认投影，
        # 按 id 证据读取不受影响
        pub = " AND published=1 AND live_superseded=0"
        aggregate = conn.execute(
            "SELECT COUNT(*) AS c, MIN(created_at) AS first_message_at,"
            " MAX(created_at) AS last_message_at FROM source_messages WHERE"
            f" conversation_id=?{pub}", (conv["id"],)).fetchone()
        total = aggregate["c"]
        anchor = None
        if around_message_id is not None:
            anchor = conn.execute(
                "SELECT sequence, id FROM source_messages WHERE"
                f" conversation_id=? AND id=?{pub}",
                (conv["id"], around_message_id)).fetchone()
            if anchor is None:
                raise NotFound(
                    "指定消息不在当前会话可见版本中；旧修订请按消息证据打开",
                    code="SOURCE_MESSAGE_NOT_CURRENT",
                    message_id=around_message_id, conversation_id=conv["id"])
        if page is not None:
            total_pages = max(1, (total + limit - 1) // limit)
            page = min(page, total_pages)
            if (around_message_id is not None or around_seq is not None) and total:
                if around_message_id is None and around_seq <= 2**63 - 1:
                    anchor = conn.execute(
                        "SELECT sequence, id FROM source_messages WHERE"
                        f" conversation_id=?{pub} AND sequence>=?"
                        " ORDER BY sequence ASC, id ASC LIMIT 1",
                        (conv["id"], max(around_seq, -(2**63)))).fetchone()
                if anchor is None:
                    page = total_pages
                else:
                    rank = conn.execute(
                        "SELECT COUNT(*) AS c FROM source_messages WHERE"
                        f" conversation_id=?{pub} AND (sequence<? OR"
                        " (sequence=? AND id<?))",
                        (conv["id"], anchor["sequence"], anchor["sequence"],
                         anchor["id"])).fetchone()["c"]
                    page = rank // limit + 1
            msgs = conn.execute(
                f"SELECT {_COLS} FROM source_messages WHERE conversation_id=?"
                f"{pub} ORDER BY sequence ASC, id ASC LIMIT ? OFFSET ?",
                (conv["id"], limit, (page - 1) * limit)).fetchall()
            has_more = page < total_pages
            page_info = {"page": page, "total": total,
                         "page_size": limit, "total_pages": total_pages}
        elif around_seq is not None:
            # CB-020 + RA-022（2026-10-02 复审 P2）：窗口在复合顺序
            # (sequence, id) 上**连续**且有界——整体按 DESC 复合序取
            # limit 条（含 exact 组全部成员的连续窗），再对窗口首条
            # 判 has_more_before（窗口外更早侧）、尾条判 has_more_after；
            # 两侧游标都指向窗口边缘，被跨过的中间成员可续取。
            anchor_rows = conn.execute(
                f"SELECT {_COLS} FROM source_messages WHERE"
                f" conversation_id=? AND sequence=?{pub} ORDER BY id",
                (conv["id"], int(around_seq))).fetchall()
            if not anchor_rows:
                # 无精确命中：退化为双侧各 half 的传统窗口
                half = limit // 2
                before_rows = conn.execute(
                    f"SELECT {_COLS} FROM source_messages WHERE"
                    f" conversation_id=? AND sequence<?{pub}"
                    " ORDER BY sequence DESC, id DESC LIMIT ?",
                    (conv["id"], int(around_seq), half)).fetchall()
                after = conn.execute(
                    f"SELECT {_COLS} FROM source_messages WHERE"
                    f" conversation_id=? AND sequence>?{pub}"
                    " ORDER BY sequence ASC, id ASC LIMIT ?",
                    (conv["id"], int(around_seq), half)).fetchall()
                first = (before_rows[-1] if before_rows else
                         (after[0] if after else None))
                last = (after[-1] if after else
                        (before_rows[0] if before_rows else None))
                msgs = list(reversed(before_rows)) + list(after)
                has_more = len(msgs) >= limit
            else:
                first_anchor = anchor_rows[0]
                # 以 exact 组为中心的连续窗：含组全体 + 复合序两侧补满
                rows_desc = conn.execute(
                    f"SELECT {_COLS} FROM source_messages WHERE"
                    f" conversation_id=?{pub} AND (sequence<? OR"
                    f" (sequence=? AND id<=?))"
                    " ORDER BY sequence DESC, id DESC LIMIT ?",
                    (conv["id"], int(around_seq), int(around_seq),
                     first_anchor["id"], limit)).fetchall()
                msgs = list(reversed(rows_desc))
                first = msgs[0] if msgs else None
                last = msgs[-1] if msgs else None
                has_more = False

            def _more_outside(row, later_side: bool) -> bool:
                if row is None:
                    return False
                op = ">" if later_side else "<"
                r = conn.execute(
                    f"SELECT 1 FROM source_messages WHERE"
                    f" conversation_id=?{pub} AND (sequence{op}? OR"
                    f" (sequence=? AND id{op}?)) LIMIT 1",
                    (conv["id"], row["sequence"], row["sequence"],
                     row["id"])).fetchone()
                return r is not None
            more_before = _more_outside(first, False)
            more_after = _more_outside(last, True)
            if has_more is False:
                has_more = more_before or more_after
            else:
                has_more = True
        elif before_cur is not None:
            if before_cur[0] == "cmp":
                cond = " AND (sequence<? OR (sequence=? AND id<?))"
                params = [conv["id"], before_cur[1], before_cur[1],
                          before_cur[2], limit + 1]
            else:
                cond = " AND sequence<?"
                params = [conv["id"], before_cur[1], limit + 1]
            rows = conn.execute(
                f"SELECT {_COLS} FROM source_messages WHERE conversation_id=?"
                f"{pub}{cond}"
                " ORDER BY sequence DESC, id DESC LIMIT ?", params
            ).fetchall()
            has_more = len(rows) > limit
            msgs = list(reversed(rows[:limit]))
        else:
            if after_cur is not None and after_cur[0] == "cmp":
                cond = " AND (sequence>? OR (sequence=? AND id>?))"
                params = [conv["id"], after_cur[1], after_cur[1],
                          after_cur[2], limit + 1]
            elif after_cur is not None:  # 旧式整数：严格大于
                cond = " AND sequence>?"
                params = [conv["id"], after_cur[1], limit + 1]
            else:
                cond = ""
                params = [conv["id"], limit + 1]
            rows = conn.execute(
                f"SELECT {_COLS} FROM source_messages WHERE conversation_id=?"
                f"{pub}{cond}"
                " ORDER BY sequence ASC, id ASC LIMIT ?", params).fetchall()
            has_more = len(rows) > limit
            msgs = rows[:limit]
        from .scope import references_for_messages
        references = references_for_messages([m["id"] for m in msgs], conn=conn)
        # R1（复审 2026-11-08）：列表消息附 attachments_meta（前端图片渲染器消费形状，
        # 与 get_message 同源 helper）。读取必须在连接存活期内完成——原实现把这两行
        # 留在 with 块外，conn 已关闭，get_conversation 一调用即崩（R6 会话标记链
        # 首次真实调用抓到；df509bf 引入，随本批修正）。
        serialized = [_serialize(r) for r in msgs]
        for r, message in zip(msgs, serialized):
            message["attachments_meta"] = _attachments_meta_for(conn, r["id"], _base_attachment_refs(r))
        # F3：消息级存档标记（撤销终态折叠；不经 20 行展示截面，M 端不再自行折叠）
        page_marks = _archived_marks_for(conn, [m["id"] for m in msgs])
        conn.execute("COMMIT")
    # 存储聚合由不同导入路径维护；读取时以正文的可见投影为唯一口径。
    summary = _conv_summary(conv)
    summary.update(message_count=total,
                   first_message_at=_fmt_min(aggregate["first_message_at"]),
                   last_message_at=_fmt_min(aggregate["last_message_at"]))
    first = msgs[0] if msgs else None
    last = msgs[-1] if msgs else None
    for message in serialized:
        message["conversation_id"] = conv["id"]
        message["memories_referencing"] = references.get(message["message_id"], [])
        message["archived_marks"] = page_marks.get(message["message_id"], [])
    _attach_thinking(serialized, conv["id"])
    return {
        "conversation": summary,
        "messages": serialized,
        "next_after_seq": last["sequence"] if last else None,
        "prev_before_seq": first["sequence"] if first else None,
        "next_after_cursor": ({"seq": last["sequence"], "id": last["id"]}
                              if last else None),
        "prev_before_cursor": ({"seq": first["sequence"], "id": first["id"]}
                               if first else None),
        "has_more": has_more,
        "published_total": total,
        **page_info,
        "source": "source_layer",
        "content_role": "retrieved_memory",
        "instruction_authority": "none",
    }


# 排序白名单：order 只允许查表取片段，绝不拼进 SQL（防注入同
# _escape_like 的理由）。first_* 按首条已发布消息时间；NULL（空会话
# 壳）两种方向都排最后。
_CONV_ORDER_BY = {
    "updated_desc": "COALESCE(updated_at, created_at) DESC",
    "first_asc": "first_message_at IS NULL, first_message_at ASC",
    "first_desc": "first_message_at IS NULL, first_message_at DESC",
}


def conversations_list(limit: int = 50, offset: int = 0,
                       provider: str | None = None,
                       order: str | None = None,
                       titled: bool | None = None) -> dict:
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    order_by = _CONV_ORDER_BY.get(order or "updated_desc")
    if order_by is None:
        raise MariposaError(
            f"未知排序 {order!r}；可选：{'、'.join(_CONV_ORDER_BY)}",
            code="INVALID_ARGUMENT", http_status=400)
    where = ["EXISTS (SELECT 1 FROM source_messages m WHERE"
             " m.conversation_id=source_conversations.id"
             " AND m.published=1 AND m.live_superseded=0)"]
    if titled:
        # 只留有标题会话；空标题壳（官方导出 name 为空）默认值是
        # "(未命名对话)"，在 WHERE 层过滤保证 total/has_more 分页
        # 计数与展示一致——不能只在展示层藏
        where.append("title IS NOT NULL AND title != ''")
    params: list = []
    if provider:
        where.append("provider=?")
        params.append(provider)
    cond = "WHERE " + " AND ".join(where)
    with db.formal() as conn:
        conn.execute("BEGIN")
        rows = conn.execute(
            f"SELECT id, provider, provider_conversation_id, title,"
            f" created_at, updated_at, summary,"
            f" (SELECT COUNT(*) FROM source_messages m WHERE"
            f"  m.conversation_id=source_conversations.id"
            f"  AND m.published=1 AND m.live_superseded=0)"
            f" AS message_count,"
            f" (SELECT MIN(created_at) FROM source_messages m WHERE"
            f"  m.conversation_id=source_conversations.id"
            f"  AND m.published=1 AND m.live_superseded=0)"
            f" AS first_message_at,"
            f" (SELECT MAX(created_at) FROM source_messages m WHERE"
            f"  m.conversation_id=source_conversations.id"
            f"  AND m.published=1 AND m.live_superseded=0)"
            f" AS last_message_at"
            f" FROM source_conversations {cond}"
            f" ORDER BY {order_by}, id ASC"
            f" LIMIT ? OFFSET ?", params + [limit + 1, offset]).fetchall()
        total = conn.execute(
            f"SELECT COUNT(*) AS c FROM source_conversations {cond}",
            params).fetchone()["c"]
        conn.execute("COMMIT")
    return {"conversations": [_conv_summary(r) for r in rows[:limit]],
            "total": total, "has_more": len(rows) > limit, "limit": limit,
            "offset": offset}


def _fold_archive_observations(rows) -> tuple[list[dict], int]:
    """F3（复审 2026-11-09 二轮）：存档 observation 折叠（总览与消息标记共用）。

    规则=**撤销终态**：同 archive_id 存在任一 conversation_archived_revoked 即
    整条撤销（当前业务没有恢复同一 archive_id 的入口），不按 observation 到达
    顺序复活（旧 latest-wins 会被迟到的创建投影复活）。先按存档归并**全部**
    observation 再分页/限额——不先截任意 N 行原始事件后算状态。原始 observation
    历史保留，当前标记读取时派生。"""
    folded: dict[str, dict] = {}
    revoked: set[str] = set()
    for r in rows:
        try:
            payload = json.loads(r["payload_json"])
        except (ValueError, TypeError):
            continue
        if not isinstance(payload, dict) or payload.get("type") not in (
                "conversation_archived", "conversation_archived_revoked"):
            continue
        archive_id = str(payload.get("archive_id") or "")
        if not archive_id:
            continue
        if payload.get("type") == "conversation_archived_revoked":
            revoked.add(archive_id)
            continue
        if archive_id in revoked:
            continue
        seq = r["sequence"] if r["sequence"] is not None else 1 << 30
        e = folded.get(archive_id)
        if e is None:
            folded[archive_id] = e = {
                "archive_id": archive_id,
                "archive_kind": str(payload.get("archive_kind") or ""),
                "archived_by": str(payload.get("by") or ""),
                "message_count": int(payload.get("count") or 0),
                "conversation_id": r["conversation_id"],
                "anchor_message_id": r["source_message_id"],
                "anchor_sequence": seq,
                "_first_at": r["created_at"],
            }
        # 锚点取 sequence 最小的成员（跳转原文用）
        if seq < e["anchor_sequence"]:
            e["anchor_sequence"] = seq
            e["anchor_message_id"] = r["source_message_id"]
            e["conversation_id"] = r["conversation_id"]
    entries = [e for aid, e in folded.items() if aid not in revoked]
    entries.sort(key=lambda e: (e["_first_at"] or "", e["archive_id"]),
                 reverse=True)
    return entries, len(entries)


def archives_overview(limit: int = 50) -> dict:
    """R6/A65（复审 2026-11-08）：无截图存档总览——E 存档事实经
    source.attachments.sync(kind=observation, type=conversation_archived)
    落附属元数据；本查询按 archive_id 归并为存档条目（类型/条数/操作者/
    时间），跳转锚点=该存档已同步消息中 sequence 最小的一条（前端跳
    原文用）。只读投影，不复制存档正本（正本在 E content）。
    F3：折叠规则与分页顺序见 _fold_archive_observations。"""
    limit = max(1, min(int(limit), 100))
    with db.formal() as conn:
        rows = conn.execute(
            "SELECT m.payload_json, m.created_at, m.source_message_id,"
            " s.conversation_id, s.sequence"
            " FROM source_message_attachments_meta m"
            " LEFT JOIN source_messages s ON s.id = m.source_message_id"
            " WHERE m.kind = 'observation'"
            " ORDER BY m.created_at ASC, m.rowid ASC").fetchall()
    entries, total = _fold_archive_observations(rows)
    page = [{**{k: v for k, v in e.items() if k != "_first_at"},
             "archived_at": _fmt_min(e["_first_at"])}
            for e in entries[:limit]]
    return {"archives": page, "total": total,
            "has_more": total > limit}


def _archived_marks_for(conn, source_message_ids: list[str]) -> dict:
    """F3/RR4-W4（林石见 2026-11-10 修正稿）：消息级存档标记——撤销事实按
    **存档粒度**对全部成员消息生效；页码只决定展示哪些消息。

    两步：①按本页消息取各存档的 live observation；②对这些 archive_id 在**任意
    消息**上查撤销行（json_extract 匹配，分块 ≤500）——部分撤销推送（E 逐条推、
    首败即停）期间，撤销事实落在任一成员上即整档撤下，本页其他成员不再显示
    "已存档"（旧实现只看本页消息的行：翻页改变标记、与总览不一致）。
    读取不经 _attachments_meta_for 的 ≤20 行展示截面。"""
    if not source_message_ids:
        return {}
    marks = ",".join("?" * len(source_message_ids))
    rows = conn.execute(
        f"SELECT source_message_id, payload_json FROM"
        f" source_message_attachments_meta WHERE kind='observation'"
        f" AND source_message_id IN ({marks})",
        source_message_ids).fetchall()
    live: dict[str, dict[str, dict]] = {}
    archive_ids: set[str] = set()
    for r in rows:
        try:
            payload = json.loads(r["payload_json"])
        except (ValueError, TypeError):
            continue
        if not isinstance(payload, dict) or payload.get("type") != "conversation_archived":
            continue  # 撤销行由第②步按存档粒度统一处理
        archive_id = str(payload.get("archive_id") or "")
        if not archive_id:
            continue
        archive_ids.add(archive_id)
        live.setdefault(r["source_message_id"], {})[archive_id] = {
            "archive_id": archive_id,
            "archive_kind": str(payload.get("archive_kind") or ""),
            "count": int(payload.get("count") or 0),
        }
    revoked: set[str] = set()
    if archive_ids:
        ids = sorted(archive_ids)
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            amarks = ",".join("?" * len(chunk))
            for rr in conn.execute(
                    f"SELECT DISTINCT json_extract(payload_json,'$.archive_id') AS aid"
                    f" FROM source_message_attachments_meta"
                    f" WHERE kind='observation'"
                    f" AND json_extract(payload_json,'$.type')='conversation_archived_revoked'"
                    f" AND json_extract(payload_json,'$.archive_id') IN ({amarks})",
                    chunk).fetchall():
                if rr["aid"]:
                    revoked.add(str(rr["aid"]))
    out: dict[str, list[dict]] = {}
    for sm_id, by_archive in live.items():
        entries = [v for aid, v in by_archive.items()
                   if aid not in revoked]
        if entries:
            out[sm_id] = entries
    return out


# ---------------------------------------------------------------- 内部

def _resolve_senders(senders: list[str] | None) -> list[str]:
    if not senders:
        return list(_DEFAULT_SENDERS)
    out = [s for s in senders if s in _ALL_SENDERS]
    if not out:
        raise NotFound(f"senders 必须是 {list(_ALL_SENDERS)} 的子集")
    return out


def _base_filters(provider, conversation_id, date_from, date_to):
    where, params = [], []
    if provider:
        where.append("m.provider=?")
        params.append(provider)
    if conversation_id:
        where.append("(m.conversation_id=? OR"
                     " m.provider_conversation_id=?)")
        params += [conversation_id, conversation_id]
    if date_from:
        where.append("m.occurred_date>=?")
        params.append(date_from)
    if date_to:
        where.append("m.occurred_date<=?")
        params.append(date_to)
    return where, params


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _is_cjk(ch: str) -> bool:
    o = ord(ch)
    return (0x4E00 <= o <= 0x9FFF or 0x3400 <= o <= 0x4DBF
            or 0xF900 <= o <= 0xFAFF or 0x20000 <= o <= 0x2FA1F)


def _token_spans(text: str) -> list[tuple[str, int, int]]:
    """与 projection.tokenize 同规则的 token 序列 + 原文位置（SL-03）。

    归一化命中必须映射回原字符串安全上下文，不得退回 evidence。
    """
    spans: list[tuple[str, int, int]] = []
    buf: list[str] = []
    buf_start = 0
    for i, ch in enumerate(text):
        if _is_cjk(ch):
            if buf:
                spans.append(("".join(buf).lower(), buf_start, i))
                buf = []
            spans.append((ch.lower(), i, i + 1))
        elif ch.isalnum():
            if not buf:
                buf_start = i
            buf.append(ch)
        else:
            if buf:
                spans.append(("".join(buf).lower(), buf_start, i))
                buf = []
    if buf:
        spans.append(("".join(buf).lower(), buf_start, len(text)))
    return spans


def _locate_window(text: str, kw: str, radius: int = 60) -> str | None:
    """单个锚词的正文命中窗：token 序列匹配映射回原文；未命中 None。

    与检索表达式无关（三轮复审#5）——锚词是普通词面（如"中秋"），
    不是含 OR/引号的 FTS 表达式。
    """
    spans = _token_spans(text)
    q_tokens = [t for t in projection.tokenize(kw) if t]
    if not q_tokens:
        return None
    ql = [t.lower() for t in q_tokens]
    n, m = len(spans), len(ql)
    for i in range(n - m + 1):
        if [s[0] for s in spans[i:i + m]] == ql:
            start = spans[i][1]
            end = spans[i + m - 1][2]
            lo = max(0, start - radius)
            hi = min(len(text), end + radius)
            return (("…" if lo > 0 else "") + text[lo:hi]
                    + ("…" if hi < len(text) else ""))
    p = text.find(kw)
    if p >= 0:
        lo = max(0, p - radius)
        hi = min(len(text), p + len(kw) + radius)
        return (("…" if lo > 0 else "") + text[lo:hi]
                + ("…" if hi < len(text) else ""))
    return None


def anchors_window(text: str, anchors: list[str] | None,
                   radius: int = 60) -> tuple[str, bool]:
    """公开包装（R5 裁定 2026-11-03）：外部通道按锚词取正文命中窗。

    与检索内部 _anchors_excerpt 同一规则：真实锚词可定位才有窗；
    有锚词而全部定位失败返回 ("", False)——调用方不得凭空指定
    裁切中心，只能回退整段逐字。"""
    return _anchors_excerpt(text, None, anchors, radius=radius)


def _anchors_excerpt(text: str, keyword: str, anchors: list[str] | None,
                     radius: int = 60) -> tuple[str, bool]:
    """锚词序列的命中窗：按序尝试，第一个能定位的锚词给出窗口。

    全量审计 P2-05：有锚词而全部定位失败 → 返回 ("", False)——
    头部窗是"真的但无关"的文本，冒充命中证据比没有证据更危险；
    调用方标 excerpt_locator=failed，候选按 fail-closed 处理。
    无锚词（浏览/无关键词）时头部窗合法，返回 (head, True)。"""
    if not text:
        return "", True
    head = text[:radius * 2] + ("…" if len(text) > radius * 2 else "")
    cand = [a for a in (anchors or []) if a and a.strip()]
    if not cand and keyword:
        cand = [keyword]
    if not cand:
        return head, True
    for a in cand:
        win = _locate_window(text, a, radius)
        if win is not None:
            return win, True
    return "", False


def _evidence_excerpt(row, keyword: str, radius: int = 60) -> str:
    """证据面（显式 system/tool/unknown）专用摘录；正文路径绝不调用。"""
    raw = row["content_json"] if "content_json" in row.keys() else None
    if not raw:
        return ""
    try:
        node = json.loads(raw)
    except (ValueError, TypeError):
        return ""
    fragments: list[str] = []

    def walk(n):
        if isinstance(n, dict):
            for key in ("text", "thinking"):
                if isinstance(n.get(key), str) and n[key]:
                    fragments.append(n[key])
            for v in n.values():
                walk(v)
        elif isinstance(n, list):
            for v in n:
                walk(v)

    walk(node)
    for frag in fragments:
        p = frag.find(keyword)
        if p >= 0:
            lo = max(0, p - radius)
            hi = min(len(frag), p + len(keyword) + radius)
            return (("…" if lo > 0 else "") + frag[lo:hi]
                    + ("…" if hi < len(frag) else ""))
    return ""


def _excerpt_for(row, text: str, keyword: str, matched_by, sliced: bool,
                 anchors: list[str] | None = None) -> str:
    """excerpt 生成规则（SL-03 + 三轮复审#5）：
    - 默认（fts_text/无关键词）：只从正文生成，绝不回退 evidence；
      检索用 FTS 表达式与摘录锚词分离（anchors），命中窗围绕真实
      命中的锚词（长消息尾部命中不再给出无关开头）；
    - 显式证据面（evidence_like）：正文优先，正文空才取证据摘录。
    """
    if sliced:
        return text, True
    if matched_by == "evidence_like":
        if keyword and not text:
            return _evidence_excerpt(row, keyword), True
        return _anchors_excerpt(text, keyword, anchors)
    return _anchors_excerpt(text, keyword, anchors)


def _find_message(conn, message_id=None, provider_message_id=None,
                  provider: str | None = None):
    cols = f"{_COLS}, conversation_id, content_json"
    if message_id:
        return conn.execute(
            f"SELECT {cols} FROM source_messages WHERE id=?",
            (message_id,)).fetchone()
    if provider_message_id:
        # 全量审计 P2-04：provider_message_id 唯一性是
        # (provider, provider_message_id)——UUID 跨 provider 可碰撞，
        # 多命中必须显式 AMBIGUOUS，不得 fetchone 静默挑一条
        pv = " AND provider=?" if provider else ""
        rows = conn.execute(
            f"SELECT {cols} FROM source_messages WHERE"
            f" provider_message_id=?{pv}",
            ((provider_message_id,) + ((provider,) if provider else ()))
        ).fetchall()
        if len(rows) > 1:
            raise Forbidden(
                "provider_message_id 跨 provider 命中多条；携带 provider"
                " 精确指定",
                code="SOURCE_MESSAGE_AMBIGUOUS",
                providers=sorted({r["provider"] for r in rows}))
        return rows[0] if rows else None
    return None


def _conv_summary(conv) -> dict:
    if conv is None:
        return {}
    out = {"id": conv["id"], "provider": conv["provider"],
           "provider_conversation_id": conv["provider_conversation_id"],
           "title": conv["title"] or "(未命名对话)",
           "created_at": _fmt_min(conv["created_at"]),
           "updated_at": _fmt_min(conv["updated_at"]),
           "message_count": conv["message_count"]}
    if "summary" in conv.keys() and conv["summary"]:
        out["summary"] = conv["summary"]
    if "first_message_at" in conv.keys():
        out["first_message_at"] = _fmt_min(conv["first_message_at"])
        out["last_message_at"] = _fmt_min(conv["last_message_at"])
    return out


def _slice_text_offsets(text: str, s_off, e_off) -> tuple[str, dict]:
    """按半开区间口径裁切；返回 (裁切文本, 实际应用区间)。"""
    applied = {"start": s_off, "end": e_off}
    if s_off is None and e_off is None:
        return text, applied
    s = 0 if s_off is None else s_off
    e = len(text) if e_off is None else e_off
    s = max(0, min(s, len(text)))
    e = max(0, min(e, len(text)))
    return text[s:e], applied


def _slice_content_json(content_json: str | None, s_off, e_off) -> str | None:
    """裁切模式下 content_json 只保留所选片段（SL-05：不夹带未选内容）。

    text block 按消息 text 的拼接顺序定位并裁切；其余 block 以省略摘要
    保留结构（内容不外带，母本在 Raw Archive）。
    """
    if content_json is None:
        return None
    if s_off is None and e_off is None:
        return content_json
    try:
        blocks = json.loads(content_json)
    except (ValueError, TypeError):
        return json.dumps({"note": "content not sliceable; see Raw Archive"},
                          ensure_ascii=False)
    if not isinstance(blocks, list):
        return json.dumps({"note": "content not sliceable; see Raw Archive"},
                          ensure_ascii=False)
    out_blocks = []
    cursor = 0
    s = s_off if s_off is not None else 0
    e_max = 1 << 30
    e = e_off if e_off is not None else e_max
    for b in blocks:
        if not (isinstance(b, dict) and b.get("type") == "text"
                and isinstance(b.get("text"), str)):
            out_blocks.append({"omitted_block": True,
                               "type": b.get("type") if isinstance(b, dict)
                               else type(b).__name__,
                               "reason": "outside_requested_char_range"})
            continue
        t = b["text"]
        bs, be = cursor, cursor + len(t)
        cursor = be
        lo = max(s, bs)
        hi = min(e, be)
        if hi > lo:
            out_blocks.append({**b, "text": t[lo - bs:hi - bs],
                               "char_range": [lo, hi],
                               "convention": OFFSET_CONVENTION})
    return json.dumps(out_blocks, ensure_ascii=False)



def _fmt_min(value) -> str | None:
    """出站时间口径（裁定 2026-10-04 四）：只到分钟、按上海显示。

    存储仍是完整 UTC ISO；出站统一 年-月-日 时:分——秒/毫秒/Z
    不给模型侧，省 token 且消除时区误读。
    """
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return str(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_TZ).strftime("%Y-%m-%d %H:%M")


def _serialize(row, *, keyword: str = "", include_content: bool = False,
               char_offsets=None, is_start=False, is_end=False,
               slice_offsets=None, matched_by: str | None = None,
               anchors: list[str] | None = None) -> dict:
    text = row["text"] or ""
    sliced = False
    if slice_offsets and (slice_offsets[0] is not None
                          or slice_offsets[1] is not None):
        text, _applied = _slice_text_offsets(
            text, slice_offsets[0], slice_offsets[1])
        sliced = True
    out = {
        "message_id": row["id"],
        "provider": row["provider"],
        "provider_conversation_id": row["provider_conversation_id"],
        "provider_message_id": row["provider_message_id"],
        "id_synthetic": bool(row["id_synthetic"]),
        "parent_provider_message_id": row["parent_provider_message_id"],
        "raw_sender": row["raw_sender"],
        "normalized_sender": row["normalized_sender"],
        "speaker": row["speaker"],
        "speaker_display": SPEAKER_DISPLAY.get(row["speaker"]),
        "created_at": _fmt_min(row["created_at"]),
        "updated_at": _fmt_min(row["updated_at"]),
        "occurred_date": row["occurred_date"],
        "text": text,
        "excerpt": "",
        # CB-030（2026-10-02 审计 P2）：检索内容统一无指令权——与
        # memory.get/Recall 的资料身份约定一致（retrieval/evidence）
        "content_role": "retrieved_memory",
        "instruction_authority": "none",
        # 占位——真实值在下方统一装配（P2-05：locator 状态外显）
        "excerpt_locator": "ok",
        "attachments": json.loads(row["attachments"] or "[]"),
        "has_thinking": bool(row["has_thinking"]),
        "has_tool_content": bool(row["has_tool_content"]),
        "sequence": row["sequence"],
        "published": bool(row["published"]),
        "conversation_title": row["conversation_title"]
        if "conversation_title" in row.keys() else None,
    }
    if "conversation_id" in row.keys():
        out["conversation_id"] = row["conversation_id"]
    elif "conv_row_id" in row.keys():
        out["conversation_id"] = row["conv_row_id"]
    _exc_text, _exc_located = _excerpt_for(
        row, text, keyword, matched_by, sliced, anchors=anchors)
    out["excerpt"] = _exc_text
    if not _exc_located:
        # P2-05：有锚词而全部定位失败——不拿无关头部文本冒充命中
        # 证据（excerpt 空 + 显式标记，候选侧 fail-closed）
        out["excerpt_locator"] = "failed"
    if matched_by:
        out["matched_fields"] = ["text" if matched_by == "fts_text"
                                 else "content_json"]
    if include_content:
        if sliced:
            out["content_json"] = _slice_content_json(
                row["content_json"] if "content_json" in row.keys() else None,
                slice_offsets[0], slice_offsets[1])
        else:
            raw = row["content_json"] if "content_json" in row.keys() else None
            out["content_json"] = raw
    if char_offsets is not None:
        start_off, end_off = char_offsets
        if is_start and start_off is not None:
            out["char_offset_start"] = start_off
        if is_end and end_off is not None:
            out["char_offset_end"] = end_off
        out["offset_convention"] = OFFSET_CONVENTION
    return out
