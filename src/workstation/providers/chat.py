"""Messenger adapters: Rocket.Chat (self-hosted/SaaS), Slack, Telegram."""
from __future__ import annotations

from typing import Any

from workstation.config import AccountConfig, Credential
from workstation.http import JsonTransport, TransportError
from workstation.schema import WorkstationItem, clean_snippet


def _rc_message(acc: AccountConfig, msg: dict[str, Any]) -> WorkstationItem:
    user = str((msg.get("u") or {}).get("username", ""))
    rid = str(msg.get("rid", ""))
    return WorkstationItem(
        id=str(msg.get("_id", "")),
        domain="chat",
        account=acc.id,
        provider=acc.provider,
        title=f"@{user}" if user else "message",
        subtitle=f"room:{rid}" if rid else "",
        author=user,
        ts=str(msg.get("ts", "")),
        url=f"{acc.base_url}/channel/{rid}" if rid else acc.base_url,
        snippet=clean_snippet(str(msg.get("msg", "")), acc.max_snippet_chars),
    )


def _slack_message(acc: AccountConfig, msg: dict[str, Any], channel: str = "") -> WorkstationItem:
    ts = str(msg.get("ts", ""))
    user = str(msg.get("username") or msg.get("user") or "")
    ch = channel or str((msg.get("channel") or {}).get("name", ""))
    return WorkstationItem(
        id=ts,
        domain="chat",
        account=acc.id,
        provider=acc.provider,
        title=f"#{ch}" if ch else (user or "message"),
        subtitle=user,
        author=user,
        ts=ts,
        url=str(msg.get("permalink", "")),
        snippet=clean_snippet(str(msg.get("text", "")), acc.max_snippet_chars),
    )


