"""Relation/Deletion 收尾两件（她的复审要求）：

① our_words→Source 纠错的正式公开 Registry 入口断言（R07 补全）；
② Relation×删除跨域并发：新建关系 vs 删桶、纠错解绑 vs 删桶——
   不能出现孤儿关系或错误删除。
"""
from __future__ import annotations

import threading

import pytest

from mariposa import db
from mariposa.capabilities import registry
from mariposa.errors import DeleteBlocked, Forbidden, NotFound
from mariposa.identity import service as identity
from mariposa.memory import service as memory
from mariposa.source import importer
from tests.conftest import reset_all


@pytest.fixture()
def actors():
    reset_all()
    return {
        "jiaming": identity.Principal("jiaming", "char", "agent",
                                      "claude_chat", "bj"),
        "qiaosheng": identity.Principal("qiaosheng", "宿主用户", "human",
                                        "web", "bq"),
    }


def _hold(actors, text, **kw):
    base = dict(text=text, memory_date="2026-09-25",
                date_confidence="exact", original_title="cl",
                categories=["daily"], creation_mode="contemporaneous",
                raw_pending=False)
    base.update(kw)
    return memory.hold(actors["jiaming"], **base)


def _seed_source_msg() -> str:
    import json as _json
    import tempfile, pathlib
    tmp = pathlib.Path(tempfile.mkdtemp())
    convs = [{"uuid": "c-cl", "chat_messages": [{
        "uuid": "m-cl", "sender": "human",
        "created_at": "2026-09-28T10:00:00Z",
        "content": [{"type": "text", "text": "来源冒烟原文"}]}]}]
    f = tmp / "cl.json"
    f.write_text(_json.dumps(convs, ensure_ascii=False), encoding="utf-8")
    importer.import_file("jiaming", str(f))
    with db.formal() as conn:
        return conn.execute(
            "SELECT id FROM source_messages WHERE provider_message_id="
            "'m-cl'").fetchone()["id"]


# ================================================== R07 公开路径

class TestWordSourceCorrectViaRegistry:
    def _word_with_ref(self, actors, source_ref):
        return memory.hold(
            actors["jiaming"], text="话语正文", memory_date="2026-09-25",
            date_confidence="exact", original_title="w",
            categories=["daily"], creation_mode="contemporaneous",
            raw_pending=False,
            our_words=[{"speaker": "qiaosheng", "text": "我们说过的话",
                        "expression_kind": "verbatim",
                        "source_ref": source_ref}])

    def test_public_path_remove_and_replace(self, actors):
        """Registry → schema → atomic_write → service 全链路。"""
        msg_id = _seed_source_msg()
        out = self._word_with_ref(actors, f"source_msg:{msg_id}")
        with db.formal() as conn:
            word_id = conn.execute(
                "SELECT word_id FROM memory_our_words WHERE memory_id=?",
                (out["memory_id"],)).fetchone()["word_id"]
        # 公开纠错：remove
        cor = registry.invoke(
            actors["jiaming"], "memory.our_words.source.correct",
            {"word_id": word_id,
             "expected_source_ref": f"source_msg:{msg_id}",
             "expected_source_version": 0,
             "correction_action": "remove_wrong_binding",
             "operation_id": "ws-rm"}, None)["data"]
        assert cor["new_source_ref"] is None
        assert cor["source_binding_version"] == 1
        # 纠错历史
        hist = registry.invoke(
            actors["jiaming"], "relations.corrections.list",
            {"instance_id": f"word:{word_id}"}, None)["data"]
        assert hist["total"] >= 1
        assert hist["corrections"][0]["domain"] == "word_source"
        # 公开纠错：replace（来源必须经 Source 身份校验；版本随换代递增）
        msg2 = _seed_source_msg()
        cor2 = registry.invoke(
            actors["jiaming"], "memory.our_words.source.correct",
            {"word_id": word_id, "expected_source_ref": None,
             "expected_source_version": 1,
             "correction_action": "replace_wrong_binding",
             "replacement": {"source_ref": f"source_msg:{msg2}"},
             "operation_id": "ws-rp"}, None)["data"]
        assert cor2["new_source_ref"] == f"source_msg:{msg2}"
        assert cor2["source_binding_version"] == 2

    def test_public_path_rejects_legacy_prefix(self, actors):
        out = self._word_with_ref(actors, None)  # 建一条无来源 word
        with db.formal() as conn:
            word_id = conn.execute(
                "SELECT word_id FROM memory_our_words WHERE memory_id=?",
                (out["memory_id"],)).fetchone()["word_id"]
        # 审计 2026-10-03：此前缺 expected_source_version，请求先被
        # SCHEMA_VIOLATION 拦截、根本没走到 prefix guard——补全有效
        # 前置并断言专门错误信息（去掉 guard 时本用例必须真红）
        with pytest.raises(Forbidden) as ei:
            registry.invoke(
                actors["jiaming"], "memory.our_words.source.correct",
                {"word_id": word_id, "expected_source_ref": None,
                 "expected_source_version": 0,
                 "correction_action": "replace_wrong_binding",
                 "replacement": {"source_ref": "raw_msg:legacy"},
                 "operation_id": "ws-legacy"}, None)
        assert "raw" in str(ei.value) or "现行" in str(ei.value), \
            f"必须是退役前缀守卫拒绝，而非其他前置错误：{ei.value}"

    def test_public_path_cas_guard(self, actors):
        msg_id = _seed_source_msg()
        out = self._word_with_ref(actors, f"source_msg:{msg_id}")
        with db.formal() as conn:
            word_id = conn.execute(
                "SELECT word_id FROM memory_our_words WHERE memory_id=?",
                (out["memory_id"],)).fetchone()["word_id"]
        with pytest.raises(Forbidden) as ei:  # 预期来源传错 → 拒
            registry.invoke(
                actors["jiaming"], "memory.our_words.source.correct",
                {"word_id": word_id, "expected_source_ref": None,
                 "expected_source_version": 0,
                 "correction_action": "remove_wrong_binding",
                 "operation_id": "ws-cas"}, None)
        assert ei.value.code == "CONFLICT"


