"""Pinned diaries share Mari's bounded bootstrap snapshot and continuations."""
from __future__ import annotations

import json

import pytest

from mariposa import config, db
from mariposa.bootstrap import service as bootstrap
from mariposa.errors import Forbidden, SnapshotStale
from mariposa.identity import Principal
from mariposa.memory import diary, our_words, service as memory
from tests.conftest import reset_all


@pytest.fixture()
def people(monkeypatch):
    monkeypatch.setattr(config, "SEMANTIC_PROVIDER", "disabled")
    reset_all()
    return {name: Principal(name, name, "human" if name == "qiaosheng" else "agent",
                            "web" if name == "qiaosheng" else "estomago", f"b-{name}")
            for name in ("qiaosheng", "jiaming")}


def create(people, author="jiaming", text="今天写的日记", words=None, pinned=True):
    item = diary.create(people[author], "今日回忆", text, words)
    if pinned:
        diary.pin(people["qiaosheng" if author == "jiaming" else "jiaming"], item["memory_id"], True)
    return item


def bounded(packet):
    assert len(json.dumps({"ok": True, "data": packet}, ensure_ascii=False).encode()) <= 24576
    return packet


@pytest.mark.parametrize("profile", ["estomago", "cc", "claude_chat"])
def test_only_selected_diaries_enter_est_and_never_recent_memories(people, profile):
    owner = create(people, "qiaosheng")
    char = create(people)
    unselected = create(people, pinned=False)
    regular = memory.hold(people["jiaming"], "普通事件", original_title="普通",
                          categories=["daily"], creation_mode="contemporaneous")
    first = bounded(bootstrap.get("jiaming", profile, profile))
    assert first["memory_days"]["total_in_window"] == 1
    assert [item["memory_id"] for item in first["memory_days"]["items"]] == [regular["memory_id"]]
    if profile == "estomago":
        section = first["diaries"]
        assert section["total"] == section["count"] == 2
        assert section["limit"] == 10 and section["qiaosheng_limit"] == 5
        selected = {item["memory_id"]: item for item in section["items"]}
        assert set(selected) == {owner["memory_id"], char["memory_id"]}
        assert unselected["memory_id"] not in selected
        assert selected[owner["memory_id"]]["author"] == "qiaosheng"
        assert selected[char["memory_id"]]["authored_by"] == "jiaming"
        assert all(item["pinned"] and item["written_date"] == first["time"]["local_date"] for item in selected.values())
    else:
        assert "diaries" not in first
        with pytest.raises(Forbidden):
            bootstrap.next_page("jiaming", profile, first["snapshot_id"], {"diaries_offset": 0}, "diaries")
        with pytest.raises(Forbidden):
            bootstrap.next_page("jiaming", profile, first["snapshot_id"],
                                {"memory_id": char["memory_id"], "field": "event_text", "offset": 0}, "memory_item")
    page = bootstrap.next_page("jiaming", profile, first["snapshot_id"],
                              {"memory_before_date": first["time"]["local_date"], "memory_last_id": ""}, "memory_days")
    assert page["total_in_window"] == 1
    assert [item["memory_id"] for item in page["items"]] == [regular["memory_id"]]


def test_pin_and_unpin_invalidate_snapshots_without_editing_diary(people):
    item = create(people, pinned=False)
    before = bootstrap.get("jiaming", "estomago", "estomago")
    diary.pin(people["qiaosheng"], item["memory_id"], True)
    assert diary.get(item["memory_id"])["updated_at"] == item["updated_at"]
    with pytest.raises(SnapshotStale):
        bootstrap.get("jiaming", "estomago", "estomago", loaded_snapshot_id=before["snapshot_id"])
    selected = bootstrap.get("jiaming", "estomago", "estomago")
    diary.pin(people["jiaming"], item["memory_id"], False)
    with pytest.raises(SnapshotStale):
        bootstrap.next_page("jiaming", "estomago", selected["snapshot_id"], {"diaries_offset": 0}, "diaries")
    current = bootstrap.get("jiaming", "estomago", "estomago")
    with pytest.raises(Forbidden):
        bootstrap.next_page("jiaming", "estomago", current["snapshot_id"],
                            {"memory_id": item["memory_id"], "field": "event_text", "offset": 0}, "memory_item")


