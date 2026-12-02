"""Capability Registry：一份注册表，多个适配器（§17.1）。

HTTP / MCP / CC 都调这里注册的 handler；权限按 principal 声明，
幂等键统一在本层落库。路径、传输不赋予角色。
"""
from __future__ import annotations

import sys
import json
import logging
import sqlite3
from dataclasses import dataclass, field
from typing import Callable

from .. import db
from ..errors import (Busy, Forbidden, IdempotencyConflict, MariposaError,
                      NotFound, OutcomeUnknown, StaleOperation)
from ..identity import Principal
from ..memory.extras import _UNSET  # WR-04：字段缺席哨兵
from ..identity import service as identity
from ..memory import service as memory
from ..memory import relations as relations_mod
from ..retrieval import search as retrieval_search
from ..recall import service as recall_service
from ..recall import store as recall_store
from ..retrieval import words as words_mod
from ..plans import service as plans
from ..time_context import service as time_ctx
from ..bootstrap import service as bootstrap
from ..deletion import service as deletion
from ..memory import extras, listing, relations
from ..memory import service as memory
from ..retrieval import rebuild as rebuild_mod
from ..maintenance import service as maintenance
from ..media import service as media
from ..source import importer as source_importer
from ..source import query as source_query
from ..source import binding as source_binding


@dataclass(frozen=True)
class Capability:
    name: str
    handler: Callable
    allowed_principals: set[str]
    write: bool
    idempotent: bool = False
    description: str = ""
    # 语义统一批（2026-10-10 她批）：占位状态=明确字段——此前靠描述
    # 前缀 [blocked]/[reserved] 过滤，描述文字含 reserved 但非前缀的
    # （emotion/listening）漏进发现列表
    status: str = "available"  # available | blocked | reserved


def _everyone() -> set[str]:
    return {"qiaosheng", "jiaming", "worker"}


def _owners() -> set[str]:
    return {"qiaosheng", "jiaming"}


def _ops_maintainers() -> set[str]:
    """WP-06 6B（D-3 选 A，她 2026-10-09 裁定"维护不需要char"——
    指模型侧 jiaming 不参与维护写面）：maintenance **写/对账/重建**
    动作收敛为人类+维护 worker；jiaming（模型）失去 reconcile/
    drain/rebuild/cleanup/warmup 写面（只读面见 _maintainers_readers）。
    """
    return {"qiaosheng", "worker"}


def _maintainers_readers() -> set[str]:
    """maintenance 只读面（status/list/settings.get）：三方可读——
    维持既有 P1-5 死入口修复语义。"""
    return {"qiaosheng", "jiaming", "worker"}


def _int_arg(a: dict, key: str, default: int, lo: int, hi: int) -> int:
    """P2-02（2026-10-05 审计）：数值参数统一解析——非数字是结构化
    400（此前裸 int() 逃逸成 500），越界一律钳制（此前负 limit 在
    SQLite 里是 LIMIT -1 = 无限倾倒，audit_events 含门禁客户端 IP）。
    """
    raw = a.get(key, default)
    if raw is None:
        raw = default
    try:
        v = int(raw)
    except (TypeError, ValueError, OverflowError):
        # R15（复审 2026-10-07）：OverflowError=JSON 非有限值（1e400→inf）
        # 经 int() 抛裸异常逃逸成 500；统一结构化 INVALID_ARGUMENT
        raise Forbidden(f"{key} must be an integer",
                        code="INVALID_ARGUMENT", argument=key)
    return min(max(v, lo), hi)


