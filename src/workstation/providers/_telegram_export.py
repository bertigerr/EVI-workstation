"""Read operator-selected Telegram Desktop JSON, without opening sessions or media."""
from __future__ import annotations

import heapq
import json
import os
import re
import stat
from collections import Counter
from collections.abc import Iterator
from itertools import islice
from typing import Any

from workstation.config import AccountConfig, ConfigError, Credential
from workstation.schema import WorkstationItem, clean_snippet

_MAX_BYTES = 128 * 1024 * 1024
_INVALID = "Expected a Telegram Desktop JSON chat or account export"


def _read_export(path: object, size: object) -> bytes:
    if path == "env://EVI_BROKER_CONFIG":
        path = os.environ.get("EVI_BROKER_CONFIG")
    if not isinstance(path, str) or not path.startswith("/") or "\0" in path:
        raise ConfigError("Set export_path to an absolute file path or grant EVI_BROKER_CONFIG")
    parts = path.split("/")[1:]
    if any(part in {"", ".", ".."} for part in parts):
        raise ConfigError("export_path must be an absolute path without traversal")
    if type(size) is not int or not 1 <= size <= _MAX_BYTES:
        raise ConfigError(f"export_max_bytes must be between 1 and {_MAX_BYTES}")
    if os.name != "posix" or os.open not in os.supports_dir_fd or not hasattr(os, "O_NOFOLLOW"):
        raise ConfigError("Telegram export requires POSIX ownership and no-follow file access")

    # Pin every parent directory while opening its child. A path-based lstat followed
    # by open would allow an intermediate component to be replaced with a symlink.
    flags = os.O_RDONLY | os.O_NOFOLLOW
    try:
        parent = os.open("/", flags | os.O_DIRECTORY)
        try:
            for part in parts[:-1]:
                child = os.open(part, flags | os.O_DIRECTORY, dir_fd=parent)
                os.close(parent)
                parent = child
            fd = os.open(parts[-1], flags | os.O_NONBLOCK, dir_fd=parent)
        finally:
            os.close(parent)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) not in {0o400, 0o600}
            ):
                raise ConfigError("Telegram export must be a single-link, owner-only regular file (chmod 600)")
            if info.st_size > size:
                raise ConfigError("Telegram export exceeds export_max_bytes")
            data = stream.read(size + 1)
    except (OSError, UnicodeError):
        raise ConfigError("Cannot open Telegram export; check broker access and avoid symlinks") from None
    if len(data) > size:
        raise ConfigError("Telegram export exceeds export_max_bytes")
    return data


def _id(value: object) -> str:
    if isinstance(value, (str, int)) and re.fullmatch(r"-?[0-9]{1,20}", str(value)):
        return str(value)
    return ""


def load_export(acc: AccountConfig, cred: Credential) -> dict[str, dict[str, Any]]:
    if acc.provider != "telegram_export" or acc.base_url != "local://telegram-export" or cred.type != "none":
        raise ConfigError("telegram_export requires local://telegram-export and credential type none")
    if acc.mode != "read_only":
        raise ConfigError("telegram_export requires read_only mode")
    data = _read_export(acc.extra.get("export_path"), acc.extra.get("export_max_bytes", 32 * 1024 * 1024))
    try:
        raw = json.loads(data.decode("utf-8-sig"))
    except (ValueError, RecursionError):
        raise ConfigError(_INVALID) from None
    if not isinstance(raw, dict):
        raise ConfigError(_INVALID)
    chats = raw.get("chats")
    rows = chats.get("list") if isinstance(chats, dict) else [raw]
    if not isinstance(rows, list):
        raise ConfigError(_INVALID)
    for row in rows:
        if (
            not isinstance(row, dict)
            or not _id(row.get("id"))
            or not isinstance(row.get("type"), str)
            or not re.fullmatch(r"[a-z_]{1,64}", row["type"])
            or not isinstance(row.get("messages"), list)
        ):
            raise ConfigError(_INVALID)
    # Desktop uses independent ID spaces for users, groups and channels. Never
    # merge two different conversations that happen to have the same number.
    counts = Counter(str(row["id"]) for row in rows)
    rooms: dict[str, dict[str, Any]] = {}
    for row in rows:
        cid = str(row["id"])
        key = f"{row['type']}:{cid}" if counts[cid] > 1 else cid
        if key in rooms:
            raise ConfigError("Duplicate Telegram chat in export")
        rooms[key] = row
    return rooms


def _text(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        # Rich text entities carry both display text and metadata such as links.
        parts = (part.get("text") if isinstance(part, dict) else part for part in value)
        return "".join(part for part in parts if isinstance(part, str))
    return ""


def _display(value: object, limit: int = 200) -> str:
    # JSON escape sequences may decode to isolated surrogates, invalid in UTF-8 output.
    return clean_snippet(_text(value)[:8192], limit).encode("utf-8", "replace").decode()


def _messages(
    rooms: dict[str, dict[str, Any]], needle: str
) -> Iterator[tuple[str, str, dict[str, Any], str]]:
    for cid, room in rooms.items():
        for msg in reversed(room["messages"]):
            if not isinstance(msg, dict) or msg.get("type") != "message" or not _id(msg.get("id")):
                continue
            text = _text(msg.get("text"))
            if needle and needle not in text.casefold():
                continue
            date = _display(msg.get("date"), 40) or _id(msg.get("date_unixtime"))
            yield date, cid, msg, text


def run_export(
    acc: AccountConfig, cred: Credential, action: str, channel: str, query: str, limit: int
) -> list[WorkstationItem]:
    if action not in {"channels", "history", "search"}:
        raise ValueError("telegram_export supports only channels, history and search")
    if action == "history" and not channel:
        raise ValueError("Telegram export history requires --channel <chat_id>")
    if action == "search" and not query.strip():
        raise ValueError("Telegram export search requires --query <text>")
    rooms = load_export(acc, cred)
    if action == "channels":
        items = []
        for cid, room in rooms.items():
            items.append(WorkstationItem(
                id=cid, domain="chat", account=acc.id, provider=acc.provider,
                title=_display(room.get("name")) or cid, subtitle=room["type"],
            ))
            if len(items) == limit:
                break
        return items
    if channel:
        if channel not in rooms:
            raise ValueError("Unknown Telegram chat; select a chat ID from channels")
        rooms = {channel: rooms[channel]}
    matches = _messages(rooms, query.strip().casefold() if action == "search" else "")
    # Desktop writes each conversation oldest first. A scoped history or search
    # can stop at the limit; only cross-room queries need to compare dates.
    latest = islice(matches, limit) if len(rooms) == 1 else heapq.nlargest(limit, matches, key=lambda match: match[0])
    items = []
    for date, cid, msg, text in latest:
        room = rooms[cid]
        items.append(WorkstationItem(
            id=str(msg["id"]), domain="chat", account=acc.id, provider=acc.provider,
            title=_display(room.get("name")) or cid, subtitle=room["type"],
            author=_display(msg.get("from")), ts=date,
            snippet=_display(text, acc.max_snippet_chars), extra={"chat_id": cid},
        ))
    return items