def test_diary_edit_and_quote_change_invalidate_snapshot(people):
    item = create(people, words=[{"speaker": "qiaosheng", "text": "原来的话"}])
    first = bootstrap.get("jiaming", "estomago", "estomago")
    updated = diary.update(people["jiaming"], {"memory_id": item["memory_id"],
                           "expected_version": item["version"], "text": "编辑后的日记"})
    with pytest.raises(SnapshotStale):
        bootstrap.get("jiaming", "estomago", "estomago", loaded_snapshot_id=first["snapshot_id"])
    second = bootstrap.get("jiaming", "estomago", "estomago")
    assert second["diaries"]["items"][0]["event_text"] == "编辑后的日记"
    our_words.append("jiaming", item["memory_id"], [{"speaker": "jiaming", "text": "后来加的话"}])
    with pytest.raises(SnapshotStale):
        bootstrap.next_page("jiaming", "estomago", second["snapshot_id"], {"diaries_offset": 0}, "diaries")


def test_long_selected_diaries_are_lossless_and_all_wire_pages_are_bounded(people):
    from mariposa.identity_i import service as i_service

    i_service.write("jiaming", "\x01" * 2000)
    text = "昨夜回忆\x00\n" * 1600 + "日记尾"
    quote_rows = [{"speaker": "qiaosheng" if i % 2 else "jiaming", "text": f"第{i}句慢慢地一起走过海边的小路"}
                  for i in range(90)]
    expected = set()
    for index in range(10):
        item = create(people, "qiaosheng" if index < 5 else "jiaming", text, quote_rows)
        expected.add(item["memory_id"])
    first = bounded(bootstrap.get("jiaming", "estomago", "estomago"))
    items = list(first["diaries"]["items"])
    cursor = first["diaries"]["next_cursor"]
    seen_cursors = set()
    while cursor:
        offset = cursor["diaries_offset"]
        assert offset not in seen_cursors
        seen_cursors.add(offset)
        page = bounded(bootstrap.next_page("jiaming", "estomago", first["snapshot_id"], cursor, "diaries"))
        assert page["items"]
        items.extend(page["items"])
        cursor = page["next_cursor"]
    assert len(items) == len({item["memory_id"] for item in items}) == 10
    assert {item["memory_id"] for item in items} == expected
    for item in items:
        body = item["event_text"]
        cursor = item.get("event_text_next")
        while cursor:
            assert cursor["offset"] == len(body)
            page = bounded(bootstrap.next_page("jiaming", "estomago", first["snapshot_id"], cursor, "memory_item"))
            body += page["content"]
            cursor = page["next_cursor"]
        assert body == text
        quotes = list(item["our_words"])
        cursor = item.get("our_words_next")
        while cursor:
            page = bounded(bootstrap.next_page("jiaming", "estomago", first["snapshot_id"], cursor, "memory_item"))
            quotes.extend(page["items"])
            cursor = page["next_cursor"]
        assert [text for group in quotes for text in group["texts"]] == [row["text"] for row in quote_rows]


def test_reordered_quotes_keep_canonical_order_across_bootstrap_pages(people):
    item = create(people, words=[{"speaker": "jiaming", "text": "甲" * 3000},
                                {"speaker": "qiaosheng", "text": "乙" * 3000}])
    reordered = list(reversed(item["our_words"]))
    diary.update(people["jiaming"], {"memory_id": item["memory_id"],
                 "expected_version": item["version"], "our_words": reordered})
    first = bounded(bootstrap.get("jiaming", "estomago", "estomago"))
    selected = first["diaries"]["items"][0]
    assert selected["our_words"][0]["speaker"] == "qiaosheng"
    groups = list(selected["our_words"])
    cursor = selected.get("our_words_next")
    while cursor:
        page = bounded(bootstrap.next_page("jiaming", "estomago", first["snapshot_id"], cursor, "memory_item"))
        groups.extend(page["items"])
        cursor = page["next_cursor"]
    assert "".join(text for group in groups for text in group["texts"]) == "乙" * 3000 + "甲" * 3000


def test_legacy_event_date_is_not_presented_as_diary_writing_date(people):
    item = create(people)
    with db.formal() as conn:
        # Pre-upgrade diaries could carry an event/backfill date; migration
        # preserves that historical row instead of pretending it was written then.
        conn.execute("UPDATE memories SET memory_date='2020-01-01' WHERE memory_id=?", (item["memory_id"],))
    first = bootstrap.get("jiaming", "estomago", "estomago")
    delivered = first["diaries"]["items"][0]
    assert delivered["written_date"] == item["written_date"]
    assert delivered["memory_date"] == item["written_date"]
    assert "late_entry" not in delivered
    from mariposa.memory import listing
    card = next(row for row in listing.list_memories()["items"] if row["memory_id"] == item["memory_id"])
    assert card["memory_date"] == "2020-01-01"
    assert card["written_date"] == listing.diary_get(item["memory_id"])["written_date"] == delivered["written_date"]
    with db.formal() as conn:
        assert conn.execute("SELECT memory_date FROM memories WHERE memory_id=?", (item["memory_id"],)).fetchone()[0] == "2020-01-01"
