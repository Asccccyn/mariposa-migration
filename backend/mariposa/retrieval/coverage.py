"""Exact ranges on authorised resource versions, in Unicode code points."""
from __future__ import annotations

import hashlib


def text_version(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def text_ranges(resource_ref: str, version: str, full: str, part: str) -> list[dict]:
    """Locate a literal slice after resolving its authorised resource and version."""
    if not resource_ref or not version or not part:
        return []
    start = full.find(part)
    if start < 0 or full.find(part, start + 1) >= 0:
        return []
    return [{"resource_ref": resource_ref, "content_version": str(version),
             "start_char": start, "end_char": start + len(part)}]


def word_ranges(conn, word_ref: str, memory_version: str, binding_version,
                full: str, part: str, source_ref: str | None,
                speaker: str | None) -> list[dict]:
    ranges = text_ranges(word_ref, f"{memory_version}:{binding_version or 0}",
                         full, part) if memory_version else []
    if not memory_version or not source_ref or not source_ref.startswith("source_msg:") or not ranges:
        return ranges
    source_id = source_ref.split(":", 1)[1]
    rows = conn.execute(
        "SELECT id, text, speaker FROM source_messages"
        " WHERE published=1 AND (id=? OR provider_message_id=?)",
        (source_id, source_id)).fetchall()
    if len(rows) == 1 and rows[0]["speaker"] == speaker:
        row = rows[0]
        matched = text_ranges(f"source_msg:{row['id']}", text_version(row["text"]),
                              row["text"], full)
        if matched:
            start = matched[0]["start_char"] + ranges[0]["start_char"]
            ranges.append({**matched[0], "start_char": start,
                           "end_char": start + len(part)})
    return ranges


def source_span(resource_ref: str, full: str, start: int, end: int,
                text_offset: int = 0) -> dict:
    if end <= start:
        return {}
    out = {"coverage_ranges": [{"resource_ref": resource_ref,
           "content_version": text_version(full), "start_char": start, "end_char": end}]}
    if text_offset:
        out["coverage_text_offset"] = text_offset
    return out


def slice_metadata(holder: dict, start: int, end: int) -> dict:
    offset = holder.get("coverage_text_offset", 0)
    ranges = []
    for r in holder.get("coverage_ranges") or []:
        first = max(start, offset)
        last = min(end, offset + r["end_char"] - r["start_char"])
        if last > first:
            ranges.append({**r, "start_char": r["start_char"] + first - offset,
                           "end_char": r["start_char"] + last - offset})
    if not ranges:
        return {}
    out = {"coverage_ranges": ranges}
    if offset > start:
        out["coverage_text_offset"] = offset - start
    return out


def covers(known: list[dict], ranges: list[dict]) -> bool:
    for wanted in ranges:
        start = wanted["start_char"]
        end = wanted["end_char"]
        compatible = sorted(
            (r["start_char"], r["end_char"]) for r in known
            if r["resource_ref"] == wanted["resource_ref"]
            and r["content_version"] == wanted["content_version"])
        for lo, hi in compatible:
            if lo > start:
                break
            start = max(start, hi)
            if start >= end:
                return True
    return False


def card_carriers(card: dict):
    for entry in card.get("evidence") or []:
        if entry.get("snippet"):
            yield entry, "snippet"
    if card.get("excerpt"):
        yield card, "excerpt"
    if (card.get("fragment") or {}).get("text"):
        yield card["fragment"], "text"


def covered_card(card: dict, known: list[dict]) -> bool:
    carriers = list(card_carriers(card))
    return bool(carriers) and all(covers(known, holder.get("coverage_ranges") or [])
                                  for holder, _ in carriers)


def shorten_page(cards: list[dict], known: list[dict]) -> list[dict]:
    """Keep the matched identities and cursor. Only replace the delivered view."""
    if not known:
        return cards
    out = []
    for original in cards:
        card = original
        if covered_card(card, known):
            card = {k: v for k, v in card.items() if k not in
                    ("coverage_ranges", "coverage_text_offset", "excerpt", "evidence", "fragment")}
            evidence = [{k: v for k, v in item.items()
                         if k not in ("snippet", "coverage_ranges", "coverage_text_offset")}
                        for item in original.get("evidence") or []]
            if evidence:
                card["evidence"] = evidence
            card["already_in_window"] = True
        out.append(card)
    return out
