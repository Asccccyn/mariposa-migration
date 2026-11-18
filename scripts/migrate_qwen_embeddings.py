#!/usr/bin/env python3
"""SOL_R31（2026-11-16 包3）D2：Qwen3-Embedding-4B 目标空间向量迁移。

用途：在隔离 DB 副本上验证迁移；获准后对生产库执行（成对切换
MARIPOSA_SEMANTIC_PROVIDER=qwen3e4b 与本迁移同一批完成）。

行为：
- 只写 Qwen model key 的向量（memory_embeddings / word_embeddings）；
  同对象同投影 hash 已有向量即跳过（幂等、可中断续跑、不重算）；
- 不修改记忆/日期/关系/绑定等任何业务行；不动旧 BGE 行
  （--purge-bge 且覆盖核对通过后才清理）；
- BGE 时代旧查询缓存不属本脚本职责（无此表）。

用法：
  MARIPOSA_ROOT=<runtime根> python scripts/migrate_qwen_embeddings.py <db.sqlite3> [--limit N] [--purge-bge]

输出：分母/已合格/新嵌/跳过原因与 BGE 残留计数（JSON 到 stdout）。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "backend"))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("db")
    parser.add_argument("--limit", type=int, default=0,
                        help="只处理前 N 个缺项（0=不限，验证时可限小）")
    parser.add_argument("--purge-bge", action="store_true",
                        help="覆盖核对通过后删除 BGE model key 的旧向量行")
    args = parser.parse_args()

    os.environ.setdefault("MARIPOSA_SEMANTIC_PROVIDER", "qwen3e4b")
    from mariposa import config, db
    from pathlib import Path as _P
    # 指向目标库（隔离副本/生产库显式传入；不回退默认数据根）
    config.FORMAL_DB = _P(args.db)
    from mariposa.retrieval import qwen_embed, semantic, words_semantic

    if config.SEMANTIC_PROVIDER != "qwen3e4b":
        print(json.dumps({"error": "provider_not_qwen",
                          "provider": config.SEMANTIC_PROVIDER}))
        return 2
    if not qwen_embed.available():
        print(json.dumps({"error": "weights_missing",
                          "model_root": qwen_embed.model_root()}))
        return 2
    warm = qwen_embed.warmup()
    report: dict = {"warmup": warm, "model": semantic.QWEN_MODEL_NAME}

    with db.formal() as conn:
        report["backfill"] = semantic.backfill_missing(
            conn, limit=args.limit or 10 ** 9)
        total_events = conn.execute(
            "SELECT COUNT(*) c FROM retrieval_documents rd"
            " JOIN memories m ON m.memory_id = rd.memory_id"
            " WHERE m.visibility='active'").fetchone()["c"]
        ok_events = conn.execute(
            "SELECT COUNT(*) c FROM retrieval_documents rd"
            " JOIN memories m ON m.memory_id = rd.memory_id"
            " JOIN memory_embeddings e ON e.memory_id = rd.memory_id"
            "   AND e.model=? AND e.projection_hash = rd.search_text_hash"
            " WHERE m.visibility='active'",
            (semantic._active_model_key(),)).fetchone()["c"]
        total_words = conn.execute(
            "SELECT COUNT(*) c FROM memory_our_words w"
            " JOIN memories m ON m.memory_id = w.memory_id"
            " WHERE m.visibility='active'"
            " AND m.compression_state='full'").fetchone()["c"]
        ok_words = conn.execute(
            "SELECT COUNT(*) c FROM memory_our_words w"
            " JOIN memories m ON m.memory_id = w.memory_id"
            " WHERE m.visibility='active' AND m.compression_state='full'"
            " AND EXISTS (SELECT 1 FROM word_embeddings e"
            "   WHERE e.word_id = w.word_id AND e.model=?)",
            (words_semantic._active_model_key(),)).fetchone()["c"]
        bge_events = conn.execute(
            "SELECT COUNT(*) c FROM memory_embeddings"
            " WHERE model LIKE 'BAAI/%'").fetchone()["c"]
        bge_words = conn.execute(
            "SELECT COUNT(*) c FROM word_embeddings"
            " WHERE model LIKE 'BAAI/%'").fetchone()["c"]
        report["coverage"] = {
            "events": {"eligible": total_events, "qwen_ok": ok_events},
            "words": {"eligible": total_words, "qwen_ok": ok_words},
            "bge_rows_remaining": {"events": bge_events,
                                   "words": bge_words},
        }
        fully_covered = (ok_events >= total_events
                         and ok_words >= total_words)
        if args.purge_bge:
            if not fully_covered:
                report["purge_bge"] = "skipped_not_fully_covered"
            else:
                c1 = conn.execute(
                    "DELETE FROM memory_embeddings"
                    " WHERE model LIKE 'BAAI/%'").rowcount
                c2 = conn.execute(
                    "DELETE FROM word_embeddings"
                    " WHERE model LIKE 'BAAI/%'").rowcount
                report["purge_bge"] = {"events": c1, "words": c2}
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
