"""包 2 返修（2026-11-17，Codex 复审指令）M 侧两项定向：

1. P2-5：bootstrap 近三日条目携带**正文当前版本号** version（与 representation_version
   语义分开）——E 开窗 vN 展示与 memory_update.expected_version 的真实来源；修订后
   version 前进、旧 N 提交得版本冲突（经正式 memory.update 入口）。
2. P1-2：source.bindings.of_memory 按**记忆**列全部有效绑定（只读领域入口）——
   跨会话人工绑定防护的核对基础（会话方向查询看不到其他会话的绑定）。
"""
from __future__ import annotations

import pytest

from mariposa import db
from mariposa.bootstrap import service as bootstrap
from mariposa.capabilities import registry
from mariposa.identity import service as identity
from mariposa.memory import service as memory
from mariposa.memory.extras import update_text
from mariposa.errors import VersionConflict
from tests.conftest import reset_all


@pytest.fixture()
def jiaming():
    reset_all()
    return identity.Principal("jiaming", "char", "agent", "estomago", "bj")


def _hold(p, text="返修正文", title="返修标题"):
    return memory.hold(p, text=text, original_title=title,
                       categories=["daily"], creation_mode="contemporaneous",
                       raw_pending=False)


class TestBootstrapBodyVersion:
    def test_item_carries_body_version_and_advances_on_revision(self, jiaming):
        r = _hold(jiaming)
        mid = r["memory_id"]
        pack = bootstrap.get("jiaming", "estomago", "estomago")
        item = next(it for it in pack["memory_days"]["items"]
                    if it["memory_id"] == mid)
        v1 = item["version"]
        assert isinstance(v1, int) and v1 >= 1, "正文当前版本号进开窗条目"
        assert "representation_version" in item, "representation 语义保留"

        # 修订一次：正式 memory.update 入口（expected_version=E 的 CAS）
        update_text("jiaming", mid, expected_version=v1,
                    text="返修正文（修订后）")
        pack2 = bootstrap.get("jiaming", "estomago", "estomago")
        item2 = next(it for it in pack2["memory_days"]["items"]
                     if it["memory_id"] == mid)
        assert item2["version"] == v1 + 1, "修订后 version 前进"

        # 旧 N 再提交：版本冲突（同一 ID/旧 N 不可覆盖新正文）
        with pytest.raises(VersionConflict):
            update_text("jiaming", mid, expected_version=v1,
                        text="旧版本提交应被拒")


class TestBindingsOfMemory:
    def test_of_memory_lists_all_bindings_readonly(self, jiaming):
        r = _hold(jiaming, text="按记忆查绑定")
        mid = r["memory_id"]
        out = registry.invoke(jiaming, "source.bindings.of_memory",
                              {"memory_id": mid}, None)
        assert out["data"]["bindings"] == [], "无绑定时为空列表"

        # 领域正本插一行绑定（前置会话/消息行满足外键——本项验证能力入口的读取面）
        with db.formal() as conn:
            conn.execute(
                "INSERT INTO source_conversations(id, provider,"
                " provider_conversation_id, message_count,"
                " first_import_batch_id, last_import_batch_id)"
                " VALUES ('sc_t', 'estomago', 'room-ofm', 2,"
                " 'batch_ofm', 'batch_ofm')")
            for i, smid in enumerate(("sm_a", "sm_b"), start=1):
                conn.execute(
                    "INSERT INTO source_messages(id, conversation_id,"
                    " provider, provider_conversation_id,"
                    " provider_message_id, normalized_sender, sequence,"
                    " published, content_hash, import_batch_id)"
                    " VALUES (?, 'sc_t', 'estomago', 'room-ofm', ?,"
                    " 'human', ?, 1, ?, 'batch_ofm')",
                    (smid, f"pm_{smid}", i, "h" * 64))
            conn.execute(
                "INSERT INTO memory_source_bindings(binding_id, memory_id,"
                " conversation_id, start_message_id, end_message_id,"
                " bind_confidence, created_by, created_at)"
                " VALUES ('bnd_test_ofm', ?, 'sc_t', 'sm_a', 'sm_b',"
                " 'exact', 'jiaming', '2026-11-17T00:00:00Z')", (mid,))
        out2 = registry.invoke(jiaming, "source.bindings.of_memory",
                               {"memory_id": mid}, None)
        rows = out2["data"]["bindings"]
        assert len(rows) == 1 and rows[0]["binding_id"] == "bnd_test_ofm"
        assert rows[0]["memory_id"] == mid
