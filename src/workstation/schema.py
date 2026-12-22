"""Canonical UI-ready response contract (`evi.workstation.v1`)."""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from html import unescape
from typing import Any

from workstation import SCHEMA_VERSION

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def clean_snippet(text: str | None, max_chars: int = 600) -> str:
    """Strip HTML tags, collapse whitespace, and cap length for LLM/UI safety."""
    if not text:
        return ""
    plain = _WS_RE.sub(" ", unescape(_TAG_RE.sub(" ", text))).strip()
    if len(plain) <= max_chars:
        return plain
    return plain[: max(0, max_chars - 1)].rstrip() + "…"


@dataclass(frozen=True, slots=True)
class WorkstationItem:
    """Normalized card item consumable by both Entity (LLM) and EVI UI."""

    id: str
    domain: str
    account: str
    provider: str
    title: str
    snippet: str = ""
    subtitle: str = ""
    author: str = ""
    ts: str = ""
    url: str = ""
    badges: tuple[str, ...] = ()
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["badges"] = list(self.badges)
        if not data["extra"]:
            del data["extra"]
        return data


@dataclass(frozen=True, slots=True)
class WorkstationResponse:
    """Top-level JSON envelope returned by all workstation skills and CLI commands."""

    ok: bool
    domain: str
    action: str
    account: str
    items: tuple[WorkstationItem, ...] = ()
    meta: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    truncated: bool = False
    schema: str = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema": self.schema,
            "ok": self.ok,
            "domain": self.domain,
            "action": self.action,
            "account": self.account,
            "count": len(self.items),
            "truncated": self.truncated,
            "items": [item.to_dict() for item in self.items],
        }
        if self.meta:
            payload["meta"] = self.meta
        if self.error is not None:
            payload["error"] = self.error
        return payload

    def to_json(self, *, max_bytes: int = 15_500) -> str:
        payload = self.to_dict()
        pretty = json.dumps(payload, ensure_ascii=False, indent=2)
        if len(pretty.encode("utf-8")) <= max_bytes:
            return pretty
        compact = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if len(compact.encode("utf-8")) <= max_bytes:
            return compact
        items = list(payload["items"])
        while items:
            items.pop()
            payload["items"] = items
            payload["count"] = len(items)
            payload["truncated"] = True
            compact = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            if len(compact.encode("utf-8")) <= max_bytes:
                return compact
        # Account errors and metadata alone can exceed the broker budget.
        payload["truncated"] = True
        payload.pop("meta", None)
        if self.meta.get("partial"):
            payload["meta"] = {"partial": True}
        if self.error is not None:
            payload["error"] = "Error details exceeded the output limit."
        for field_name in ("domain", "action", "account"):
            payload[field_name] = payload[field_name][:64]
        compact = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if len(compact.encode("utf-8")) > max_bytes:
            raise ValueError("Output budget too small for a workstation response")
        return compact