def _register() -> dict[str, Capability]:
    caps: dict[str, Capability] = {}

    def add(name, handler, allowed, write, idempotent=False, description="", status="available"):
        caps[name] = Capability(name, handler, set(allowed), write, idempotent, description, status)

    add("memory.hold", _hold, {"qiaosheng", "jiaming"}, True,
        description="写入一条正式记忆（v1.7 分层：标题/分类（十类平行多选，"
                    "剧本/日记须单分类）/事件/同期心情/我们的话）；"
                    "自动化路径可带 operation_id+source_selections（同事务回执）")
    add("memory.hold.status", _hold_status, _owners(), False,
        description="按 operation_id 查 hold 完成回执（历史成功与当前"
                    "资源状态分列；无记录=尚无提交证据）")
    add("memory.get", _get, _owners(), False, description="读取当前表示（历史 forgotten_summary 只返回审批摘要——LEGACY_CONTENT_GAP；v1.7 遗忘链已退役，无新遗忘产生）")
    # 卡片批量附加数据（2026-10-12）：前端一页 50 卡若逐卡拉 5 个
    # list 会瞬间打爆读档限速（GATE-01 429 刷屏——她翻页即失效的
    # 根因）。单 capability 内部聚合，限速只按调用次数计。
    add("memory.cards.batch", _cards_batch, _owners(), False,
        description="批量读卡片附加面（words/recollections/keepers"
                    "/bindings/relations），≤100 桶一次返回")
    add("memory.open", _open, _owners(), True,
        description="明确打开：返回当前表示并签发一次性查看票据（不自动确认）")
    add("memory.view.confirm", _view_confirm, _owners(), True, True,
        description="确认本次明确查看（明开回温：explicit-open basis，刷新回温基准；plan 不适用）")
    # WR-01（2026-10-04 全量审计）：追加语义每调一次新增一条——
    # 公开 idempotentHint 必须为 false（此前误标 true，同参重放会
    # 得到第二条回忆）
    add("memory.recollections.append", _recollect_append, _owners(), True,
        False,
        description="凭有效查看回执追加本人回忆（不索引；触发保留线索）")
    add("memory.recollections.revise", _recollect_revise, _owners(), True,
        description="修订本人回忆（原话留底，supersedes 链）")
    add("memory.recollections.list", _recollect_list, _owners(), False,
        description="列出桶的回忆（当前版；include_history 含修订历史）")
    # keep 保留（2026-10-13 勘误）：phase_of 读 memory_keeps——keep 标记
    # 把桶钉在 WIDE（全字段可检索），是阶段字段矩阵的活输入，不是死代码
    add("memory.keep.revoke", _keep_revoke, _owners(), True,
        description="撤销本人的「留」标记（谁留谁撤；撤销不重置年龄）")
    add("memory.keeps.list", _keeps_list, _owners(), False,
        description="桶的留标记列表（含已撤销；阶段用有效标记）")
    add("memory.categories.replace", _categories_replace, _owners(), True,
        description="整组替换分类（十类平行多选，非空必填；剧本/日记须单分类）")
    add("i.get", _i_get, _owners(), False, description="I 正本当前版（char写）")
    add("i.versions.read", _i_versions, _owners(), False,
        description="兼容整篇 I 快照历史；条目历史优先用 i.item.history")
    add("i.items.list", _i_items_list, _owners(), False,
        description="I 当前生效条目；旧版需显式读取")
    add("i.item.get", _i_item_get, _owners(), False,
        description="读取单条当前 I")
    add("i.item.create", _i_item_create, {"jiaming"}, True,
        description="新增一条 I")
    add("i.item.revise", _i_item_revise, {"jiaming"}, True,
        description="修改 I：追加 revision，可记录理由和旧版启发")
    add("i.item.restore", _i_item_restore, {"jiaming"}, True,
        description="恢复旧 I：复制旧版形成新 revision")
    add("i.item.history", _i_item_history, _owners(), False,
        description="显式读取某条 I 的历史、理由和记忆关联")
    add("i.suggest", _i_suggest, {"qiaosheng"}, True,
        description="宿主用户提建议（待提议材料，不改正本）")
    add("i.suggestions.list", _i_suggestions, _owners(), False,
        description="I 建议列表")
    add("memory.recall", _recall, _owners(), False,
        description="v2 统一召回：query可空浏览；分类/心情标签/事件日期筛选；any/all；去重分页")
    # v1.3/v1.4 召回运行时：共享 Recall Session 七动作 + 独立 words 通道。
    # session 正本只在 Mariposa runtime 库；Chat 与 CC 等权同入口。
    add("memory.recall.start", _recall_start, _owners(), True,
        description="新建 Recall Session 并执行首轮检索（0—3 条证据包）")
    add("memory.recall.refine", _recall_refine, _owners(), True,
        description="同 session 纠正：改条件/证据需求/继续申请新 burst（revision+1）")
    add("memory.recall.reject", _recall_reject, _owners(), True,
        description="session-local 拒绝候选（candidate/event/word/source_selection）")
    add("memory.recall.accept", _recall_accept, _owners(), True,
        description="确认目标候选；可选 close 一并解决")
    add("memory.recall.navigate", _recall_navigate, _owners(), True,
        description="沿 temporal_axis 导航前后候选（earlier/later）")
    add("memory.recall.status", _recall_status, _owners(), False,
        description="当前 session 状态+引用重校验（不重放旧正文）")
    add("memory.recall.close", _recall_close, _owners(), True,
        description="显式结束：resolved/cancelled；终止本次自动补查")
    # 全量审计 P1-05：两者都创建 Recall Session/Round（有状态写），
    # write=False 会把 readOnlyHint=true 暴露给 MCP 客户端、诱导自动重试
    add("memory.recall.round2", _recall_round2, _owners(), True,
        description="v1.7 Round 2 原文深搜：同 session+revision、"
                    "ROUND1_COMPLETE 回执、judge 完成且 reason 属闭集")
    # MANUAL_HANDOFF_JUDGE_SWITCH_V1（2026-10-08）：关闭判断模式的
    # 结果集续页——只读冻结集合，不修改查询（refine 才改查询）
    add("memory.recall.page", _recall_page, _owners(), False,
        description="判断关闭模式：按服务端游标读取冻结结果集下一页"
                    "（零检索/零判断/零 COUNT；政策切换拒绝混页；"
                    "游标与 refine/Raw 续页引用分槽不互换）")
    # v1.7：遗忘/摘要/审查链已整体退役（决策 2026-09-28）——
    # memory.restore、workspace.forgetting.*、workspace.proposals.*、
    # memory.forgetting.decide、workspace.review.*、memory.retention.decide、
    # workspace.memory.inspect 不再注册；旧请求获 UNKNOWN_CAPABILITY。
    add("maintenance.idempotency.reconcile", _idem_reconcile, _ops_maintainers(), True,
        description="崩溃窗口对账：核实业务结果后清除 running 幂等占位")
    add("source.import", _source_import, _owners(), True, True,
        description="导入 Claude conversations 导出（.json/.zip；流式解析；"
                    "Raw Archive 留只读母本；同 provider+sha256 幂等）")
    # 在线 live ingest（estómago 生命周期 WP1）：只给受限归档凭据的
    # 主体 worker——实际授权由 stream grant 钉死（方案 §8：受限 token
    # 即便映射主体也过不了别的白名单能力）
    add("source.ingest", _source_ingest, {"worker"}, True,
        description="在线原文增量入库（live_delta；estómago 归档 worker "
                    "专用，stream 授权钉 origin/说话人；同 op 幂等）")
    add("source.ingest.status", _source_ingest_status, {"worker"}, False,
        description="按 operation_id 查 ingest 完成回执（无记录=尚无提交"
                    "证据）")
    add("source.attachments.sync", _source_attachments_sync, {"worker"}, True,
        description="GLM_VOICE_UNIFICATION：Source 附属信息补同步（晚到媒体/"
                    "通话/观察关联；正文不可变；同 op 幂等；stream grant 钉定）")
    add("source.search", _source_search, _owners(), False,
        description="原文专项检索：关键词/说话人/日期区间/会话。"
                    "不是普通 Recall，不参与记忆召回（分层边界）")
    add("source.message.get", _source_message_get, _owners(), False,
        description="按 provider UUID 精确打开原文消息（含前后上下文）")
    add("source.range.open", _source_range_open, _owners(), False,
        description="打开原文消息区间（语义绑定的动态查看入口；for_binding "
                    "返回 hold 绑定所需 source_revision——Codex 审计 P0 恢复："
                    "写侧 event_source_ranges 合同仍要求 revision）")
    add("source.selection.open", _source_selection_open, _owners(), False,
        description="按钉住成员 manifest 读回片段（逐成员 hash 核对，"
                    "漂移显式标注不静默）")
    add("source.conversation.get", _source_conversation_get, _owners(), False,
        description="按页码或 (sequence, id) 游标分页读原文会话（超长会话不整段拉取）")
    add("source.conversations.list", _source_conversations_list, _owners(),
        False, description="原文会话列表（标题/时间/条数）")
    add("source.archives.list", _source_archives_list, _owners(), False,
        description="对话存档总览（R6/A65：E 推送的存档事实投影，"
                    "无截图存档条目+原文跳转锚点）")
    add("source.binding.bind", _source_bind, _owners(), True,
        description="把 memory 绑定到原文消息区间（可叠加多个 range；"
                    "默认消息边界，句内片段用可选 char offset）")
    add("source.memory.open", _source_memory_open, _owners(), False,
        description="按 memory 动态打开其绑定的原文区间（原文不复制进记忆）")
    add("source.bindings.of_memory",
        _source_bindings_of_memory, _owners(), False,
        False, "按记忆列全部有效来源绑定（只读）")
    add("source.bindings.of_conversation",
        _source_bindings_of_conversation, _owners(), False,
        description="§6.1 反查（会话方向）：该会话被哪些记忆桶绑定、"
                    "各覆盖哪段消息序（前端原文页点击跳桶用）")
    add("plan.create", _plan_create, _owners(), True,
        description="创建计划（唯一真源，记忆经链接引用）")
    add("plan.update", _plan_update, _owners(), True,
        description="修改计划（expected_version 乐观锁）")
    add("plan.list", _plan_list, _owners(), False, description="列出计划")
    # C 档选 2（她 2026-10-10 裁定）：查看/完成/放弃从 v1 薄实现转正——
    # 此前三动作仅有兼容层入口（绑定收口与 E 生产的依赖）；转正后
    # v1_compat 按同名跳过自动让位
    add("plan.get", _plan_get, _owners(), False,
        description="读取单个计划明细（含正文、状态与版本）")
    add("plan.complete", _plan_set_done, _owners(), True,
        description="标记计划完成（expected_version 乐观锁；state=done 的专用动作）")
    add("plan.cancel", _plan_set_cancelled, _owners(), True,
        description="放弃计划（expected_version 乐观锁；state=cancelled；不物理删除）")
    add("identity.bindings.revoke", _binding_revoke, {"qiaosheng"}, True,
        description="撤销客户端绑定（旧 token 立即失效）")
    add("bootstrap.get", _bootstrap, {"jiaming"}, False,
        description="两入口开窗（entry_source 校验 profile；worker 拒绝）")
    add("bootstrap.next", _bootstrap_next, {"jiaming"}, False,
        description="续取开窗分页（snapshot 变化返回 SNAPSHOT_STALE）")
    add("time.now", _time_now, _everyone(), False, description="真实 now + 共同时区")
    add("time.context", _time_ctx, _everyone(), False,
        description="三条时间线分开的活动证据")
    add("time.since", _time_since, _everyone(), False, description="自最后已知联系")
    add("presence.touch", _presence_touch, _everyone(), True,
        description="轻量活动登记（actor 由凭据决定，不可参数自报）")
    add("memory.deletion.request", _del_request, {"qiaosheng"}, True,
        description="提交删除申请（reason 必填；daily=10/lifetime=5 与旧系统一致）")
    add("memory.deletion.withdraw", _del_withdraw, _owners(), True,
        description="撤回 pending 删除申请")
    add("memory.deletion.decide", _del_decide, {"jiaming"}, True,
        description="审批删除申请（仅char；approve 执行物理删除——CB-055：archive 已退役，描述与 v2.0 语义对齐）")
    add("memory.deletion.get", _del_get, _owners(), False,
        description="读删除申请（含人类/拒绝理由；桶删除后仍可查）")
    add("memory.deletion.list", _del_list, _owners(), False,
        description="删除申请列表")
    # P-D02 网页接通（她 2026-10-11 指令"让我用char身份删"）：
    # 直删本就是 jiaming 的常备合同权利，此前只缺 capability/前端入口
    add("memory.deletion.direct", _del_direct, {"jiaming"}, True,
        description="char直删（P-D02）：无申请/理由/审批；关系硬门"
                    "（P-D04）同样生效；pending 申请置 superseded")
    # 2026-10-13 她裁定清理：memory.tags.add / memory.pin /
    # memory.protect / memory.anchor / memory.by_tag / keep 双接口
    # 退役删除——遗忘机制 v1.7 退役后这些是无消费方的死开关（多轮
    # 审计只有规格→代码对照、缺代码→规格反查，故漏报；本批连
    # extras.set_flag/keep.py/handler/输入 schema 一并清除）
    # R09（复审 2026-10-07，她裁定）：事件改类动作对 qiaosheng 开放
    # （start=写仍仅 jiaming——动作级门在 episodes/service._authorize）
    add("episode.apply", _episode_apply, {"jiaming", "qiaosheng"}, True,
        description="语义事件动作（start/continue/pause/close/correct）")
    add("episode.get", _episode_get, {"jiaming", "qiaosheng"}, False,
        description="按 ID 读取事件当前状态与证据引用")
    add("episode.list", _episode_list, {"jiaming", "qiaosheng"}, False,
        description="scope 内分页读取事件状态（不给全库）")
    add("memory.mood.vocab", _mood_vocab, _owners(), False,
        description="心情词表开放接口（大类/下层词+写入规则，单一事实源）")
    add("memory.update", _memory_update, _owners(), True,
        description="修改桶（2026-10-18 她裁定：就地更新当前版本，不留历史"
                    "版本；CAS 锁与审计保留）；可同时改正文/标题/日期/分类"
                    "与我们的话（新增/修改——话语只存原文，说话人由出处"
                    "推导，服务端逐字核验连续片段）")
    # 当时心情修订（她 2026-10-14）：主体=char；MARIPOSA_MOOD_EDIT_OVERRIDE
    # 豁免 qiaosheng（整理期临时补丁——删 env 重启即恢复 V2-REC-09）
    add("memory.mood.update", _mood_update, _owners(), True,
        description="当时心情修订（文字+标签，覆盖更新留审计；仅char，"
                    "整理期豁免口见 service 层）")
    add("memory.relations.link", _rel_link, _owners(), True,
        description="建立关联（单向存储，显式反向查询）")
    add("memory.relations.list", _rel_list, _owners(), False, description="列出关联")
    # ===== 规格 v2.0：纠错 + 直删 + 反查路由（§5.4/§6.2/§7.1）=====
    add("memory.relations.correct", _rel_correct, _owners(), True,
        description="纠错桶间关系（binding_error；remove/replace_wrong_binding）")
    # 接线权（她 1007 裁定"relation 也复刻一份"）：i 层关系纠错对她开放
    # ——连线是关系结构不是 i 正文，与"我不改 i"不冲突；记忆层
    # memory.relations.link/correct 本就 _owners() 两人都有
    add("i.item.relations.correct", _i_rel_correct,
        {"jiaming", "qiaosheng"}, True,
        description="纠错 I 修订与桶的错误关系（不改 I 正文）")
    add("source.binding.correct", _source_bind_correct, _owners(), True,
        description="纠错原文区间绑定（remove/replace_wrong_binding）")
    add("plan.memory.correct", _plan_link_correct, _owners(), True,
        description="纠错 Plan↔Memory 成员链接（Plan 状态变化不解绑）")
    add("memory.our_words.source.correct", _word_source_correct, _owners(), True,
        description="纠错话语来源引用（旧证据/指纹随之失效）")
    add("relations.list", _relations_list, _owners(), False,
        description="跨域有效关系正/反查（方向语义不颠倒）")
    add("relations.corrections.list", _corrections_list, _owners(), False,
        description="关系纠错历史（只读；目标已删返回原始身份）")
    add("memory.relations.trace", _rel_trace, _owners(), False,
        description="沿 continuation_of 追事件链")
    add("maintenance.outbox.drain", _outbox_drain, _ops_maintainers(), True,
        description="读取已停写 outbox 的历史状态（无消费者，不执行投递）")
    add("maintenance.outbox.status", _outbox_status, _maintainers_readers(), False,
        description="outbox 待处理统计")
    add("maintenance.activity.list", _activity_list, _maintainers_readers(), False,
        description="审计查询（管理接口，不参与召回）")
    add("media.upload.prepare", _media_prepare, _owners(), True,
        description="申请上传 token（字节走专用 HTTP 端点，不进工具参数）")
    add("media.upload.finalize", _media_finalize, _owners(), True, True,
        description="完成上传（hash 去重）")
    add("media.list", _media_list, _owners(), False, description="媒体对象列表")
    add("media.get", _media_get_meta, _owners(), False, description="媒体元数据")
    add("memory.calendar", _memory_calendar, _owners(), False,
        description="上海日历的普通记忆桶数量、缺原文数和按日标题（排除日记/计划类/自动唤醒与心跳）")
    add("memory.bucket.read", _memory_bucket_read, _owners(), False,
        description="已认证用户完整记忆桶直读（复用 build_sections + 五域关系含 plan_link，零模型召回、纯只读分页）")
    add("plan.calendar", _plan_calendar, _owners(), False,
        description="按规范化 DDL（plan_versions.due_at）读取计划月计数与日分页（含已完成/已取消，排除心跳/自动唤醒）")
    add("plan.unlinked_buckets", _plan_unlinked_buckets, _owners(), False,
        description="历史带 plan 分类但缺少 plan_memory_links 的桶列表与总数（PLAN_MAPPING_GAP 同源入口）")
    add("memory.diary.list", _diary_list, _owners(), False,
        description="日记本按写入时间分页；references_only 只投影首次创建事实，供新动态汇集")
    add("memory.diary.get", _diary_get, _owners(), False,
        description="独立日记本单篇完整读取（含正文、轻量心情与我们的话，默认标记已读）")
    add("memory.diary.calendar", _diary_calendar, {"jiaming"}, False,
        description="按上海时区写入日（written_date）读取日记月计数与日分页")
    add("memory.diary.create", _diary_create, _owners(), True,
        description="写今天的日记；作者和上海写入日自动确定，可附轻量自由心情与我们的话，写完对自己算已读")
    add("memory.diary.update", _diary_update, _owners(), True, True,
        description="仅原作者可按 expected_version 编辑同一篇日记；保留作者及首次写入日，编辑不提醒")
    add("memory.diary.pin", _diary_pin, _owners(), True, True,
        description="双方均可 pin/取消 pin 任一作者日记；开窗共10篇，其中宿主用户最多5篇，取消pin不删除日记")
    add("memory.diary.delete", _diary_delete, _owners(), True, True,
        description="删除日记：自己写的直接物理删除，删对方写的须填理由发起审批")
    add("memory.diary.delete.list", _diary_delete_list, _owners(), False,
        description="查看与自己相关的日记删除审批申请")
    add("memory.diary.delete.decide", _diary_delete_decide, _owners(), True, True,
        description="日记原作者审批对方的日记删除申请（approve 物理删除 / reject 填理由拒绝）")
    add("memory.diary.delete.withdraw", _diary_delete_withdraw, _owners(), True, True,
        description="撤回自己发起的待审批日记删除申请")
    for action, handler, write, idemp in (
        ("list", _diary_owner_list, False, False),
        ("get", _diary_owner_get, False, False),
        ("create", _diary_owner_create, True, False),
        ("update", _diary_owner_update, True, True),
        ("pin", _diary_owner_pin, True, True),
        ("delete", _diary_owner_delete, True, True),
        ("delete.list", _diary_owner_delete_list, False, False),
        ("delete.decide", _diary_owner_delete_decide, True, True),
        ("delete.withdraw", _diary_owner_delete_withdraw, True, True),
    ):
        add(f"memory.diary.owner.{action}", handler, {"jiaming"}, write, idempotent=idemp,
            description=f"est 用户页面专用日记 {action} 映射；仅明确授权的可信宿主绑定，MCP 不开放")
    add("memory.list", _memory_list, _owners(), False,
        description="记忆倒序列表（历史 forgotten_summary 只给摘要表示）")
    add("maintenance.rebuild_index", _rebuild_index, _ops_maintainers(), True,
        description="按当前版本重建全部派生索引（旧投影+分字段+words+source）")
    add("maintenance.source.cleanup", _source_cleanup, _ops_maintainers(), True,
        description="清理 Source 暂存残留（过期 staging/part 文件）；"
                    "返回清理计数")
    add("maintenance.semantic.warmup", _semantic_warmup, _ops_maintainers(), True,
        description="全量预热语义向量（冷启动/重建后一次；查询路径仅限流补算）")
    add("presence.status", _presence_status, _everyone(), False,
        description="当前活动状态（三时间线概览）")
    add("maintenance.jobs.status", _jobs_status, _maintainers_readers(), False,
        description="维护任务状态总览")
    add("maintenance.settings.get", _settings_get, _maintainers_readers(), False,
        description="只读配置快照（时区/开窗/遗忘/provider 状态）")
    # MANUAL_HANDOFF_JUDGE_SWITCH_V1（2026-10-08）：召回判断总开关——
    # 持久正本在正式库；仅人类网页登录（qiaosheng）可写，模型/worker
    # 无切换权（update 不发放给 jiaming/worker 的任何 profile）
    add("maintenance.recall_policy.get", _judge_policy_get, _owners(),
        False,
        description="召回判断政策只读（模式/provider/model/revision/"
                    "就绪探针；零模型调用——刷新不触发推理）")
    add("maintenance.recall_policy.update", _judge_policy_update,
        {"qiaosheng"}, True,
        description="召回判断政策写入（expected_revision CAS + 幂等键；"
                    "开启=所选 provider 判断，关闭=零判断调用+候选全集"
                    "分页；仅 qiaosheng，且仅网页登录会话可写——"
                    "OAuth 绑定/模型通道调用即拒 POLICY_WRITE_WEB_ONLY）")
    add("emotion.context.get", _emotion_context, _owners(), False,
        description="情绪补充召回（默认禁用）", status="reserved")
    # ===== EST_MARIPOSA_AUTO_SURFACING_V1（2026-10-19）=====
    # 自动浮现四新面：全部运行时写面走 surface 运行库幂等（见
    # _SURFACE_RUNTIME_CAPS），不进正式能力幂等缓存；E 侧专用
    # service binding 的 capabilities_allowlist 只放行这四个名字。
    add("memory.surfacing.prepare", _surface_prepare, _owners(), True,
        description="自动浮现准备（v5）：消费 Sol 检索计划"
                    "（purpose/route/breadth/queries）→ event/words 分域"
                    "检索→按用途严格 prepare 判断（serves_purpose 主问；"
                    "same_occurrence 仅定位锚）→按 breadth 选证据规模"
                    "（快照入 surface 运行库；judge 费用独立台账；默认 "
                    "SURFACE_ENABLED=false 时 blocked）")
    add("memory.surfacing.validate", _surface_validate, _owners(), True,
        description="投递前复核：目标消息当前相关性+版本/域向量复核+"
                    "验证回执签发（不检索；不改原赢家；deadline 内有界）")
    add("memory.surfacing.check", _surface_check, _owners(), False,
        description="纯本地版本/权限/政策校验（无检索、无 judge、无网络；"
                    "最终冻结前 as-of 复核，回执绑目标消息/修订/窗口）")
    add("memory.detail.read", _surface_detail_read, _owners(), False,
        description="按已见 detail_ref 直读该桶当前完整内容与五域关系"
                    "（分页快照；绝不 recall；不建 view_receipt、不确认"
                    "明确打开）")
    return caps


