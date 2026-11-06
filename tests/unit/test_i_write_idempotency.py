"""P4（四仓合并审计 20261106，T01/T03）：I 写链稳定操作身份——领域事务同提交回执。

带 operation_id 的 create/revise/restore：同 key 同参=重放原结果（提交丢响应重试
不重复副作用）；同 key 异参=结构化冲突；不同 key 同正文=两次合法写入（不按正文去重）；
无 operation_id=旧行为。CAS 语义保持：新操作带旧 expected_revision 仍被拒。
"""
import pytest

from mariposa.errors import IdempotencyConflict, VersionConflict
from mariposa.identity_i import service as i_svc


def test_create_same_key_same_args_replays_single_item(actors):
    first = i_svc.item_create("jiaming", "我会先把事实弄清楚。", operation_id="op-a")
    assert first["revision"] == 1
    replay = i_svc.item_create("jiaming", "我会先把事实弄清楚。", operation_id="op-a")
    assert replay["idempotent_replay"] is True
    assert replay["item_id"] == first["item_id"]
    items = i_svc.item_list() if hasattr(i_svc, "item_list") else None
    if items is None:
        # 无列表 API 时按行为核：再取当前 I 仍是同一条
        cur = i_svc.item_get(first["item_id"])
        assert cur["revision"] == 1


def test_create_same_key_different_args_conflicts(actors):
    i_svc.item_create("jiaming", "第一条。", operation_id="op-b")
    with pytest.raises(IdempotencyConflict):
        i_svc.item_create("jiaming", "另一条。", operation_id="op-b")


def test_create_different_keys_same_content_are_separate_writes(actors):
    a = i_svc.item_create("jiaming", "同一句话。", operation_id="op-c1")
    b = i_svc.item_create("jiaming", "同一句话。", operation_id="op-c2")
    assert a["item_id"] != b["item_id"], "不按正文去重合法的两次写入"


def test_revise_replay_after_lost_response_keeps_single_revision(actors):
    created = i_svc.item_create("jiaming", "A", operation_id="op-d0")
    item_id = created["item_id"]
    revised = i_svc.item_revise(
        "jiaming", item_id, "B", expected_revision=1, operation_id="op-d1")
    assert revised["revision"] == 2
    # 提交丢响应后同 key 重试（同参数，含原 expected_revision）→ 重放原结果
    replay = i_svc.item_revise(
        "jiaming", item_id, "B", expected_revision=1, operation_id="op-d1")
    assert replay["idempotent_replay"] is True
    assert replay["revision"] == 2
    assert i_svc.item_get(item_id)["revision"] == 2, "重试不新增修订"
    # 新操作（无 key）带旧 expected_revision 仍被 CAS 拒绝
    with pytest.raises(VersionConflict):
        i_svc.item_revise("jiaming", item_id, "C", expected_revision=1)


def test_restore_idempotent_replay(actors):
    created = i_svc.item_create("jiaming", "A", operation_id="op-e0")
    item_id = created["item_id"]
    i_svc.item_revise("jiaming", item_id, "B", expected_revision=1,
                      operation_id="op-e1")
    restored = i_svc.item_restore(
        "jiaming", item_id, restore_revision=1, expected_revision=2,
        operation_id="op-e2")
    assert restored["revision"] == 3
    replay = i_svc.item_restore(
        "jiaming", item_id, restore_revision=1, expected_revision=2,
        operation_id="op-e2")
    assert replay["idempotent_replay"] is True
    assert replay["revision"] == 3
    assert i_svc.item_get(item_id)["revision"] == 3


def test_without_operation_id_legacy_behavior(actors):
    created = i_svc.item_create("jiaming", "旧路径。")
    assert "idempotent_replay" not in created
    again = i_svc.item_create("jiaming", "旧路径。")
    assert again["item_id"] != created["item_id"], "无 key=两次独立写入（旧行为）"
