"""Byte-bounded detail cards for Confluence and Jira GETs."""
from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import replace
from typing import Any

from workstation.http import TransportError
from workstation.schema import WorkstationItem


def response_object(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise TransportError(f"Invalid {label} response")
    return value


def response_rows(data: Any, field: str) -> list[dict[str, Any]]:
    rows = response_object(data, field).get(field)
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise TransportError(f"Invalid {field} results")
    return rows


def page_has_more(
    data: dict[str, Any], offset: int, count: int, *, start_key: str, total_key: str,
    has_next: bool = False, preview: bool,
) -> bool:
    start = data.get(start_key, offset)
    total = data.get(total_key, 0)
    if type(start) is not int or start < 0 or start != offset or type(total) is not int or total < 0:
        raise TransportError("Invalid pagination metadata")
    more = has_next or offset + count < total
    if more and not count and not preview:
        raise TransportError("Empty page with more results advertised")
    return more


def _size(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())


def detail_budget(item: WorkstationItem) -> tuple[WorkstationItem, int]:
    # The 15,500-byte envelope drops whole cards when even compact JSON overflows.
    # Leave space for the envelope, account metadata and pagination keys.
    size = _size(item.to_dict())
    if size > 4000:
        item = replace(
            item, title=item.title[:160], subtitle=item.subtitle[:128], snippet=item.snippet[:256],
            author=item.author[:80], ts=item.ts[:64], badges=tuple(b[:64] for b in item.badges),
            url=item.url if len(item.url) <= 1024 else "",
        )
        size = _size(item.to_dict())
    if size > 8000:
        raise ValueError("Page or issue metadata exceeds the detail card budget")
    return item, 13_500 - size


def text_page(text: str, offset: int, budget: int, **metadata: Any) -> dict[str, Any]:
    """Slice by character, accounting for UTF-8 bytes and JSON escapes on the wire."""
    if not 0 <= offset <= len(text):
        raise ValueError("Text offset outside the available content")
    budget -= _size(metadata)
    if budget < 8:
        raise ValueError("Record metadata exceeds the detail card budget")
    end = min(len(text), offset + budget - 2)
    chunk = text[offset:end]
    while (size := _size(chunk)) > budget:
        # Estimate using the observed encoding cost; at least one code point fits.
        end = offset + max(1, len(chunk) * budget // size)
        chunk = chunk[:end - offset]
    return {
        **metadata, "body": chunk, "offset": offset, "total_chars": len(text),
        "next_offset": end if end < len(text) else None,
    }


def record_page(
    records: Iterable[dict[str, Any]], offset: int, limit: int, budget: int, *, more: bool = False,
    preview: bool = False,
) -> tuple[list[dict[str, Any]], int | None]:
    """Consume records starting at offset, advancing only over those actually emitted."""
    page: list[dict[str, Any]] = []
    for record in records:
        if len(page) == limit:
            more = True
            break
        size = _size(record) + 1
        if size > budget:
            if page:
                more = True
                break
            # Long comments and custom fields can be read separately by ID.
            key = "body" if "body" in record else "value"
            value = record.pop(key, None)
            room = budget - _size(record) - 48
            if value is None or room < 10:
                if preview:
                    return [], offset
                raise ValueError("Record metadata exceeds the detail card budget")
            if not isinstance(value, str):
                value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            record[key] = text_page(value, 0, room)["body"]
            record["truncated"] = True
            size = _size(record) + 1
        page.append(record)
        budget -= size
    return page, offset + len(page) if page and more else None