def _diary_host_only(name: str) -> bool:
    return name.startswith("memory.diary.owner.") or name == "memory.diary.calendar"


def _require_capability(principal: Principal, cap: Capability) -> None:
    identity.require_any(principal, cap.allowed_principals)
    # 受限服务凭据（迁移 30）：binding 级白名单在分发前强制——HTTP 与
    # MCP 同一门，tools/list 过滤同源（不能只藏工具列表而 HTTP 仍可调）
    if principal.capabilities_allowlist is not None and \
            cap.name not in principal.capabilities_allowlist:
        raise Forbidden(
            "binding 未获此能力授权（受限服务凭据）", code="FORBIDDEN",
            capability=cap.name)
    if _diary_host_only(cap.name):
        # 重放也必须经过宿主身份门，不能只在首次执行 handler 时校验。
        from ..memory.diary import host_actor
        host_actor(principal, cap.name)


def diary_operation_receipt(principal: Principal, capability: str, key: str) -> dict:
    from .transport import DIARY_WRITES, diary_operation_receipt as read_receipt
    if capability not in DIARY_WRITES:
        raise NotFound("unknown diary write capability")
    _require_capability(principal, REGISTRY[capability])
    if not isinstance(key, str) or not key.strip() or len(key) > 256:
        raise Forbidden("请提供原操作的 Idempotency-Key", code="IDEMPOTENCY_KEY_REQUIRED")
    return {"ok": True, "data": read_receipt(principal, capability, key)}


def invoke(principal: Principal, capability: str, arguments: dict,
           idempotency_key: str | None, *,
           default_output_profile: str = "legacy") -> dict:
    cap = REGISTRY.get(capability)
    if cap is None:
        raise NotFound("unknown capability", capability=capability)
    _require_capability(principal, cap)
    from .transport import DIARY_WRITES
    if capability in DIARY_WRITES and (
        not isinstance(idempotency_key, str) or not idempotency_key.strip() or len(idempotency_key) > 256
    ):
        raise Forbidden("日记写操作需要有效的 idempotency_key", code="IDEMPOTENCY_KEY_REQUIRED", http_status=400)
    # compact_v1 出站 profile（JSON 瘦身 2026-10-04 五）：传输层参数，
    # 业务执行前剥离——不进 schema 校验/payload 哈希/request_ref 载荷，
    # 同 operation 切换 profile 不重做业务；支持性先验后验（fail fast）
    #
    # default_output_profile 按调用面注入（审计 1005B 根因修复：
    # compact_v1 纯 opt-in 导致瘦身从未对 MCP 消费者生效）：MCP 面
    # 传 "compact_v1"，HTTP 面保持 "legacy"（estómago/网页契约不变）。
    # 显式 output_profile 永远优先；显式请求不支持的能力照旧 fail fast；
    # 默认提升对不支持 compact 的能力静默回退 legacy（调用方未请求投影，
    # 不因面的默认值被拒）。
    from . import compact
    raw_profile = arguments.get("output_profile")
    explicit = raw_profile is not None
    output_profile = raw_profile if explicit else default_output_profile
    if output_profile not in ("legacy", "compact_v1"):
        raise Forbidden(
            f"unknown output_profile: {output_profile}"
            "（支持 legacy/compact_v1）", code="INVALID_ARGUMENT")
    if output_profile == "compact_v1" and not compact.supports(capability):
        if explicit:
            raise Forbidden(
                f"capability {capability} 不支持 compact_v1 输出 profile",
                code="OUTPUT_PROFILE_UNSUPPORTED", capability=capability)
        output_profile = "legacy"
    arguments = {k: v for k, v in arguments.items()
                 if k != "output_profile"}
    from . import input_schemas
    input_schemas.validate(capability, arguments)

    # 幂等键由调用方显式给出即生效（与 cap.idempotent hint 无关）：
    # 同 key 同 payload 必须可安全重试（U16/OPS-02；原子 claim 防并发双副作用）
    # 召回运行时能力例外（v1.4 §9.4）：不走 formal 幂等（不把候选包长期
    # 缓存进正式库）；operation_id 幂等由 runtime 库 recall_operation_keys
    # 承担，且重放前重检权限与版本。
    # 审计 F10：读取能力（write=False）不做长期幂等响应缓存——读取无
    # 副作用、天然可重复执行；缓存完整响应会让 I current 读取在修订/
    # rollback 后重放旧正文。读请求携带的 key 被忽略，每次按当前状态
    # 现算。
    if (idempotency_key and not _is_recall_runtime(capability)
            and cap.write):
        result = _idempotent_invoke(principal, cap, arguments,
                                    idempotency_key)
    else:
        result = {"ok": True, "data": cap.handler(principal, arguments)}
    if output_profile == "compact_v1":
        result["data"] = compact.project(capability, result["data"])
    return result


#: 召回运行时能力集：runtime 幂等隔离（§9.4）
_RECALL_RUNTIME_CAPS = frozenset({
    "memory.recall.start", "memory.recall.refine", "memory.recall.reject",
    "memory.recall.accept", "memory.recall.navigate", "memory.recall.status",
    "memory.recall.close", "memory.recall.round2", 
      
})

#: 自动浮现运行时能力集（EST_MARIPOSA_AUTO_SURFACING_V1）：同款 runtime
#: 幂等隔离——幂等回执由 surface 运行库 surface_operations 承担，
#: 不把候选/对话投影写进正式能力幂等缓存。
_SURFACE_RUNTIME_CAPS = frozenset({
    "memory.surfacing.prepare", "memory.surfacing.validate",
    "memory.surfacing.check", "memory.detail.read",
})


