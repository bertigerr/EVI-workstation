"""Read Rocket.Chat subscriptions, messages and threads using the authenticated user's API."""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote

from workstation.config import AccountConfig, Credential
from workstation.http import JsonTransport, TransportError
from workstation.schema import WorkstationItem, clean_snippet

# List route, response field, room selector prefix, history route, UI path.
_ROOMS = {
    "channels": ("channels.list.joined", "channels", "", "channels.history", "channel"),
    "groups": ("groups.list", "groups", "group:", "groups.history", "group"),
    "dms": ("im.list", "ims", "dm:", "im.history", "direct"),
}
_PAGE_SIZE = 25
_MAX_PAGES = 10
_LEGACY_WINDOW = 4  # per room type; at most 3 listings + 12 searches per window
_MISSING_ROOM = "error-roomId-param-not-provided"


def _room(channel: str) -> tuple[str, str]:
    kind = "channels"
    if ":" in channel:
        prefix, _, channel = channel.partition(":")
        kind = {"group": "groups", "dm": "dms"}.get(prefix, "")
    if not kind or not channel.strip() or ":" in channel:
        raise ValueError("Rocket.Chat requires --channel <room_id|group:room_id|dm:room_id>")
    return kind, channel


class RocketChat:
    def __init__(self, acc: AccountConfig, cred: Credential, transport: JsonTransport) -> None:
        self.acc = acc
        self.cred = cred
        self.transport = transport

    def _page(
        self, route: str, field: str, params: dict[str, str], offset: int, count: int
    ) -> tuple[list[dict[str, Any]], int | None]:
        data = self.transport.request_json(
            self.acc, self.cred, "GET", f"/api/v1/{route}",
            params={**params, "offset": str(offset), "count": str(count)},
        )
        if not isinstance(data, dict):
            raise TransportError(f"Invalid Rocket.Chat {route} response")
        if data.get("success") is False:
            if data.get("errorType") == _MISSING_ROOM:
                raise TransportError(_MISSING_ROOM)
            raise TransportError(f"Rocket.Chat rejected {route}")
        rows = data.get(field)
        if not isinstance(rows, list) or any(
            not isinstance(row, dict) or not isinstance(row.get("_id"), str) or not row["_id"] for row in rows
        ):
            raise TransportError(f"Invalid Rocket.Chat {route} results")
        total = data.get("total")
        return rows, total if isinstance(total, int) else None

    def _rows(
        self, route: str, field: str, limit: int, **params: str
    ) -> list[dict[str, Any]]:
        found: dict[str, dict[str, Any]] = {}
        offset = 0
        for _ in range(_MAX_PAGES):
            count = min(limit - len(found), _PAGE_SIZE)
            rows, total = self._page(route, field, params, offset, count)
            before = len(found)
            for row in rows:
                found.setdefault(str(row["_id"]), row)
                if len(found) == limit:
                    return list(found.values())
            offset += len(rows)
            if len(found) == before or (offset >= total if total is not None else len(rows) < count):
                break
        return list(found.values())

    def _room_item(self, kind: str, row: dict[str, Any]) -> WorkstationItem:
        _, _, prefix, _, path = _ROOMS[kind]
        rid = str(row["_id"])
        name = str(row.get("name") or row.get("fname") or "")
        if kind == "dms":
            users = row.get("usernames")
            if isinstance(users, list):
                name = ", ".join(f"@{user}" for user in users if isinstance(user, str)) or name
            title = name or rid
        else:
            title = f"#{name or rid}"
        target = rid if kind == "dms" else name or rid
        return WorkstationItem(
            id=f"{prefix}{rid}", domain="chat", account=self.acc.id, provider=self.acc.provider,
            title=title[:200], subtitle=clean_snippet(str(row.get("topic") or ""), self.acc.max_snippet_chars),
            ts=str(row.get("_updatedAt") or ""), url=f"{self.acc.base_url}/{path}/{quote(target, safe='')}",
            badges=(kind,), extra={"room_id": rid},
        )

    def _message(
        self, msg: dict[str, Any], kind: str = "", room_id: str = "", thread_id: str = ""
    ) -> WorkstationItem:
        sender = msg.get("u")
        user = str(sender.get("username") or "") if isinstance(sender, dict) else ""
        rid = str(msg.get("rid") or room_id)
        mid = str(msg["_id"])
        extra: dict[str, Any] = {"room_id": rid}
        url = self.acc.base_url
        if kind and rid:
            _, _, prefix, _, path = _ROOMS[kind]
            extra["channel"] = prefix + rid
            url += f"/{path}/{quote(rid, safe='')}?msg={quote(mid, safe='')}"
        parent = str(msg.get("tmid") or thread_id)
        if isinstance(msg.get("tcount"), int) and msg["tcount"] > 0:
            extra["reply_count"] = msg["tcount"]
            parent = parent or mid
        if parent:
            extra["thread_id"] = parent
        return WorkstationItem(
            id=mid, domain="chat", account=self.acc.id, provider=self.acc.provider,
            title=f"@{user}" if user else "message", subtitle=f"room:{rid}" if rid else "",
            author=user, ts=str(msg.get("ts") or ""), url=url,
            snippet=clean_snippet(str(msg.get("msg") or ""), self.acc.max_snippet_chars), extra=extra,
        )

    def _legacy_search(self, query: str, window: int, limit: int) -> list[WorkstationItem]:
        # Pre-9.3 chat.search requires a roomId. Only fan out over the caller's own
        # joined rooms, and make any unsearched window explicit even on zero hits.
        offset = window * _LEGACY_WINDOW
        more = False
        matches: dict[str, WorkstationItem] = {}
        for kind, (route, field, *_) in _ROOMS.items():
            rooms, total = self._page(route, field, {}, offset, _LEGACY_WINDOW + 1)
            if total is not None and len(rooms) < _LEGACY_WINDOW and offset + len(rooms) < total:
                raise TransportError("Rocket.Chat room page too short; use room-scoped search")
            more |= len(rooms) > _LEGACY_WINDOW or (total is not None and total > offset + _LEGACY_WINDOW)
            for room in rooms[:_LEGACY_WINDOW]:
                rid = str(room["_id"])
                rows, _total = self._page("chat.search", "messages", {"roomId": rid, "searchText": query}, 0, limit)
                for msg in rows[:limit]:
                    if msg["_id"] not in matches:
                        matches[msg["_id"]] = self._message(msg, kind, rid)
        items = sorted(matches.values(), key=lambda item: item.ts, reverse=True)[:limit]
        if more:
            next_id = f"rooms:{window + 1}"
            if not items:
                items.append(WorkstationItem(
                    id=next_id, domain="chat", account=self.acc.id, provider=self.acc.provider,
                    title="No matches in this room window", subtitle=f"Continue search with --id {next_id}",
                    badges=("continuation",),
                ))
            items[0].extra["next_id"] = next_id
        return items

    def run(self, action: str, channel: str, query: str, item_id: str, limit: int) -> list[WorkstationItem]:
        if action in _ROOMS:
            route, field, *_ = _ROOMS[action]
            return [self._room_item(action, row) for row in self._rows(route, field, limit)]
        if action in {"history", "threads"}:
            kind, rid = _room(channel)
            if action == "threads":
                rows = self._rows("chat.getThreadsList", "threads", limit, rid=rid)
                return [self._message(row, kind, rid, str(row["_id"])) for row in rows]
            rows = self._rows(_ROOMS[kind][3], "messages", limit, roomId=rid)
            return [self._message(row, kind, rid) for row in rows]
        if action == "thread":
            if not item_id.strip():
                raise ValueError("Rocket.Chat thread requires --id <root_message_id>")
            rows = self._rows("chat.getThreadMessages", "messages", limit, tmid=item_id)
            return [self._message(row, thread_id=item_id) for row in rows]
        if action == "search":
            if not query.strip():
                raise ValueError("Rocket.Chat search requires --query <text>")
            if item_id:
                if channel or not re.fullmatch(r"rooms:[0-9]{1,6}", item_id):
                    raise ValueError("Use --id rooms:N only for an all-room search window")
                return self._legacy_search(query, int(item_id[6:]), limit)
            if channel:
                kind, rid = _room(channel)
                rows = self._rows("chat.search", "messages", limit, roomId=rid, searchText=query)
                return [self._message(row, kind, rid) for row in rows]
            try:
                rows = self._rows("chat.search", "messages", limit, searchText=query)
            except TransportError as exc:
                error = str(exc)
                if error != _MISSING_ROOM and not (error.startswith("HTTP 400") and _MISSING_ROOM in error):
                    raise
                return self._legacy_search(query, 0, limit)
            return [self._message(row) for row in rows]
        raise ValueError(f"Unsupported Rocket.Chat action {action!r}")
