#!/usr/bin/env python3
"""同步 estómago 内置绑定（estomago_builtin）的 capabilities_allowlist（2026-10-22 她指令）。

背景：estómago 主模型凭据是受限白名单 binding（jiaming 主体）。发币时白名单=14 项；
后续 est 侧新增了 I 面/计划/订正/删除评审/原话/keep/关系/recollections 等工具，
白名单从未同步——char调用 memory_i_write 被 FORBIDDEN（I_FORBIDDEN，
2026-10-22 她报障"mariposa 的 I char说不会写"）。这正是
issue_estomago_hold_token.py 护栏注释警告的场景。

本脚本只做白名单热更新（不换 token、不重启——绑定在请求时读库，立即生效）：
  - 目标：全部未撤销的 estomago_builtin 绑定（jiaming 主体）
  - 备份：改前把旧 JSON 原样写入同目录 allowlist-backup-<时间>.json（可手工回滚）
  - 幂等：已是目标值则跳过
  - 白名单来源：est 调用面清点（apps/host 全部 mariposa 能力调用，
    jiaming 主体；surfacing 四项走 estomago_surface 专用 binding 不在此列；
    source.ingest* 走 worker 归档 binding 不在此列）。

用法（生产，改库前自动备份）：
  cd <mariposa 仓> && MARIPOSA_ROOT=<生产根> .venv/bin/python scripts/update_estomago_builtin_allowlist.py [--dry-run]

回滚：把备份文件里的旧数组写回 client_bindings.capabilities_allowlist 即可。
"""
import argparse
import datetime as dt
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from mariposa import db  # noqa: E402

ENTRY_SOURCE = "estomago_builtin"