def _is_recall_runtime(capability: str) -> bool:
    return capability in _RECALL_RUNTIME_CAPS or \
        capability in _SURFACE_RUNTIME_CAPS


from .transport import (  # noqa: E402,F401
    _await_completion, _claim_idempotency, _DOMAIN_IDEMPOTENT_CAPS,
    _DOMAIN_PAYLOAD_BUILDERS, _idempotent_invoke, _payload_hash,
    _read_idempotency, _recover_transport_from_domain,
    _revalidate_replayed_response, _transport_key, _with_operation_id,
)
def _hold(principal: Principal, a: dict) -> dict:
    # Projection is outside the atomic receipt/fingerprint. Never strip the
    # receipt used by host validation, replay or the effect ledger.
    from ..memory.model_projection import hold_view
    result = _hold_full(principal, {k:v for k,v in a.items() if k != "view"})
    return hold_view(result) if a.get("view") == "model" else result


def _hold_full(principal: Principal, a: dict) -> dict:
    # WP2（迁移 31）：宿主自动化路径 operation_id + source_selections →
    # 领域原子写（hold_in_tx + 全部绑定 + 完成回执同一事务，方案 §5）。
    # 旧手工 hold（两者皆无）行为不变；只带 selections 不带 op 拒绝
    op = a.get("operation_id")
    sels = a.get("source_selections")
    events = a.get("event_source_ranges")
    plan_ids_val = a.get("plan_ids")
    has_nonempty_plan_ids = isinstance(plan_ids_val, list) and len(plan_ids_val) > 0
    create_missing_plan = "plan" in (a.get("categories") or []) and not has_nonempty_plan_ids
    plan_due_at = a["plan_due_at"] if "plan_due_at" in a else memory._UNSET
    origin_trigger = identity.resolve_origin_trigger(principal)
    if create_missing_plan:
        _require_capability(principal, REGISTRY["plan.create"])
    if op is None and sels is None and events is None:
        return memory.hold(
            principal,
            text=str(a.get("text", "")),
            memory_date=a.get("memory_date"),
            date_confidence=a.get("date_confidence", "unknown"),
            entry_source=principal.entry_source,
            raw_refs=a.get("raw_refs"),
            raw_pending=bool(a.get("raw_pending", True)),
            original_title=a.get("original_title"),
            categories=a.get("categories"),
            plan_ids=plan_ids_val,
            mood=a.get("mood"),
            our_words=a.get("our_words"),
            creation_mode=a.get("creation_mode"),
            occurred_start=a.get("occurred_start"),
            occurred_end=a.get("occurred_end"),
            create_missing_plan=create_missing_plan,
            plan_due_at=plan_due_at,
            origin_trigger=origin_trigger,
        )
    if not isinstance(op, str) or not op:
        raise Forbidden("带 source_selections 的自动化 hold 必须提供"
                        " operation_id（宿主固定 op，重试沿用）",
                        code="INVALID_ARGUMENT")
    from .transport import hold_domain_payload
    from ..relations.corrections import atomic_write
    from ..source import binding as source_binding
    from datetime import datetime, timezone

    def _fn(conn):
        out = memory.hold_in_tx(
            conn, principal,
            text=str(a.get("text", "")),
            memory_date=a.get("memory_date"),
            date_confidence=a.get("date_confidence", "unknown"),
            entry_source=principal.entry_source,
            raw_refs=a.get("raw_refs"),
            original_title=a.get("original_title"),
            categories=a.get("categories"),
            plan_ids=plan_ids_val,
            mood=a.get("mood"),
            our_words=a.get("our_words"),
            creation_mode=a.get("creation_mode"),
            occurred_start=a.get("occurred_start"),
            occurred_end=a.get("occurred_end"),
            create_missing_plan=create_missing_plan,
            plan_due_at=plan_due_at,
            origin_trigger=origin_trigger)
        binding_ids = []
        for frag in (sels or []):
            members = frag.get("members")
            b = source_binding.bind(
                principal.principal_id, out["memory_id"],
                frag.get("conversation_id", ""),
                members[0]["source_message_id"],
                members[-1]["source_message_id"],
                start_char_offset=frag.get("start_char_offset"),
                end_char_offset=frag.get("end_char_offset"),
                conn=conn, members=members)
            binding_ids.append(b["binding_id"])
        for span in (events or []):
            span = source_binding.resolve_event_selection(conn, span)
            members = span["members"]
            b = source_binding.bind(principal.principal_id, out["memory_id"],
                span["conversation_id"], members[0]["source_message_id"], members[-1]["source_message_id"],
                conn=conn, members=members, event_scope=True)
            binding_ids.append(b["binding_id"])
        return {"operation_id": op, **out, "binding_ids": binding_ids,
                "committed_at": datetime.now(timezone.utc).isoformat()}

    receipt = atomic_write(principal.principal_id, "memory.hold", op,
                           hold_domain_payload(a), _fn)
    if not receipt.get("idempotent_replay"):
        # The atomic receipt proves success. Its old timestamp was generated
        # inside the transaction and does not prove visibility before midnight.
        # Capture the first post-COMMIT observation before doing any further work.
        observed_at = datetime.now(timezone.utc).isoformat()
        observed_receipt = {**receipt, "commit_observed_at": observed_at}
        try:
            with db.formal() as conn:
                stored = conn.execute(
                    "UPDATE idempotency_records SET result_ref=?"
                    " WHERE principal_id=? AND capability='memory.hold'"
                    " AND idempotency_key=? AND status='completed'",
                    (json.dumps(observed_receipt, ensure_ascii=False),
                     principal.principal_id, f"op:{op}")).rowcount
            if stored == 1:
                receipt = observed_receipt
        except sqlite3.Error:
            # The domain transaction is already committed and recoverable by
            # the original operation. Lack of timing evidence is not a write failure.
            logging.getLogger(__name__).warning("hold_commit_observation_write_failed")
        from ..retrieval import semantic
        semantic.after_write(receipt["memory_id"])
    return receipt


def _hold_status(principal: Principal, a: dict) -> dict:
    """按 operation_id 查 hold 完成回执（不返回私人正文；方案 §5）。

    回执=历史成功记录；当前资源状态分列出（已删/已改版如实标注，
    与"该操作确实提交过"分开表达——重试不得因删除而重造桶）。
    """
    op = a.get("operation_id")
    if not isinstance(op, str) or not op:
        raise Forbidden("operation_id 必填", code="INVALID_ARGUMENT")
    with db.formal() as conn:
        row = conn.execute(
            "SELECT principal_id, result_ref FROM idempotency_records"
            " WHERE capability='memory.hold' AND idempotency_key=?",
            (f"op:{op}",)).fetchone()
        if row is None or (row["principal_id"] != principal.principal_id
                           and principal.principal_id != "qiaosheng"):
            return {"operation_id": op, "completed": False, "receipt": None}
        import json as _json
        try:
            receipt = _json.loads(row["result_ref"])
        except (ValueError, TypeError):
            receipt = {"replay_ref": row["result_ref"]}
        mid = receipt.get("memory_id")
        m = conn.execute(
            "SELECT visibility, current_version_no FROM memories WHERE"
            " memory_id=?", (mid,)).fetchone() if mid else None
    return {"operation_id": op, "completed": True, "receipt": receipt,
            "memory_current": {
                "exists": m is not None,
                **({"visibility": m["visibility"],
                    "version": m["current_version_no"]}
                   if m is not None else {})}}


def _source_selection_open(principal: Principal, a: dict) -> dict:
    from ..source.binding import open_selection
    return open_selection(a.get("selection") or {}, 
                          bool(a.get("include_content", False)))


def _open(principal: Principal, a: dict) -> dict:
    from ..memory import views as views_mod
    result = views_mod.open_memory(principal, str(a.get("memory_id", "")))
    if a.get("view") == "model":
        from ..memory.model_projection import memory_view
        return memory_view(result)
    return result


def _view_confirm(principal: Principal, a: dict) -> dict:
    from ..memory import views as views_mod
    return views_mod.confirm_view(
        principal, str(a.get("memory_id", "")),
        str(a.get("receipt_id", "")), a.get("confirm_key"))


def _recollect_append(principal: Principal, a: dict) -> dict:
    from ..memory import recollections as rec_mod
    return rec_mod.append(principal, str(a.get("memory_id", "")),
                          str(a.get("receipt_id", "")),
                          str(a.get("text", "")),
                          keep_wide=bool(a.get("keep_wide", False)))


def _recollect_revise(principal: Principal, a: dict) -> dict:
    from ..memory import recollections as rec_mod
    return rec_mod.revise(principal, str(a.get("recollection_id", "")),
                          str(a.get("text", "")))


def _recollect_list(principal: Principal, a: dict) -> dict:
    from ..memory import recollections as rec_mod
    return {"recollections": rec_mod.list_for(
        str(a.get("memory_id", "")), bool(a.get("include_history", False)))}


def _categories_replace(principal: Principal, a: dict) -> dict:
    # v1.7：分类替换不再触发遗忘到期重算（retention 已退役）；
    # 阶段由查询时按分类 H 现算（P2 接 phase_policy）。
    from ..memory import categories as cats_mod
    from .. import db as _db
    with _db.formal() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if not conn.execute("SELECT 1 FROM memories WHERE memory_id=?",
                                (str(a.get("memory_id", "")),)).fetchone():
                raise NotFound("memory not found",
                               memory_id=a.get("memory_id"))
            cats_mod.replace(conn, str(a.get("memory_id", "")),
                             a.get("categories") or [],
                             principal.principal_id)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return {"memory_id": a.get("memory_id"),
            "categories": a.get("categories")}


def _i_get(principal: Principal, a: dict) -> dict:
    from ..identity_i import service as i_svc
    return i_svc.get()


def _i_versions(principal: Principal, a: dict) -> dict:
    from ..identity_i import service as i_svc
    return {"versions": i_svc.versions_read()}


def _i_items_list(principal: Principal, a: dict) -> dict:
    from ..identity_i import service as i_svc
    return {"items": i_svc.items_list()}


def _i_item_get(principal: Principal, a: dict) -> dict:
    from ..identity_i import service as i_svc
    return i_svc.item_get(str(a.get("item_id", "")))


def _optional_op_id(a: dict) -> str | None:
    """P4（20261106）：body operation_id（E 派生稳定身份）——缺省 None=旧行为。"""
    op = a.get("operation_id")
    return op if isinstance(op, str) and op else None


def _i_item_create(principal: Principal, a: dict) -> dict:
    from ..identity_i import service as i_svc
    # P4（四仓审计 20261106，T01/T03）：E 派生的稳定操作身份——领域事务内
    # 查重/回执（同 key 同参=重放；同 key 异参=冲突），提交丢响应重试不重复建 I
    return i_svc.item_create(
        principal.principal_id, str(a.get("content", "")),
        a.get("change_reason"), a.get("relations"),
        operation_id=_optional_op_id(a))


