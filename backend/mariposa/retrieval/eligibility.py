"""Recall corpus policy. Diaries are readable/pinnable, never recall material."""
from __future__ import annotations


# All retrieval pools alias their canonical memory row as m. Apply this before
# scoring/limits so a legacy diary index cannot crowd out an eligible memory.
RECALLABLE_SQL = (
    "NOT EXISTS (SELECT 1 FROM memory_categories recall_category"
    " WHERE recall_category.memory_id=m.memory_id"
    " AND recall_category.category='diary')"
)


def is_diary(conn, memory_id: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM memory_categories WHERE memory_id=? AND category='diary'",
        (memory_id,),
    ).fetchone() is not None


def remove_indexes(conn, memory_id: str) -> None:
    """Remove derived recall data only; canonical diary/quotes remain intact.

    The caller owns the formal transaction. Vector tables are lazy, so this
    cleanup does not create them or load an embedding provider.
    """
    word_ids = "SELECT word_id FROM memory_our_words WHERE memory_id=?"
    conn.execute(f"DELETE FROM words_fts WHERE word_id IN ({word_ids})", (memory_id,))
    conn.execute("DELETE FROM words_search_docs WHERE memory_id=?", (memory_id,))
    for table in ("search_fts", "retrieval_documents", "field_fts", "field_search_docs"):
        conn.execute(f"DELETE FROM {table} WHERE memory_id=?", (memory_id,))
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
        " AND name IN ('memory_embeddings','word_embeddings')")}
    if "memory_embeddings" in tables:
        conn.execute("DELETE FROM memory_embeddings WHERE memory_id=?", (memory_id,))
    if "word_embeddings" in tables:
        conn.execute(f"DELETE FROM word_embeddings WHERE word_id IN ({word_ids})", (memory_id,))