# est jiaming 主体的当前全部调用面（2026-10-22 清点；与 issue_estomago_hold_token.py 同步维护）
ALLOWLIST = [
    # —— hold 面（原 14 项原样保留，含已不在调用面的 recall.status/accept/reject 三项——
    #    白名单只做加法不做减法，防未清点路径回归）——
    "memory.hold", "memory.hold.status", "memory.mood.vocab",
    "bootstrap.get", "bootstrap.next",
    "memory.recall.start", "memory.recall.refine", "memory.recall.page",
    # 2026-11-16 她裁定：清单与 E 调用面对齐、旧项退役——recall.status/accept
    # E 客户端已零调用（Codex 审计反向对账），从清单移除；reject 仍在调用面保留。
    "memory.recall.reject",
    # 2026-11-16 她裁定（Codex 审计 P1-7）：E 既有调用面补齐——此前缺这 5 项导致
    # 深搜/情绪上下文/计划关联纠错/I 关联纠错/关系追踪被 FORBIDDEN。
    "memory.recall.round2", "emotion.context.get",
    "plan.memory.correct", "i.item.relations.correct",
    "memory.relations.trace",
    "episode.apply", "episode.get", "episode.list",
    # —— I 面（本次修复主目标：char自维护 I 条目）——
    "i.get", "i.versions.read",
    "i.items.list", "i.item.get",
    "i.item.create", "i.item.revise", "i.item.restore", "i.item.history",
    # —— 计划面（包2 DBG-02 2026-11-16：补 complete/cancel——M 领域早已实现、E 工具面
    #    已接，此前生产绑定缺这两项导致模型无法完成/取消计划）——
    "plan.create", "plan.update", "plan.list", "plan.get",
    "plan.complete", "plan.cancel",
    # 2026-11-27 日历统一映射裁定：计划日历、待补关联入口、完整桶直读与独立日记只读面
    "plan.calendar", "plan.unlinked_buckets",
    "memory.bucket.read",
    "memory.diary.list", "memory.diary.get", "memory.diary.calendar",
    "memory.diary.create", "memory.diary.update", "memory.diary.pin",
    "memory.diary.delete", "memory.diary.delete.list",
    "memory.diary.delete.decide", "memory.diary.delete.withdraw",
    "memory.diary.owner.list", "memory.diary.owner.get",
    "memory.diary.owner.create", "memory.diary.owner.update", "memory.diary.owner.pin",
    "memory.diary.owner.delete", "memory.diary.owner.delete.list",
    "memory.diary.owner.delete.decide", "memory.diary.owner.delete.withdraw",
    # —— 订正/关系面 ——
    "memory.relations.correct", "memory.relations.link", "memory.relations.list",
    "relations.corrections.list", "source.binding.correct",
    # 包2 P1-3（Codex 审计 2026-11-16）：BIND 付费判断前查既有绑定（只读，防人工来源被自动追加）
    "source.bindings.of_conversation",
    # 返修 P1-2（2026-11-17）：按记忆核对既有来源（跨会话人工绑定防护，只读）
    "source.bindings.of_memory",
    # 包2 批C BIND-05：午夜来源绑定写入（E SourceBindingService→M 领域服务；2026-11-16 首批 31 条 FORBIDDEN 根因）
    "source.binding.bind",
    "memory.our_words.source.correct",
    # —— 原话（recollections）面 ——
    "memory.recollections.append", "memory.recollections.list", "memory.recollections.revise",
    # —— 桶读/维护面 ——
    "memory.calendar", "memory.open", "memory.get", "memory.update", "memory.view.confirm",
    "memory.keep.revoke", "memory.keeps.list",
    # est 宿主心跳：完整合格候选的只读分页，沿既有 HTTP 绑定调用。
    "memory.list",
    # —— 删除评审面（char决定侧）——
    "memory.deletion.decide", "memory.deletion.get", "memory.deletion.list",
    # —— 媒体正本面（相册重构 P2，GLM_ALBUM_REFACTOR_EXECUTION 20261108）——
    # E 侧 apps/host MediaService 经主凭据把媒体字节落正到 M（prepare/finalize 走
    # capability 面；stage PUT 与 object GET 是字节端点，只验 binding 不走白名单）。
    "media.upload.prepare", "media.upload.finalize",
    # —— 存档文本检索（相册整改 ALB-13，2026-11-08）：archives_search 工具经主凭据
    # 调 source.search（include_ids 限定存档消息集；不参与普通 Recall）。
    "source.search",
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    target = json.dumps(ALLOWLIST, ensure_ascii=False)
    with db.formal() as conn:
        rows = conn.execute(
            "SELECT binding_id, principal_id, revoked, capabilities_allowlist "
            "FROM client_bindings WHERE entry_source = ? AND principal_id = 'jiaming' AND revoked = 0",
            (ENTRY_SOURCE,),
        ).fetchall()
        if not rows:
            print("没有未撤销的 estomago_builtin 绑定——先确认发币记录")
            return 1

        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        backup_path = Path(__file__).resolve().parent / f"allowlist-backup-{stamp}.json"
        pending = [r for r in rows if r["capabilities_allowlist"] != target]
        for r in rows:
            if r["capabilities_allowlist"] == target:
                print(f"{r['binding_id']}: 已是目标白名单（{len(ALLOWLIST)} 项），跳过")

        if not pending:
            print("无需变更。")
            return 0

        if args.dry_run:
            for r in pending:
                old = r["capabilities_allowlist"]
                print(f"{r['binding_id']}: dry-run——将从 {len(json.loads(old)) if old else 'unrestricted'} 项更新为 {len(ALLOWLIST)} 项")
            return 0

        # 复审安全顺序：先写旧值备份并核对落盘，再执行 UPDATE
        backup_payload = json.dumps(
            {r["binding_id"]: r["capabilities_allowlist"] for r in rows},
            ensure_ascii=False, indent=2,
        ) + "\n"
        backup_path.write_text(backup_payload, encoding="utf-8")
        print(f"旧值备份已写入：{backup_path}")

        for r in pending:
            written = conn.execute(
                "UPDATE client_bindings SET capabilities_allowlist = ? WHERE binding_id = ?"
                " AND entry_source = ? AND principal_id = 'jiaming' AND revoked = 0",
                (target, r["binding_id"], ENTRY_SOURCE),
            )
            if written.rowcount:
                print(f"{r['binding_id']}: 白名单已更新为 {len(ALLOWLIST)} 项（principal={r['principal_id']}）")

    print("立即生效（请求时读库）；回滚=把备份内旧值写回 capabilities_allowlist。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