def _i_item_revise(principal: Principal, a: dict) -> dict:
    from ..identity_i import service as i_svc
    return i_svc.item_revise(
        principal.principal_id, str(a.get("item_id", "")),
        str(a.get("content", "")),
        _int_arg(a, "expected_revision", 0, 0, 1 << 31),
        a.get("change_reason"), a.get("informed_by_revision"),
        a.get("relations"), operation_id=_optional_op_id(a))


def _i_item_restore(principal: Principal, a: dict) -> dict:
    from ..identity_i import service as i_svc
    return i_svc.item_restore(
        principal.principal_id, str(a.get("item_id", "")),
        _int_arg(a, "restore_revision", 0, 0, 1 << 31),
        _int_arg(a, "expected_revision", 0, 0, 1 << 31),
        a.get("change_reason"), a.get("relations"), operation_id=_optional_op_id(a))


def _i_item_history(principal: Principal, a: dict) -> dict:
    from ..identity_i import service as i_svc
    return i_svc.item_history(str(a.get("item_id", "")))


def _i_suggest(principal: Principal, a: dict) -> dict:
    from ..identity_i import service as i_svc
    return i_svc.suggest(principal.principal_id, str(a.get("content", "")))


def _i_suggestions(principal: Principal, a: dict) -> dict:
    from ..identity_i import service as i_svc
    return {"suggestions": i_svc.suggestions_list(a.get("status"))}


def _get(principal: Principal, a: dict) -> dict:
    with db.formal() as conn:
        return memory.get(conn, str(a.get("memory_id", "")))


def _recall(principal: Principal, a: dict) -> dict:
    with db.formal() as conn:
        return retrieval_search.recall(
            conn, str(a.get("query", "")), a.get("filters") or {},
            _int_arg(a, "limit", 20, 1, 200), a.get("cursor"),
            lexical_terms=a.get("lexical_terms"),
            keyword_match=a.get("keyword_match", "any"))


# ---------- 召回运行时 handlers（runtime 幂等：operation_id） ----------

def _recall_start(principal: Principal, a: dict) -> dict:
    return _with_operation_id(principal, a, recall_service.start)


def _recall_refine(principal: Principal, a: dict) -> dict:
    return _with_operation_id(principal, a, recall_service.refine)


def _recall_reject(principal: Principal, a: dict) -> dict:
    return _with_operation_id(principal, a, recall_service.reject)


def _recall_accept(principal: Principal, a: dict) -> dict:
    return _with_operation_id(principal, a, recall_service.accept)


def _recall_navigate(principal: Principal, a: dict) -> dict:
    return _with_operation_id(principal, a, recall_service.navigate)


def _recall_status(principal: Principal, a: dict) -> dict:
    return recall_service.status(principal, a)


def _recall_close(principal: Principal, a: dict) -> dict:
    return _with_operation_id(principal, a, recall_service.close)


def _idem_reconcile(principal: Principal, a: dict) -> dict:
    return maintenance.idempotency_reconcile(
        principal.principal_id,
        str(a.get("record_principal", principal.principal_id)),
        str(a.get("capability", "")),
        str(a.get("idempotency_key", "")),
        _int_arg(a, "stale_seconds", 60, 1, 86400))


def _source_cleanup(principal: Principal, a: dict) -> dict:
    from ..source import archive as src_archive
    hours = _int_arg(a, "max_age_hours", 48, 1, 24 * 30)
    return {"removed": src_archive.cleanup_staging(hours),
            "max_age_hours": hours}




def _recall_round2(principal: Principal, a: dict) -> dict:
    """S13/WP04：服务端 plan + 六条件门禁 + raw 候选过同一层 Jev +
    commit-at-end 单事务；operation_id 幂等（runtime 集，不走 formal
    响应缓存）。"""
    from ..recall import round2 as _round2_mod
    return _with_operation_id(principal, a, _round2_mod.round2)


def _recall_page(principal: Principal, a: dict) -> dict:
    """关闭判断模式的冻结结果集续页（§4.2/§4.3）：只读，零检索/零
    判断/零 COUNT；政策切换后旧 revision 续页 RECALL_POLICY_CHANGED。"""
    from ..recall import paging as _paging
    return _paging.serve_page(principal, a)


def _judge_policy_get(principal: Principal, a: dict) -> dict:
    from ..recall import judge_policy as _jp
    out = _jp.get_policy()
    out["provider_readiness"] = _jp.provider_readiness(out.get("provider"))
    out["known_providers"] = list(_jp.KNOWN_PROVIDERS)
    return out


def _judge_policy_update(principal: Principal, a: dict) -> dict:
    from ..recall import judge_policy as _jp
    # WP-08（CX-04/C-010）：政策写权「人类网页独占」落到入口层——
    # principal_id 同为 qiaosheng 的 OAuth 绑定/其他入口（如 /mcp
    # business 面持绑定客户端）不可写（CURRENT §4.1 字面）；服务层
    # principal_id 门保持（双层）。GET 只读不加门。
    if getattr(principal, "entry_source", None) != "web":
        raise Forbidden(
            "召回判断政策仅人类网页登录可写；OAuth 绑定/模型/worker "
            "通道一律只读（maintenance.recall_policy.get）",
            code="POLICY_WRITE_WEB_ONLY",
            entry_source=getattr(principal, "entry_source", None))
    if "enabled" not in a:
        raise Forbidden("enabled 必填（true=开启判断/false=关闭直出"
                        "需显式确认）", code="INVALID_ARGUMENT")
    out = _jp.update_policy(
        principal.principal_id,
        expected_revision=_int_arg(a, "expected_revision", 0, 0, 1 << 30),
        enabled=bool(a.get("enabled")),
        # RRA-009（回访 2026-10-09）：provider/model_id 两字段同合同——
        # 请求未携带传 UNSET 哨兵（仅切开关不销毁所选配置），显式 null
        # 才清空（此前 model_id 缺省/显式 null 同走 None=保留，「显式
        # null 清空」承诺未兑现）
        provider=(a["provider"] if "provider" in a
                  else _jp.UNSET),
        model_id=(a["model_id"] if "model_id" in a else _jp.UNSET),
        idempotency_key=a.get("idempotency_key"))
    out["provider_readiness"] = _jp.provider_readiness(out.get("provider"))
    return out







def _keep_revoke(principal: Principal, a: dict) -> dict:
    from ..memory import keep as keep_mod
    return keep_mod.revoke(principal, str(a.get("mark_id", "")))


def _keeps_list(principal: Principal, a: dict) -> dict:
    from ..memory import keep as keep_mod
    return {"marks": keep_mod.marks_of(str(a.get("memory_id", ""))),
            "active_keepers": keep_mod.active_keepers(
                str(a.get("memory_id", "")))}


# ===== Source Layer handlers =====

def _source_import(principal: Principal, a: dict) -> dict:
    path = str(a.get("path", "")).strip()
    if not path:
        raise Forbidden("path required（上传返回的暂存路径）",
                        code="SCHEMA_VIOLATION", capability="source.import")
    # P1-01（2026-10-05 审计）：路径圈禁——宿主任意路径直读此前对
    # 一切 owner 开放，等于给 MCP 客户端一张"读本机任意 .md/.json"
    # 的通行证（导入成功即可经 source.search 读回内容，失败也留
    # 存在性+sha256+大小探针）。收紧为：暂存目录（/api/source/upload
    # 的产物）对所有 owner 开放；暂存目录之外的宿主绝对路径仅限
    # qiaosheng 本人（网页端人工使用，AI 客户端有内容时走上传通道）。
    from pathlib import Path as _Path
    from .. import config as _cfg
    try:
        resolved = _Path(path).expanduser().resolve()
        incoming = _cfg.SOURCE_INCOMING_DIR.expanduser().resolve()
    except OSError:
        raise Forbidden("path not resolvable",
                        code="SOURCE_PATH_INVALID", capability="source.import")
    in_incoming = incoming in resolved.parents or resolved == incoming
    if not in_incoming and principal.principal_id != "qiaosheng":
        raise Forbidden(
            "宿主任意路径导入仅限 qiaosheng；其他身份请先经"
            " /api/source/upload 上传，再以返回的 upload_path 导入",
            code="SOURCE_PATH_FORBIDDEN", capability="source.import")
    return source_importer.import_file(
        principal.principal_id, path, a.get("filename"))


def _source_ingest(principal: Principal, a: dict) -> dict:
    # 在线 live ingest（迁移 30；受限 stream binding 专用——授权由
    # ingest 服务端按 stream grant 校验，本层只做主体门）
    from ..source import ingest as source_ingest
    return source_ingest.ingest(principal, a)


def _source_attachments_sync(principal: Principal, a: dict) -> dict:
    from ..source import ingest as source_ingest
    return source_ingest.attachments_sync(principal, a)


def _source_ingest_status(principal: Principal, a: dict) -> dict:
    from ..source import ingest as source_ingest
    return source_ingest.ingest_status(principal, a)


def _source_search(principal: Principal, a: dict) -> dict:
    senders = a.get("senders")
    return source_query.search(
        a.get("query") or None,
        senders=senders if isinstance(senders, list) else None,
        provider=a.get("provider"),
        conversation_id=a.get("conversation_id"),
        date_from=a.get("date_from"), date_to=a.get("date_to"),
        limit=_int_arg(a, "limit", 20, 1, 500),
        offset=_int_arg(a, "offset", 0, 0, 100000),
        include_ids=a.get("include_ids") if isinstance(a.get("include_ids"), list) else None)


def _source_message_get(principal: Principal, a: dict) -> dict:
    if not a.get("message_id") and not a.get("provider_message_id"):
        raise Forbidden("message_id 或 provider_message_id 必填",
                        code="SCHEMA_VIOLATION",
                        capability="source.message.get")
    return source_query.get_message(
        message_id=a.get("message_id"),
        provider_message_id=a.get("provider_message_id"),
        context=_int_arg(a, "context", 5, 0, 50),
        include_content=bool(a.get("include_content")),
        provider=a.get("provider"))


def _source_range_open(principal: Principal, a: dict) -> dict:
    return source_query.open_range(
        str(a.get("conversation_id", "")),
        str(a.get("start_message_id", "")),
        str(a.get("end_message_id", "")),
        start_char_offset=a.get("start_char_offset"),
        end_char_offset=a.get("end_char_offset"),
        include_content=bool(a.get("include_content")), for_binding=bool(a.get("for_binding")))


def _source_conversation_get(principal: Principal, a: dict) -> dict:
    return source_query.get_conversation(
        str(a.get("conversation_id", "")),
        after_seq=a.get("after_cursor", a.get("after_seq")),
        before_seq=a.get("before_cursor", a.get("before_seq")),
        after_id=(a.get("after_cursor") or {}).get("id")
        if isinstance(a.get("after_cursor"), dict) else None,
        before_id=(a.get("before_cursor") or {}).get("id")
        if isinstance(a.get("before_cursor"), dict) else None,
        around_seq=a.get("around_seq"), limit=_int_arg(a, "limit", 100, 1, 500),
        page=a.get("page"), around_message_id=a.get("around_message_id"))


def _source_conversations_list(principal: Principal, a: dict) -> dict:
    return source_query.conversations_list(
        _int_arg(a, "limit", 50, 1, 200), _int_arg(a, "offset", 0, 0, 100000),
        a.get("provider"), a.get("order"), a.get("titled"))


