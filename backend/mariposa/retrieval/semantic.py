"""语义检索：本地真实 provider（Qwen3-Embedding-4B，MLX 4bit，2560 维）。

SOL_R31（2026-11-16 包3）：Qwen3-Embedding-4B 是唯一文字语义模型——
BGE 执行分支已完整退役（无静默回退、无双栈）；provider 未配置时 dense
整体显式 degraded，不伪造相似度。

规则（§8.3，沿用）：
- 仅对**当前有效投影**建立/使用向量；projection_hash 与投影不一致即失效，
  不存在"旧正文向量残留命中"的通道；
- 遗忘桶的向量由批准摘要生成（旧正文向量在投影替换时失效）。
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from .. import config
from . import projection

#: 唯一文字语义模型（2026-09-30 授权部署；2026-11-16 定为终态唯一）
QWEN_MODEL_NAME = "Qwen/Qwen3-Embedding-4B-4bit-DWQ"
QWEN_MODEL_DIM = 2560
# S07/WP03：向量身份绑定语料 generation——corpus 规则升级时旧向量
# 整体失效重嵌（本值进入 memory_embeddings.model 身份与校验）
CORPUS_GENERATION = "eventbody-v1"
#: 本地语义 provider 集合（S07：provider 白名单集中定义；终态仅 Qwen）
LOCAL_PROVIDERS = frozenset({"qwen3e4b"})

#: Qwen3-Embedding-4B 相似度阈值（2026-09-30 合成对校准：同义改写
#: 0.42-0.65、无关 0.17-0.29、间隔 +0.13 → 中点 0.35；后续用真实
#: 语料评测复核，不盲搬 bge 的 0.51）
QWEN_COSINE_THRESHOLD = float(os.environ.get(
    "MARIPOSA_QWEN_SEMANTIC_THRESHOLD", "0.35"))


def _active_threshold() -> float:
    return QWEN_COSINE_THRESHOLD
# 阈值版本化可配（policy 变更入审计）；返回始终带 score 供调用方再筛。
def _active_model_name() -> str:
    return QWEN_MODEL_NAME


def _active_model_dim() -> int:
    return QWEN_MODEL_DIM


def _active_model_key() -> str:
    return f"{_active_model_name()}|{CORPUS_GENERATION}"
# SOL_R31/D3：查询路径零隐式补嵌——向量写入只归显式索引维护
# （启动预热回填、写入提交后的 after_write、maintenance.semantic.warmup、
# 迁移脚本）。查询遇到的缺失/失效向量以 __pending_vectors__ 哨兵如实
# 报告（调用方标 coverage 不完整），不在请求中做重型嵌入。
REINDEX_BUDGET = int(os.environ.get("MARIPOSA_SEMANTIC_REINDEX_BUDGET", "0"))
RELATIVE_WINDOW = 0.06
_provider = None


class _QwenEmbeddingAdapter:
    """mlx-lm 主干作为 embed 接口同形的 provider（唯一实现）。"""

    def embed(self, texts: list[str]):
        from . import qwen_embed
        return qwen_embed.embed(list(texts))


def get_provider():
    """返回本地 provider；SEMANTIC_PROVIDER 未配置时 None。

    - qwen3e4b（唯一）：MLX Qwen3-Embedding-4B 4bit（2560 维，查询侧
      embed_query 带官方 instruct；2026-09-30 授权、R3.1 终态唯一）。
      BGE 执行分支已退役——不回退、无双栈。
    """
    global _provider
    if config.SEMANTIC_PROVIDER in LOCAL_PROVIDERS:
        if not isinstance(_provider, _QwenEmbeddingAdapter):
            _provider = _QwenEmbeddingAdapter()
        return _provider
    return None


def _np():
    import numpy  # 懒加载：核心包不强依赖（provider 未配置时无需 numpy）
    return numpy


def embed(texts: list[str]):
    np = _np()
    p = get_provider()
    if p is None:
        raise RuntimeError("semantic provider not configured")
    return [np.asarray(v, dtype=np.float32) for v in p.embed(texts)]


def ensure_schema(conn: sqlite3.Connection) -> None:
    """幂等建表（与 schema.py v10 等效；供旧库在线升级）。"""
    conn.execute("""