# ================================================== 跨域并发

class TestCrossDomainConcurrency:
    def _barrier_pair(self, fn_a, fn_b):
        """两个线程在 barrier 对齐后同时执行；返回 (结果/异常) 对。"""
        barrier = threading.Barrier(2)
        out = {}

        def run(tag, fn):
            barrier.wait()
            try:
                out[tag] = ("ok", fn())
            except Exception as e:  # noqa: BLE001
                out[tag] = ("err", e)
        t1 = threading.Thread(target=run, args=("a", fn_a))
        t2 = threading.Thread(target=run, args=("b", fn_b))
        t1.start(); t2.start(); t1.join(30); t2.join(30)
        return out

class TestLinkVsDeleteNoOrphanCurrent:
    def _barrier_pair(self, fn_a, fn_b):
        import threading
        results = {}
        barrier = threading.Barrier(2)
        def run(key, fn):
            barrier.wait()
            try:
                r = fn()
                results[key] = ("ok", r)
            except Exception as e:  # noqa: BLE001
                results[key] = ("err", e)
        ts = [threading.Thread(target=run, args=(k, f)) for k, f in (("a", fn_a), ("b", fn_b))]
        for t in ts: t.start()
        for t in ts: t.join()
        return results

    def test_link_vs_delete_no_orphan(self, actors):
        """Codex 审计待补组④-c：新建关系 vs 删桶并发——不留下指向已删桶的
        有效关系，恰一方成功。载具按现行 memory.deletion.direct。"""
        a = _hold(actors, "并发A")
        b = _hold(actors, "并发B")
        def do_link():
            return registry.invoke(
                actors["jiaming"], "memory.relations.link",
                {"from_memory": a["memory_id"], "to_memory": b["memory_id"],
                 "relation_type": "related_to"}, None)
        def do_delete():
            return registry.invoke(
                actors["jiaming"], "memory.deletion.direct",
                {"memory_id": b["memory_id"], "operation_id": "cc-del"},
                None)
        out = self._barrier_pair(do_link, do_delete)
        statuses = {k: v[0] for k, v in out.items()}
        with db.formal() as conn:
            b_alive = bool(conn.execute(
                "SELECT 1 FROM memories WHERE memory_id=?",
                (b["memory_id"],)).fetchone())
            orphans = conn.execute(
                "SELECT COUNT(*) c FROM memory_relations WHERE"
                " from_memory=? OR to_memory=?",
                (a["memory_id"], b["memory_id"])).fetchone()["c"]
        assert list(statuses.values()).count("ok") == 1, out
        if not b_alive:
            assert orphans == 0, f"删除留下孤儿关系：{orphans}"
        else:
            assert orphans == 1