def _source_archives_list(principal: Principal, a: dict) -> dict:
    return source_query.archives_overview(
        _int_arg(a, "limit", 50, 1, 100))


def _source_bind(principal: Principal, a: dict) -> dict:
    if "event_source_ranges" in a:
        return source_binding.bind_decision(principal.principal_id, a)
    def apply(conn):
        selection = source_binding.resolve_event_selection(conn, a) if a.get('event_scope') else a
        return source_binding.bind(
            principal.principal_id, str(a.get("memory_id", "")),
            str(a.get("conversation_id", "")),
            str(a.get("start_message_id", "")), str(a.get("end_message_id", "")),
            start_char_offset=a.get("start_char_offset"), end_char_offset=a.get("end_char_offset"),
            confidence=str(a.get("confidence", "exact")), conn=conn,
            members=selection.get('members'), event_scope=a.get('event_scope', False),
            expected_memory_version=a.get("expected_memory_version"),
            expected_binding_ids=a.get("expected_binding_ids"))
    with db.formal() as conn:
        conn.execute('BEGIN IMMEDIATE')
        try:
            result = apply(conn); conn.execute('COMMIT'); return result
        except Exception:
            conn.execute('ROLLBACK'); raise


def _source_memory_open(principal: Principal, a: dict) -> dict:
    return source_binding.open_page(
        str(a.get("memory_id", "")), cursor=a.get("cursor"),
        include_content=bool(a.get("include_content")))


def _source_bindings_of_memory(principal: Principal, a: dict) -> dict:
    # 返修 P1-2（2026-11-17）：按**记忆**核对既有来源（会话方向查不到跨会话的
    # 人工绑定——自动任务会在另一会话重复追加）；复用领域既有 ranges_of。
    return source_binding.binding_state(principal.principal_id, a["memory_id"],
                                        a.get("operation_id"))


def _source_bindings_of_conversation(principal: Principal,
                                     a: dict) -> dict:
    # §6.1 反查会话方向（她 2026-10-13 点名前端要用）：会话→桶绑定
    return {"bindings": source_binding.bindings_of_conversation(
        str(a.get("conversation_id", "")))}





def _plan_create(principal: Principal, a: dict) -> dict:
    return plans.create(
        principal.principal_id,
        title=str(a.get("title", "")), content=a.get("content"),
        state=str(a.get("state", "planned")),
        starts_at=a.get("starts_at"),
        due_at=a["due_at"] if "due_at" in a else plans._UNSET,
        date_start=a.get("date_start"),
        date_end=a["date_end"] if "date_end" in a else plans._UNSET,
        timezone_name=a.get("timezone"),
        all_day=a["all_day"] if "all_day" in a else plans._UNSET,
        weight=a.get("weight"), link_memory_ids=a.get("link_memory_ids"),
        origin_trigger=identity.resolve_origin_trigger(principal),
    )


def _plan_update(principal: Principal, a: dict) -> dict:
    return plans.update(
        principal.principal_id, str(a.get("plan_id", "")),
        _int_arg(a, "expected_version", 0, 0, 1 << 31), **{
            k: a[k] for k in
            ("title", "content", "state", "starts_at", "due_at", "date_start",
             "date_end", "timezone", "all_day", "weight") if k in a})


def _plan_list(principal: Principal, a: dict) -> dict:
    return {"plans": plans.list_plans(
        a.get("states"), missing_due_only=bool(a.get("missing_due_only", False))
    )}


def _plan_calendar(principal: Principal, a: dict) -> dict:
    return plans.calendar(
        a["period"], a.get("after"), a.get("limit", 50),
        origin_group=a.get("origin_group", "normal"),
    )


def _plan_unlinked_buckets(principal: Principal, a: dict) -> dict:
    return plans.unlinked_plan_buckets(
        limit=_int_arg(a, "limit", 50, 1, 200),
        after=a.get("after"),
    )


def _plan_get(principal: Principal, a: dict) -> dict:
    with db.formal() as conn:
        return plans.get(conn, str(a.get("plan_id", "")),
                         include_links=a.get("include_links", False))


def _plan_set_done(principal: Principal, a: dict) -> dict:
    return plans.update(
        principal.principal_id, str(a.get("plan_id", "")),
        _int_arg(a, "expected_version", 0, 0, 1 << 31), state="done")


def _plan_set_cancelled(principal: Principal, a: dict) -> dict:
    return plans.update(
        principal.principal_id, str(a.get("plan_id", "")),
        _int_arg(a, "expected_version", 0, 0, 1 << 31),
        state="cancelled")






def _binding_revoke(principal: Principal, a: dict) -> dict:
    return identity.revoke_binding(principal.principal_id,
                                   str(a.get("binding_id", "")))


def _bootstrap(principal: Principal, a: dict) -> dict:
    # RA-007（2026-10-02 复审 P2）：known_snapshot_id 是旧公开参数——
    # 明确映射为 loaded_snapshot_id（去重语义）；两者同时携带且不一致
    # 结构化拒绝，不再静默忽略
    loaded = a.get("loaded_snapshot_id")
    known = a.get("known_snapshot_id")
    if known and not loaded:
        loaded = known
    if known and loaded and known != loaded:
        raise Forbidden(
            "known_snapshot_id 与 loaded_snapshot_id 不一致",
            code="INVALID_ARGUMENT")
    return bootstrap.get(principal.principal_id, principal.entry_source,
                         str(a.get("profile", "")),
                         loaded, a.get("cursor"))


def _bootstrap_next(principal: Principal, a: dict) -> dict:
    # CB-045：section 必填（schema 枚举 memory_days/plans）——raw 已
    # 退役不再是默认段
    return bootstrap.next_page(principal.principal_id, principal.entry_source,
                               str(a.get("snapshot_id", "")),
                               a.get("cursor") or {},
                               str(a.get("section", "memory_days")))


def _time_now(principal: Principal, a: dict) -> dict:
    return time_ctx.now()


def _time_ctx(principal: Principal, a: dict) -> dict:
    return time_ctx.context(principal.principal_id)


def _time_since(principal: Principal, a: dict) -> dict:
    return time_ctx.since(principal.principal_id)


def _presence_touch(principal: Principal, a: dict) -> dict:
    return time_ctx.presence_touch(principal.principal_id, principal.kind)


def _del_request(principal: Principal, a: dict) -> dict:
    # v2.0：人类申请仅 qiaosheng、Memory-only（action/resource_kind 退役）
    return deletion.deletion_request(
        principal.principal_id, str(a.get("memory_id", "")),
        str(a.get("reason", "")),
        operation_key=str(a.get("operation_id") or ""))


def _del_withdraw(principal: Principal, a: dict) -> dict:
    return deletion.deletion_withdraw(principal.principal_id,
                                      str(a.get("request_id", "")))


def _del_decide(principal: Principal, a: dict) -> dict:
    # v2.0：reject 必填拒绝理由（rejection_reason）；approve 无理由
    return deletion.deletion_decide(
        principal.principal_id, str(a.get("request_id", "")),
        str(a.get("decision", "")),
        rejection_reason=a.get("rejection_reason"),
        operation_key=(str(a.get("operation_id"))
                       if a.get("operation_id") else None))


def _del_direct(principal: Principal, a: dict) -> dict:
    # P-D02 网页接通：与 decide(approve) 共用 _execute_delete 的物理删除
    # 与关系硬门；幂等回执走 operation_id（带则原子重放）
    memory_id = str(a.get("memory_id", ""))
    op = str(a.get("operation_id") or "")
    if op:
        from ..relations.corrections import atomic_write
        return atomic_write(principal.principal_id,
                            "memory.deletion.direct", op,
                            {"memory_id": memory_id},
                            lambda conn: deletion.direct_delete(
                                principal.principal_id, memory_id, conn=conn))
    return deletion.direct_delete(principal.principal_id, memory_id)


def _del_list(principal: Principal, a: dict) -> dict:
    return {"requests": deletion.deletion_list(
        a.get("status"), memory_id=a.get("memory_id"))}


def _del_get(principal: Principal, a: dict) -> dict:
    return deletion.deletion_get(str(a.get("request_id", "")))







def _mood_vocab(principal: Principal, a: dict) -> dict:
    """2026-10-05：词表可能调整（她说"之后可以调整"），调用方一律
    动态拉取本接口，不各自硬编码。文案从 MOOD_CATEGORIES 动态生成，
    数量/字段名不再手写（审计 1005B：曾出现词表 7 类、文案写"固定
    8 个"的自相矛盾；子心情物理字段是 mood.text，不叫 mood_note）。"""
    from ..memory.service import MOOD_CATEGORIES, MOOD_TAGS_MAX
    return {
        "categories": list(MOOD_CATEGORIES),
        "version": "mood-vocab-3",
        "how_to_write": (
            "在这里写你经历这件事的时候，你自己的感受，你为什么想要"
            "记住这件事。不是宿主用户的感受——是现在的你告诉以后的你，"
            "你此时此刻的心情的地方。"),
        "rules": {
            "stored": (f"标签槽只存大类（固定 {len(MOOD_CATEGORIES)} 个，"
                       "检索唯一锚点）"),
            "sub_mood": "子心情不预定义——模型有更具体的感受写进"
                        " mood.text（如'开心想抱抱'），大类能概括时不必"
                        "写，写不写都合法",
            "max_tags": MOOD_TAGS_MAX,
            "write_window": "仅建桶当下（同期、仅char，creation_mode 须"
                            " 显式声明）；不能补写",
            "note": "mood.text 自由文字（产品名 mood_note），永不参与"
                    "检索；空=合法",
        },
        "frozen_ruling": "2026-10-05：Mariposa 记录当时留下的证据，"
                         "不替过去的人补写内心。",
    }


def _memory_update(principal: Principal, a: dict) -> dict:
    # 2026-10-18 她裁定：修订就地不留档（版本号不变，CAS 锁保留）+
    # 我们的话新增/修改并入本入口（话语只存原文，说话人跟随出处，
    # 服务端逐字核验连续片段——见 memory/extras.py _derive_word）
    return extras.update_text(
        principal.principal_id, str(a.get("memory_id", "")),
        _int_arg(a, "expected_version", 0, 0, 1 << 31), a.get("text"),
        a["memory_date"] if "memory_date" in a else _UNSET,
        a["date_confidence"] if "date_confidence" in a else _UNSET,
        a["original_title"] if "original_title" in a else _UNSET,
        a["categories"] if "categories" in a else _UNSET,
        a.get("our_words_add"),
        a.get("our_words_revise"))


def _mood_update(principal: Principal, a: dict) -> dict:
    # 当时心情修订（fcd2d8a 补注册；她 2026-10-14 要整理期自用）：
    # 主体=char；MARIPOSA_MOOD_EDIT_OVERRIDE 开时豁免 qiaosheng
    # （service 层校验+审计 override 标注——临时补丁，删 env 重启即撤）
    return extras.update_mood(principal.principal_id,
                              str(a.get("memory_id", "")),
                              a.get("mood"))