CREATE TABLE IF NOT EXISTS memory_embeddings(
  memory_id TEXT NOT NULL,
  model TEXT NOT NULL,
  dim INTEGER NOT NULL,
  projection_hash TEXT NOT NULL,
  vector BLOB NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY(memory_id, model)
)""")


def reindex(conn: sqlite3.Connection, memory_id: str) -> bool:
    """按当前有效投影重建该桶向量；无投影/无 provider 时清理其向量。"""
    ensure_schema(conn)
    row = conn.execute(
        "SELECT search_text_hash FROM retrieval_documents WHERE memory_id=?",
        (memory_id,)).fetchone()
    if config.SEMANTIC_PROVIDER not in LOCAL_PROVIDERS:
        conn.execute("DELETE FROM memory_embeddings WHERE memory_id=?", (memory_id,))
        return False
    if row is None:
        conn.execute("DELETE FROM memory_embeddings WHERE memory_id=?", (memory_id,))
        return False
    # 命中缓存（同投影 hash 已有向量）则不重算
    cached = conn.execute(
        "SELECT 1 FROM memory_embeddings WHERE memory_id=? AND model=?"
        " AND projection_hash=?", (memory_id, _active_model_key(), row["search_text_hash"])
    ).fetchone()
    if cached:
        return True
    text_row = conn.execute(
        "SELECT whitelist_body FROM retrieval_documents"
        " WHERE memory_id=?", (memory_id,)).fetchone()
    # 2026-09-30 裁定（S07）：语料=事件正文；无正文即标 gap——删除旧
    # 向量、不建新向量，禁止回退到混有禁检字段的旧整桶投影
    if text_row is None or not text_row["whitelist_body"]:
        conn.execute("DELETE FROM memory_embeddings WHERE memory_id=?",
                     (memory_id,))
        return False
    vec = embed([text_row["whitelist_body"]])[0]
    from datetime import datetime, timezone
    conn.execute(
        "INSERT OR REPLACE INTO memory_embeddings(memory_id, model, dim,"
        " projection_hash, vector, created_at) VALUES(?,?,?,?,?,?)",
        (memory_id, _active_model_key(), _active_model_dim(),
         row["search_text_hash"],
         vec.tobytes(), datetime.now(timezone.utc).isoformat()))
    return True


def dense_ready() -> bool:
    """**只读**就绪判定（P2，她 1020：不能制造假就绪、不触发加载）。

    - qwen3e4b（唯一）：本进程已加载且加载目录与当前配置一致
      （qwen_embed.status()=='ready'；不触发加载）
    - 未配置/未知 provider：False
    推理可用性无法不付代价地预检：查询时 embed 失败由调用方记降级，
    不在请求路径重试加载。
    """
    if config.SEMANTIC_PROVIDER in LOCAL_PROVIDERS:
        from . import qwen_embed
        return qwen_embed.is_resident()
    return False


def semantic_search(conn: sqlite3.Connection, query: str, limit: int = 20,
                    extra_where: list[str] | None = None,
                    extra_params: list | None = None,
                    reindex_budget: int | None = None) -> list[dict]:
    """在有效投影集合上做精确余弦 top-k；返回带 matched_by 的命中。

    v1.4 §5.2：extra_where/extra_params 让调用方把权限、日期、分类与
    session 排除等过滤**前置**到候选池与评分阶段——不允许先全库 Top-K
    再过滤（范围内正确候选可能已被别的池挤掉）。不传时行为与旧接口
    一致（兼容 memory.search）。

    reindex_budget：本次查询允许就地补嵌入的失效向量数；None=模块默认
    REINDEX_BUDGET；surfacing 请求路径传 0（不在请求中做重型补嵌入，待补
    数量以 __pending_vectors__ 哨兵回报，调用方必须标 coverage 不完整）。
    """
    if config.SEMANTIC_PROVIDER not in LOCAL_PROVIDERS:
        return []
    ensure_schema(conn)
    scope = list(extra_where or [])
    sp = list(extra_params or [])
    pool_sql = ("SELECT rd.memory_id, rd.search_text, rd.search_text_hash,"
                " rd.projection_kind, m.compression_state FROM retrieval_documents rd"
                " JOIN memories m ON m.memory_id = rd.memory_id"
                " WHERE m.visibility='active'")
    if scope:
        pool_sql += " AND " + " AND ".join(scope)
    rows = conn.execute(pool_sql, sp).fetchall()
    if not rows:
        return []
    # 补齐缺失/失效向量（迟到向量原则：hash 校验后才可安装）。
    # 查询路径限流：每次最多补 REINDEX_BUDGET 个，其余下次查询继续
    # （首次冷启动全量预热走 maintenance.semantic.warmup）。
    budget = REINDEX_BUDGET if reindex_budget is None else int(reindex_budget)
    pending = 0
    for r in rows:
        valid = conn.execute(
            "SELECT 1 FROM memory_embeddings WHERE memory_id=? AND model=?"
            " AND projection_hash=?",
            (r["memory_id"], _active_model_key(), r["search_text_hash"])).fetchone()
        if not valid:
            if budget > 0:
                reindex(conn, r["memory_id"])
                budget -= 1
            else:
                pending += 1
    np = _np()
    from . import qwen_embed
    qvec = qwen_embed.embed_query(query)
    scored = []
    score_sql = ("SELECT e.memory_id, e.vector, e.projection_hash,"
                 " rd.search_text_hash, rd.projection_kind,"
                 " m.compression_state, rd.whitelist_body,"
                 " m.current_version_no FROM memory_embeddings e"
                 " JOIN retrieval_documents rd ON rd.memory_id = e.memory_id"
                 " JOIN memories m ON m.memory_id = e.memory_id"
                 " WHERE e.model=? AND m.visibility='active'"
                 " AND e.projection_hash = rd.search_text_hash")  # 仅有效投影向量
    if scope:
        score_sql += " AND " + " AND ".join(scope)
    for r in conn.execute(score_sql, [_active_model_key()] + sp):
        v = np.frombuffer(r["vector"], dtype=np.float32)
        score = float(qvec @ v / (np.linalg.norm(qvec) * np.linalg.norm(v)))
        if score >= _active_threshold():
            scored.append({
                "memory_id": r["memory_id"],
                "matched_by": ("summary_semantic"
                               if r["compression_state"] == "forgotten_summary"
                               else "semantic"),
                "projection_kind": r["projection_kind"],
                "score": round(score, 4),
                "whitelist_body": r["whitelist_body"],
                "content_version": str(r["current_version_no"]),
            })
    scored.sort(key=lambda x: -x["score"])
    # 相对间距窗：只保留与最优结果显著同层（>= best - RELATIVE_WINDOW）的命中，
    # 防同质语料下泛化误召回挤满候选（与绝对阈值双重过滤）。
    if scored:
        best = scored[0]["score"]
        scored = [x for x in scored if x["score"] >= best - RELATIVE_WINDOW]
    out = scored[:limit]
    if pending:
        # S07/WP03：未就绪向量计入 pending 并显式外露——不得同时
        # 报告 dense 全覆盖（调用方写入 coverage）
        return out + [{"__pending_vectors__": pending}]
    return out


def warmup(conn: sqlite3.Connection) -> dict:
    """全量预热有效投影向量（冷启动/重建后调用一次）。"""
    ensure_schema(conn)
    rows = conn.execute(
        "SELECT rd.memory_id, rd.search_text_hash FROM retrieval_documents rd"
        " JOIN memories m ON m.memory_id = rd.memory_id"
        " WHERE m.visibility='active'").fetchall()
    done, skipped = 0, 0
    for r in rows:
        valid = conn.execute(
            "SELECT 1 FROM memory_embeddings WHERE memory_id=? AND model=?"
            " AND projection_hash=?",
            (r["memory_id"], _active_model_key(), r["search_text_hash"])).fetchone()
        if valid:
            skipped += 1
        else:
            reindex(conn, r["memory_id"])
            done += 1
    return {"warmed": done, "already_ok": skipped, "total": len(rows)}


def backfill_missing(conn: sqlite3.Connection, limit: int = 64) -> dict:
    """SOL_R31/D3 显式索引维护：补齐缺失/失效向量（事件 + words 两空间）。

    幂等、有界（limit）；provider 未配置/未就绪时如实返回 skipped，
    不静默伪造覆盖。调用方：启动预热线程（模型 ready 后循环到补完）、
    记忆写入提交后的 after_write、maintenance.semantic.warmup。查询路径
    不再隐式补嵌（REINDEX_BUDGET=0）。
    """
    out = {"events_done": 0, "words_done": 0, "provider": config.SEMANTIC_PROVIDER}
    if config.SEMANTIC_PROVIDER not in LOCAL_PROVIDERS:
        out["skipped"] = "provider_not_configured"
        return out
    if not dense_ready():
        out["skipped"] = "provider_not_ready"
        return out
    ensure_schema(conn)
    rows = conn.execute(
        "SELECT rd.memory_id, rd.search_text_hash FROM retrieval_documents rd"
        " JOIN memories m ON m.memory_id = rd.memory_id"
        " WHERE m.visibility='active'").fetchall()
    for r in rows[:int(limit)]:
        valid = conn.execute(
            "SELECT 1 FROM memory_embeddings WHERE memory_id=? AND model=?"
            " AND projection_hash=?",
            (r["memory_id"], _active_model_key(), r["search_text_hash"])
        ).fetchone()
        if not valid:
            reindex(conn, r["memory_id"])
            out["events_done"] += 1
    # words 空间同源补齐（懒导入避免环）
    from . import words_semantic as _ws
    _ws.ensure_schema(conn)
    wrows = conn.execute(
        "SELECT w.word_id, w.text, w.speaker, w.source_ref,"
        " m.current_version_no FROM memory_our_words w"
        " JOIN memories m ON m.memory_id = w.memory_id"
        " WHERE m.visibility='active' AND m.compression_state='full'"
    ).fetchall()
    for r in wrows[:int(limit)]:
        fp = _ws._word_fingerprint(r["text"], r["speaker"], r["source_ref"],
                                   r["current_version_no"])
        valid = conn.execute(
            "SELECT 1 FROM word_embeddings WHERE word_id=? AND model=?"
            " AND word_fingerprint=?",
            (r["word_id"], _ws._active_model_key(), fp)).fetchone()
        if not valid:
            _ws.reindex_word(conn, r["word_id"], r["text"], r["speaker"],
                             r["source_ref"], r["current_version_no"])
            out["words_done"] += 1
    return out


def after_write() -> dict:
    """写入提交后的增量接线（M06）：对缺失/失效向量尽力补嵌（幂等，
    有界；只处理前 64 个缺项，其余由启动回填/手动 warmup 收尾）。

    在**事务外**调用（正式库独立连接）；模型未就绪/失败不回滚写入、
    不抛错——缺失向量由 __pending_vectors__ 如实暴露，待启动回填或
    手动 warmup 恢复（失败可见可恢复）。
    """
    try:
        with db_formal() as conn:
            return backfill_missing(conn)
    except Exception as exc:  # 索引失败不影响已提交写入
        import logging
        logging.getLogger(__name__).warning(
            "semantic after_write backfill failed: %s", exc)
        return {"skipped": "error", "error": f"{type(exc).__name__}: {exc}"[:200]}


def db_formal():
    from .. import db as _db
    return _db.formal()