def run_chat(
    acc: AccountConfig,
    cred: Credential,
    transport: JsonTransport,
    action: str,
    *,
    channel: str = "",
    query: str = "",
    body: str = "",
    limit: int = 20,
) -> list[WorkstationItem]:
    if action == "draft":
        acc.require_mode("draft")
        if not channel or not body:
            raise ValueError("chat draft requires --channel <room_or_channel_id> and --body <text>")
        return [
            WorkstationItem(
                id=f"draft:{channel}",
                domain="chat",
                account=acc.id,
                provider=acc.provider,
                title=f"Draft message to {channel}",
                subtitle="Preview only (not sent)",
                url=acc.base_url if acc.base_url.startswith("https://") else "",
                snippet=clean_snippet(body, acc.max_snippet_chars),
                badges=("draft", "needs_approval"),
                extra={"draft": True, "sent": False, "channel": channel, "proposed_body": body},
            )
        ]
    if acc.provider == "rocketchat":
        if action == "channels":
            data = transport.request_json(
                acc, cred, "GET", "/api/v1/channels.list.joined", params={"count": str(limit)}
            )
            return [
                WorkstationItem(
                    id=str(c.get("_id", "")),
                    domain="chat",
                    account=acc.id,
                    provider=acc.provider,
                    title=f"#{c.get('name', '')}",
                    subtitle=str(c.get("topic", "")),
                    ts=str(c.get("_updatedAt", "")),
                    url=f"{acc.base_url}/channel/{c.get('name', '')}",
                )
                for c in (data.get("channels") or [])
                if isinstance(c, dict)
            ]
        if action == "history":
            if not channel:
                raise ValueError("chat history requires --channel <room_id>")
            data = transport.request_json(
                acc, cred, "GET", "/api/v1/channels.history", params={"roomId": channel, "count": str(limit)}
            )
            return [_rc_message(acc, m) for m in (data.get("messages") or []) if isinstance(m, dict)]
        if action == "search":
            if not channel or not query:
                raise ValueError("rocketchat search requires --channel <room_id> and --query <text>")
            data = transport.request_json(
                acc,
                cred,
                "GET",
                "/api/v1/chat.search",
                params={"roomId": channel, "searchText": query, "count": str(limit)},
            )
            return [_rc_message(acc, m) for m in (data.get("messages") or []) if isinstance(m, dict)]
    elif acc.provider == "slack":
        if action == "channels":
            data = transport.request_json(acc, cred, "GET", "/conversations.list", params={"limit": str(limit)})
            if data.get("ok") is False:
                raise TransportError(f"Slack API error: {data.get('error', 'unknown')}")
            return [
                WorkstationItem(
                    id=str(c.get("id", "")),
                    domain="chat",
                    account=acc.id,
                    provider=acc.provider,
                    title=f"#{c.get('name', '')}",
                    subtitle=str((c.get("topic") or {}).get("value", "")),
                )
                for c in (data.get("channels") or [])
                if isinstance(c, dict)
            ]
        if action == "history":
            if not channel:
                raise ValueError("chat history requires --channel <channel_id>")
            data = transport.request_json(
                acc, cred, "GET", "/conversations.history", params={"channel": channel, "limit": str(limit)}
            )
            if data.get("ok") is False:
                raise TransportError(f"Slack API error: {data.get('error', 'unknown')}")
            return [_slack_message(acc, m, channel) for m in (data.get("messages") or []) if isinstance(m, dict)]
        if action == "search":
            if not query:
                raise ValueError("slack search requires --query <text>")
            data = transport.request_json(
                acc, cred, "GET", "/search.messages", params={"query": query, "count": str(limit)}
            )
            if data.get("ok") is False:
                raise TransportError(f"Slack API error: {data.get('error', 'unknown')}")
            matches = (data.get("messages") or {}).get("matches") or []
            return [_slack_message(acc, m) for m in matches if isinstance(m, dict)]
    elif acc.provider == "telegram":
        if action == "channels":
            data = transport.request_json(
                acc, cred, "GET", f"/bot{cred.token}/getUpdates", params={"limit": str(max(limit, 20))}
            )
            seen_chats: set[str] = set()
            channels: list[WorkstationItem] = []
            for upd in data.get("result") or []:
                msg = upd.get("message") or upd.get("channel_post") or {}
                if not isinstance(msg, dict):
                    continue
                chat = msg.get("chat") or {}
                cid = str(chat.get("id", ""))
                if not cid or cid in seen_chats:
                    continue
                seen_chats.add(cid)
                title = str(chat.get("title") or chat.get("username") or cid)
                channels.append(
                    WorkstationItem(
                        id=cid,
                        domain="chat",
                        account=acc.id,
                        provider=acc.provider,
                        title=title,
                        subtitle=str(chat.get("type", "")),
                        ts=str(msg.get("date", "")),
                    )
                )
                if len(channels) >= limit:
                    break
            return channels
        if action == "history":
            data = transport.request_json(
                acc, cred, "GET", f"/bot{cred.token}/getUpdates", params={"limit": str(limit)}
            )
            items: list[WorkstationItem] = []
            for upd in data.get("result") or []:
                msg = upd.get("message") or upd.get("channel_post") or {}
                if not isinstance(msg, dict):
                    continue
                chat = msg.get("chat") or {}
                sender = msg.get("from") or {}
                items.append(
                    WorkstationItem(
                        id=str(msg.get("message_id", upd.get("update_id", ""))),
                        domain="chat",
                        account=acc.id,
                        provider=acc.provider,
                        title=str(chat.get("title") or chat.get("username") or chat.get("id", "")),
                        author=str(sender.get("username") or sender.get("first_name", "")),
                        ts=str(msg.get("date", "")),
                        snippet=clean_snippet(str(msg.get("text") or msg.get("caption") or ""), acc.max_snippet_chars),
                    )
                )
            return items
    else:
        raise ValueError(f"Unsupported chat provider: {acc.provider!r}")
    raise ValueError(f"Unsupported chat action {action!r} for provider {acc.provider!r}")