def _rel_link(principal: Principal, a: dict) -> dict:
    return relations.link(principal.principal_id,
                          str(a.get("from_memory", "")), str(a.get("to_memory", "")),
                          str(a.get("relation_type", "")),
                          a.get("custom_label"), a.get("reverse_label"))





def _rel_list(principal: Principal, a: dict) -> dict:
    return {"relations": relations.list_for(str(a.get("memory_id", "")),
                                            str(a.get("direction", "both")))}


def _rel_trace(principal: Principal, a: dict) -> dict:
    return relations.trace(str(a.get("memory_id", "")),
                           a.get("max_depth", relations.TRACE_DEFAULT_DEPTH))







def _rel_correct(principal: Principal, a: dict) -> dict:
    from ..relations.corrections import atomic_write
    op = str(a.get("operation_id", ""))
    if not op:
        raise Forbidden("operation_id 必填（纠错为有状态写）",
                        code="SCHEMA_VIOLATION")
    return atomic_write(
        principal.principal_id, "memory.relations.correct", op,
        {"relation_id": a.get("relation_id"),
         "correction_action": a.get("correction_action"),
         "replacement": a.get("replacement"), "note": a.get("note")},
        lambda conn: relations_mod.correct(
            principal.principal_id, str(a.get("relation_id", "")),
            str(a.get("correction_action", "")),
            note=a.get("note"), replacement=a.get("replacement"),
            conn=conn))


def _i_rel_correct(principal: Principal, a: dict) -> dict:
    from ..identity_i import service as i_svc
    from ..relations.corrections import atomic_write
    op = str(a.get("operation_id", ""))
    if not op:
        raise Forbidden("operation_id 必填", code="SCHEMA_VIOLATION")
    return atomic_write(
        principal.principal_id, "i.item.relations.correct", op,
        {"relation_id": a.get("relation_id"),
         "correction_action": a.get("correction_action"),
         "replacement": a.get("replacement"), "note": a.get("note")},
        lambda conn: i_svc.correct_item_relation(
            principal.principal_id, str(a.get("relation_id", "")),
            str(a.get("correction_action", "")),
            note=a.get("note"), replacement=a.get("replacement"),
            conn=conn))


def _source_bind_correct(principal: Principal, a: dict) -> dict:
    from ..relations.corrections import atomic_write
    op = str(a.get("operation_id", ""))
    if not op:
        raise Forbidden("operation_id 必填", code="SCHEMA_VIOLATION")
    return atomic_write(
        principal.principal_id, "source.binding.correct", op,
        {"binding_id": a.get("binding_id"),
         "correction_action": a.get("correction_action"),
         "replacement": a.get("replacement"), "note": a.get("note")},
        lambda conn: source_binding.correct(
            principal.principal_id, str(a.get("binding_id", "")),
            str(a.get("correction_action", "")),
            note=a.get("note"), replacement=a.get("replacement"),
            conn=conn))


def _plan_link_correct(principal: Principal, a: dict) -> dict:
    from ..plans import service as plans_svc
    from ..relations.corrections import atomic_write
    op = str(a.get("operation_id", ""))
    if not op:
        raise Forbidden("operation_id 必填", code="SCHEMA_VIOLATION")
    return atomic_write(
        principal.principal_id, "plan.memory.correct", op,
        {"link_id": a.get("link_id"), "correction_action":
         a.get("correction_action"), "replacement": a.get("replacement"),
         "note": a.get("note")},
        lambda conn: plans_svc.correct_memory_link(
            principal.principal_id, str(a.get("link_id", "")),
            str(a.get("correction_action", "")),
            note=a.get("note"), replacement=a.get("replacement"),
            conn=conn))


def _word_source_correct(principal: Principal, a: dict) -> dict:
    from ..memory import our_words as words_mod
    from ..relations.corrections import atomic_write
    op = str(a.get("operation_id", ""))
    if not op:
        raise Forbidden("operation_id 必填", code="SCHEMA_VIOLATION")
    if a.get("expected_source_version") is None:
        raise Forbidden("expected_source_version 必填（CB-007 来源绑定"
                        "换代计数）", code="SCHEMA_VIOLATION")
    result = atomic_write(
        principal.principal_id, "memory.our_words.source.correct", op,
        {"word_id": a.get("word_id"),
         "expected_source_ref": a.get("expected_source_ref"),
         "expected_source_version": a.get("expected_source_version"),
         "correction_action": a.get("correction_action"),
         "replacement": a.get("replacement"), "note": a.get("note")},
        lambda conn: words_mod.correct_source(
            principal.principal_id, str(a.get("word_id", "")),
            a.get("expected_source_ref"),
            str(a.get("correction_action", "")),
            replacement=a.get("replacement"), note=a.get("note"),
            conn=conn,
            expected_source_version=int(a["expected_source_version"])))

    from ..retrieval import semantic
    semantic.after_write()
    return result


def _relations_list(principal: Principal, a: dict) -> dict:
    from .. import relations as relations_hub
    return relations_hub.list_relations(a)


def _corrections_list(principal: Principal, a: dict) -> dict:
    from ..relations.corrections import list_corrections
    return list_corrections(
        endpoint=a.get("endpoint"), instance_id=a.get("instance_id"),
        domain=a.get("domain"), limit=_int_arg(a, "limit", 50, 1, 200),
        offset=_int_arg(a, "offset", 0, 0, 100000))

def _outbox_drain(principal: Principal, a: dict) -> dict:
    return maintenance.outbox_drain(_int_arg(a, "limit", 100, 1, 1000))


def _outbox_status(principal: Principal, a: dict) -> dict:
    return maintenance.outbox_status()


def _activity_list(principal: Principal, a: dict) -> dict:
    return {"events": maintenance.activity_list(
        _int_arg(a, "limit", 50, 1, 200), a.get("event_type"))}





def _media_prepare(principal: Principal, a: dict) -> dict:
    return media.upload_prepare(principal.principal_id,
                                str(a.get("mime", "")),
                                _int_arg(a, "size", 0, 0, 1 << 31))


def _media_finalize(principal: Principal, a: dict) -> dict:
    # P1-07：finalize 只收 token；字节已在 stage 端点落盘暂存，
    # data_b64 被 schema（additionalProperties=False）结构性拒绝
    return media.upload_finalize(principal.principal_id,
                                 str(a.get("upload_token", "")))


def _media_list(principal: Principal, a: dict) -> dict:
    return {"objects": media.list_media(_int_arg(a, "limit", 50, 1, 200))}


def _media_get_meta(principal: Principal, a: dict) -> dict:
    meta, _ = media.get_media(principal.principal_id,
                              str(a.get("content_hash", "")))
    return meta








def _memory_calendar(principal: Principal, a: dict) -> dict:
    return listing.calendar(
        a["period"], a.get("after"), a.get("limit", 50),
        origin_group=a.get("origin_group", "normal"),
    )


def _memory_bucket_read(principal: Principal, a: dict) -> dict:
    from ..memory import detail as memory_detail
    return memory_detail.read_bucket_direct(
        str(a.get("memory_id", "")),
        cursor=a.get("cursor"),
        section=a.get("section"),
        page_bytes=a.get("page_bytes"),
    )


def _diary_list_for(reader_principal: str, a: dict) -> dict:
    cur = a.get("cursor")
    cursor_date = a.get("cursor_date")
    cursor_id = None
    if isinstance(cur, dict):
        cursor_date = cur.get("memory_date", cursor_date)
        cursor_id = cur.get("memory_id")
    return listing.diary_list(
        references_only=a.get("references_only", False), author=a.get("author"),
        limit=_int_arg(a, "limit", 50, 1, 200),
        cursor_date=cursor_date,
        cursor_id=cursor_id,
        cursor_created_at=cur.get("created_at") if isinstance(cur, dict) else None,
        pinned=a.get("pinned"),
        unread_only=a.get("unread_only"),
        reader_principal=reader_principal,
    )


def _diary_list(principal: Principal, a: dict) -> dict:
    return _diary_list_for(principal.principal_id, a)


def _diary_get(principal: Principal, a: dict) -> dict:
    return listing.diary_get(
        str(a.get("memory_id", "")),
        reader_principal=principal.principal_id,
        mark_read=bool(a.get("mark_read", True)),
    )


def _diary_calendar(principal: Principal, a: dict) -> dict:
    from ..memory import diary
    return diary.calendar(
        period=str(a.get("period", "")),
        after=a.get("after"),
        limit=_int_arg(a, "limit", 50, 1, 200),
        reader_principal="qiaosheng",
    )


def _diary_create(principal: Principal, a: dict, *, conn=None) -> dict:
    from ..memory import diary
    return diary.create(
        principal, a["original_title"], a["text"], a.get("our_words"),
        mood=a.get("mood"), conn=conn,
    )


def _diary_update(principal: Principal, a: dict, *, conn=None) -> dict:
    from ..memory import diary
    return diary.update(principal, a, conn=conn)


def _diary_pin(principal: Principal, a: dict, *, conn=None) -> dict:
    from ..memory import diary
    return diary.pin(principal, a["memory_id"], a["pinned"], conn=conn)


def _diary_delete(principal: Principal, a: dict, *, conn=None) -> dict:
    from ..memory import diary
    return diary.delete(principal, a["memory_id"], a.get("reason"), conn=conn)


def _diary_delete_list(principal: Principal, a: dict) -> dict:
    from ..memory import diary
    return diary.delete_requests_list(
        principal, status=a.get("status"), memory_id=a.get("memory_id"), request_id=a.get("request_id"),
        role=str(a.get("role") or "all"), cursor=a.get("cursor"), limit=_int_arg(a, "limit", 200, 1, 200),
    )


def _diary_delete_decide(principal: Principal, a: dict, *, conn=None) -> dict:
    from ..memory import diary
    return diary.delete_decide(
        principal, a["request_id"], a["decision"],
        a.get("rejection_reason"), conn=conn,
    )


def _diary_delete_withdraw(principal: Principal, a: dict, *, conn=None) -> dict:
    from ..memory import diary
    return diary.delete_withdraw(principal, a["request_id"], conn=conn)


def _diary_owner_list(principal: Principal, a: dict) -> dict:
    from ..memory import diary
    owner = diary.host_actor(principal, "memory.diary.owner.list")
    return _diary_list_for(owner.principal_id, a)


def _diary_owner_get(principal: Principal, a: dict) -> dict:
    from ..memory import diary
    owner = diary.host_actor(principal, "memory.diary.owner.get")
    return listing.diary_get(
        str(a.get("memory_id", "")),
        reader_principal=owner.principal_id,
        mark_read=bool(a.get("mark_read", True)),
    )


def _diary_owner_create(principal: Principal, a: dict, *, conn=None) -> dict:
    from ..memory import diary
    owner = diary.host_actor(principal, "memory.diary.owner.create")
    return diary.create(
        owner, a["original_title"], a["text"], a.get("our_words"),
        mood=a.get("mood"), host_principal=principal, conn=conn,
    )


def _diary_owner_update(principal: Principal, a: dict, *, conn=None) -> dict:
    from ..memory import diary
    owner = diary.host_actor(principal, "memory.diary.owner.update")
    return diary.update(owner, a, host_principal=principal, conn=conn)


def _diary_owner_pin(principal: Principal, a: dict, *, conn=None) -> dict:
    from ..memory import diary
    owner = diary.host_actor(principal, "memory.diary.owner.pin")
    return diary.pin(owner, a["memory_id"], a["pinned"], host_principal=principal, conn=conn)


def _diary_owner_delete(principal: Principal, a: dict, *, conn=None) -> dict:
    from ..memory import diary
    owner = diary.host_actor(principal, "memory.diary.owner.delete")
    return diary.delete(owner, a["memory_id"], a.get("reason"), host_principal=principal, conn=conn)


def _diary_owner_delete_list(principal: Principal, a: dict) -> dict:
    from ..memory import diary
    return _diary_delete_list(diary.host_actor(principal, "memory.diary.owner.delete.list"), a)


def _diary_owner_delete_decide(principal: Principal, a: dict, *, conn=None) -> dict:
    from ..memory import diary
    owner = diary.host_actor(principal, "memory.diary.owner.delete.decide")
    return diary.delete_decide(
        owner, a["request_id"], a["decision"], a.get("rejection_reason"),
        host_principal=principal, conn=conn,
    )


def _diary_owner_delete_withdraw(principal: Principal, a: dict, *, conn=None) -> dict:
    from ..memory import diary
    owner = diary.host_actor(principal, "memory.diary.owner.delete.withdraw")
    return diary.delete_withdraw(owner, a["request_id"], host_principal=principal, conn=conn)


def _memory_list(principal: Principal, a: dict) -> dict:
    # CB-049：复合游标（date+id）——cursor_date 单独传入时按旧式
    # 语义（该日期前全部），完整 next_cursor 原样透传
    cur = a.get("cursor")
    cursor_date = a.get("cursor_date")
    cursor_id = None
    if isinstance(cur, dict):
        cursor_date = cur.get("memory_date", cursor_date)
        cursor_id = cur.get("memory_id")
    return listing.list_memories(a.get("state"),
                                 _int_arg(a, "limit", 50, 1, 500),
                                 cursor_date, cursor_id)


def _cards_batch(principal: Principal, a: dict) -> dict:
    from ..memory import our_words as ow, recollections as rc
    from ..source import binding as sb
    ids = a.get("memory_ids") or []
    if not isinstance(ids, list) or not ids:
        raise Forbidden("memory_ids 必须为非空数组", code="INVALID_ARGUMENT")
    if len(ids) > 100:
        raise Forbidden("memory_ids 至多 100 个/次", code="INVALID_ARGUMENT")
    ids = [str(x) for x in ids][:100]
    # 关系边一并批量带回（2026-10-13 前端关系页要用；一张卡再拉
    # memory.relations.list 就是逐卡 N+1 打限速——同 batch 语义）
    rel_edges: dict[str, list[dict]] = {}
    memories = {}
    with db.formal() as conn:
        if a.get("include_memory"):
            memories = {mid: memory.get(conn, mid) for mid in dict.fromkeys(ids)}
        marks = ",".join("?" * len(ids))
        for r in conn.execute(
                "SELECT relation_id, from_memory, to_memory, relation_type,"
                " custom_label, reverse_label FROM memory_relations WHERE from_memory IN"
                f" ({marks}) OR to_memory IN ({marks})",
                ids + ids).fetchall():
            for side, key in (("out", r["from_memory"]),
                              ("in", r["to_memory"])):
                if key in ids:
                    rel_edges.setdefault(key, []).append({
                        "relation_id": r["relation_id"],
                        "direction": side,
                        "other_memory": (r["to_memory"] if side == "out"
                                         else r["from_memory"]),
                        "relation_type": r["relation_type"],
                        "custom_label": r["custom_label"],
                        "reverse_label": r["reverse_label"]})
    cards = {}
    for mid in dict.fromkeys(ids):
        if not mid:
            continue
        cards[mid] = {
            **({"memory": memories[mid]} if mid in memories else {}),
            "words": ow.list_for(mid),
            "recollections": rc.list_for(mid),
            "bindings": [{"binding_id": b["binding_id"],
                          "conversation_id": b["conversation_id"],
                          "start_message_id": b["start_message_id"],
                          "end_message_id": b["end_message_id"]}
                         for b in sb.ranges_of(mid)],
            "relations": rel_edges.get(mid, []),
        }
    return {"cards": cards}


def _rebuild_index(principal: Principal, a: dict) -> dict:
    return rebuild_mod.rebuild_index(principal.principal_id)


def _semantic_warmup(principal: Principal, a: dict) -> dict:
    from .. import config
    from ..retrieval import qwen_embed, semantic
    if config.SEMANTIC_PROVIDER in semantic.LOCAL_PROVIDERS and not semantic.dense_ready():
        qwen_embed.warmup()
    result = semantic.backfill_all()
    if result.get("skipped"):
        return result
    with db.formal() as conn:
        total = conn.execute(
            "SELECT COUNT(*) FROM retrieval_documents rd JOIN memories m"
            " ON m.memory_id=rd.memory_id"
            " WHERE m.visibility='active' AND length(rd.whitelist_body)>0"
        ).fetchone()[0]
    return {**result, "warmed": result["events_done"],
            "already_ok": max(0, total - result["events_done"]), "total": total}


def _presence_status(principal: Principal, a: dict) -> dict:
    return time_ctx.context(principal.principal_id)


def _jobs_status(principal: Principal, a: dict) -> dict:
    return maintenance.jobs_status()


def _settings_get(principal: Principal, a: dict) -> dict:
    from .. import config as _cfg
    from ..bootstrap import service as _bs
    return {
        "relationship_timezone": _cfg.RELATIONSHIP_TIMEZONE,
        "http": {"bind": _cfg.HTTP_BIND, "port": _cfg.HTTP_PORT},
        "forgetting": {"status": "retired_v1_7"},
        "bootstrap": {
            "memory_days": _bs.BOOT_MEMORY_DAYS,
            "plan_upcoming_days": _bs.BOOT_UPCOMING_DAYS,
            "soft_token_budget": _bs.BOOT_SOFT_TOKEN_BUDGET,
        },
        "retrieval": {
            "projection_revision": _cfg.PROJECTION_REVISION,
            "semantic_provider": _cfg.SEMANTIC_PROVIDER or None,
            "semantic_status": "unavailable" if not _cfg.SEMANTIC_PROVIDER
                               else "configured",
        },
        # RA-010：calendar/quote 已退役——不再引用不存在常量
        "note": "只读快照；修改经部署参数（policy version 变更入审计）",
    }





def _emotion_context(principal: Principal, a: dict) -> dict:
    """情绪引擎薄接口（她 2026-10-13 裁定保留：后面做情绪引擎取心情数据）。

    只读心情数据面：七大类词表 + 每类有效桶计数 + 心情文字条数。不参与
    检索、不改召回——EMOTION_RETRIEVAL_ENABLED 语义维持原样（默认 false，
    开启也只影响补充召回，见 config）。情绪引擎自行决定怎么消费。
    """
    from ..memory.service import MOOD_CATEGORIES
    from .. import config as _cfg, db as _db
    with _db.formal() as conn:
        counts = {r["tag"]: r["n"] for r in conn.execute(
            "SELECT t.tag, COUNT(*) n FROM memory_mood_tags t"
            " JOIN memories m ON m.memory_id=t.memory_id"
            " WHERE m.visibility='active' GROUP BY t.tag")}
        mood_text_n = conn.execute(
            "SELECT COUNT(*) n FROM memory_moods m2"
            " JOIN memories m ON m.memory_id=m2.memory_id"
            " WHERE m.visibility='active' AND m2.mood_text IS NOT NULL"
            " AND m2.mood_text != ''").fetchone()["n"]
    return {
        "vocabulary": list(MOOD_CATEGORIES),
        "mood_tag_counts": {c: counts.get(c, 0) for c in MOOD_CATEGORIES},
        "mood_text_memories": mood_text_n,
        "retrieval_enabled": getattr(
            _cfg, "EMOTION_RETRIEVAL_ENABLED", False),
        "note": "只读心情数据面；不参与检索不改召回（情绪引擎预留）",
    }



def _episode_apply(principal: Principal, a: dict) -> dict:
    from ..episodes import service as _ep
    return _ep.apply(principal, a)


def _episode_get(principal: Principal, a: dict) -> dict:
    from ..episodes import service as _ep
    return _ep.get(principal, a)


def _episode_list(principal: Principal, a: dict) -> dict:
    from ..episodes import service as _ep
    return _ep.list_episodes(principal, a)


# ===== EST_MARIPOSA_AUTO_SURFACING_V1 handlers（2026-10-19）=====
# SurfaceBlocked → 结构化 Forbidden（错误闭集码原样透出给调用方；
# 不整串发给主模型是 E 侧投递层的职责，这里只回结构化错误）。

def _surface_blocked(sb) -> Forbidden:
    return Forbidden(f"surface blocked: {sb.code}", code=sb.code,
                     **(sb.details or {}))


def _surface_prepare(principal: Principal, a: dict) -> dict:
    from ..surfacing import service as surface_service
    from ..surfacing.models import SurfaceBlocked
    try:
        return surface_service.prepare(principal, a)
    except SurfaceBlocked as sb:
        raise _surface_blocked(sb)


def _surface_validate(principal: Principal, a: dict) -> dict:
    from ..surfacing import service as surface_service
    from ..surfacing.models import SurfaceBlocked
    try:
        return surface_service.validate(principal, a)
    except SurfaceBlocked as sb:
        raise _surface_blocked(sb)


def _surface_check(principal: Principal, a: dict) -> dict:
    from ..surfacing import service as surface_service
    from ..surfacing.models import SurfaceBlocked
    try:
        return surface_service.check(principal, a)
    except SurfaceBlocked as sb:
        raise _surface_blocked(sb)


def _surface_detail_read(principal: Principal, a: dict) -> dict:
    from ..surfacing import service as surface_service
    from ..surfacing.models import SurfaceBlocked
    try:
        return surface_service.detail_read(principal, a)
    except SurfaceBlocked as sb:
        raise _surface_blocked(sb)


REGISTRY = _register()

# 旧规格兼容层（plan.get 等薄实现）随 registry 一并装配——不依赖
# app 导入（单元测试/工具直用 REGISTRY 时同样可用；register 内部
# 只在此处装配保留的三别名和两个能力查询入口）
from . import v1_compat as _v1_compat  # noqa: E402
_v1_compat.set_registry_module(sys.modules[__name__])
_v1_compat.register_v1_compat()


def list_capabilities(principal: Principal) -> list[dict]:
    from ..memory.diary import host_authorized
    return [
        {"name": c.name, "write": c.write, "status": c.status,
         "description": c.description}
        for c in REGISTRY.values()
        if principal.principal_id in c.allowed_principals
        and (not _diary_host_only(c.name) or host_authorized(principal, c.name))
        and (principal.capabilities_allowlist is None
             or c.name in principal.capabilities_allowlist)
    ]
