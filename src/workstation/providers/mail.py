"""Email adapters: Outlook (Microsoft Graph), Gmail REST API, and On-Prem/generic IMAP."""
from __future__ import annotations

import base64
import email
import imaplib
import ssl
import urllib.parse
from email.header import decode_header
from email.message import EmailMessage
from typing import Any

from workstation.config import AccountConfig, Credential
from workstation.http import JsonTransport, TransportError, safe_numeric_id, safe_path_segment
from workstation.schema import WorkstationItem, clean_snippet


def gmail_api_prefix(acc: AccountConfig) -> str:
    """Return Gmail REST prefix without duplicating '/gmail/v1' when already present in base_url."""
    base = acc.base_url.rstrip("/")
    return "" if base.lower().endswith("/gmail/v1") else "/gmail/v1"


def _safe_imap_query(raw: str) -> str:
    cleaned = "".join(ch for ch in raw if ord(ch) >= 32).strip()[:256]
    return cleaned.replace("\\", "\\\\").replace('"', '\\"')


def _decode_mime(raw: str | None) -> str:
    if not raw:
        return ""
    parts: list[str] = []
    for chunk, enc in decode_header(raw):
        if isinstance(chunk, bytes):
            parts.append(chunk.decode(enc or "utf-8", errors="replace"))
        else:
            parts.append(chunk)
    return "".join(parts).strip()


def _msgraph_item(acc: AccountConfig, msg: dict[str, Any]) -> WorkstationItem:
    sender = (((msg.get("from") or {}).get("emailAddress") or {}).get("address")) or ""
    body_text = str(((msg.get("body") or {}).get("content")) or msg.get("bodyPreview") or "")
    badges = ("unread",) if msg.get("isRead") is False else ()
    return WorkstationItem(
        id=str(msg.get("id", "")),
        domain="mail",
        account=acc.id,
        provider=acc.provider,
        title=str(msg.get("subject", "(no subject)")),
        subtitle=sender,
        author=sender,
        ts=str(msg.get("receivedDateTime", "")),
        url=str(msg.get("webLink", "")),
        snippet=clean_snippet(body_text, acc.max_snippet_chars),
        badges=badges,
    )


def _gmail_header(headers: list[dict[str, Any]], name: str) -> str:
    target = name.lower()
    for h in headers:
        if str(h.get("name", "")).lower() == target:
            return str(h.get("value", ""))
    return ""


def _gmail_item(acc: AccountConfig, msg: dict[str, Any]) -> WorkstationItem:
    headers = (msg.get("payload") or {}).get("headers") or []
    hdr_list = [h for h in headers if isinstance(h, dict)]
    subject = _gmail_header(hdr_list, "Subject") or "(no subject)"
    sender = _gmail_header(hdr_list, "From")
    date = _gmail_header(hdr_list, "Date")
    labels = tuple(str(x) for x in (msg.get("labelIds") or []) if x in {"UNREAD", "IMPORTANT"})
    return WorkstationItem(
        id=str(msg.get("id", "")),
        domain="mail",
        account=acc.id,
        provider=acc.provider,
        title=subject,
        subtitle=sender,
        author=sender,
        ts=date,
        snippet=clean_snippet(str(msg.get("snippet", "")), acc.max_snippet_chars),
        badges=labels,
    )


def _run_imap(
    acc: AccountConfig, cred: Credential, action: str, query: str, item_id: str, limit: int
) -> list[WorkstationItem]:
    if action not in {"read", "unread", "search"}:
        raise ValueError(f"Unsupported IMAP mail action: {action!r}")
    parsed = urllib.parse.urlsplit(acc.base_url)
    if parsed.scheme != "imaps" or not parsed.hostname:
        raise TransportError(f"IMAP account {acc.id!r} requires imaps://<host>[:port] base_url")
    port = parsed.port or 993
    ctx = ssl.create_default_context(cafile=acc.ca_bundle) if acc.ca_bundle else ssl.create_default_context()
    items: list[WorkstationItem] = []
    with imaplib.IMAP4_SSL(parsed.hostname, port, ssl_context=ctx, timeout=acc.timeout_sec) as conn:
        conn.login(cred.username, cred.password)
        status, _ = conn.select("INBOX", readonly=True)
        if status != "OK":
            raise TransportError("Could not open IMAP inbox")
        if action == "read":
            if not item_id:
                raise ValueError("mail read requires --id <uid>")
            ids = [safe_numeric_id(item_id, "IMAP message UID")]
        else:
            if action == "unread":
                status, data = conn.uid("search", "UNSEEN")
            elif query:
                clean_q = _safe_imap_query(query)
                if clean_q.isascii():
                    status, data = conn.uid("search", f'TEXT "{clean_q}"')
                else:
                    # stdlib imaplib.IMAP4._command calls self.send(literal) with raw bytes
                    conn.literal = clean_q.encode("utf-8")  # type: ignore[assignment]
                    status, data = conn.uid("search", "CHARSET", "UTF-8", "TEXT")
            else:
                status, data = conn.uid("search", "ALL")
            if status != "OK":
                raise TransportError(f"IMAP search failed with status {status!r}")
            if not data or not isinstance(data[0], bytes) or not data[0]:
                return []
            ids = [u.decode("ascii") for u in data[0].split()[-limit:][::-1]]
        for uid in ids:
            fetch_spec = "(RFC822.HEADER)" if action != "read" else "(BODY.PEEK[HEADER] BODY.PEEK[TEXT]<0.65536>)"
            status, fetched = conn.uid("fetch", uid, fetch_spec)
            if status != "OK" or not fetched:
                continue
            parts = [item[1] for item in fetched if isinstance(item, tuple) and isinstance(item[1], bytes)]
            if not parts:
                continue
            raw_bytes = parts[0] if len(parts) == 1 else (parts[0] + b"\r\n" + parts[1])
            msg = email.message_from_bytes(raw_bytes)
            body_preview = ""
            if action == "read":
                if msg.is_multipart():
                    for part in msg.walk():
                        if part.get_content_type() == "text/plain":
                            payload = part.get_payload(decode=True)
                            if isinstance(payload, bytes):
                                body_preview = payload.decode("utf-8", errors="replace")
                                break
                else:
                    payload = msg.get_payload(decode=True)
                    if isinstance(payload, bytes):
                        body_preview = payload.decode("utf-8", errors="replace")
                if not body_preview and len(parts) > 1:
                    body_preview = parts[1].decode("utf-8", errors="replace")
            items.append(
                WorkstationItem(
                    id=uid,
                    domain="mail",
                    account=acc.id,
                    provider=acc.provider,
                    title=_decode_mime(msg.get("Subject")) or "(no subject)",
                    subtitle=_decode_mime(msg.get("From")),
                    author=_decode_mime(msg.get("From")),
                    ts=str(msg.get("Date", "")),
                    snippet=clean_snippet(body_preview, acc.max_snippet_chars),
                )
            )
    return items


def _create_mail_draft(
    acc: AccountConfig,
    cred: Credential,
    transport: JsonTransport,
    *,
    to: str,
    subject: str,
    body: str,
) -> list[WorkstationItem]:
    acc.require_mode("draft")
    if not to or not subject:
        raise ValueError("mail draft requires --to <recipient> and --subject <text>")
    if acc.provider == "msgraph":
        payload = {
            "subject": subject,
            "body": {"contentType": "Text", "content": body},
            "toRecipients": [{"emailAddress": {"address": addr.strip()}} for addr in to.split(",") if addr.strip()],
        }
        data = transport.request_json(
            acc, cred, "POST", "/me/messages", body=payload, required_mode="draft"
        )
        return [
            WorkstationItem(
                id=str(data.get("id", "draft")),
                domain="mail",
                account=acc.id,
                provider=acc.provider,
                title=str(data.get("subject", subject)),
                subtitle=f"Draft to {to}",
                url=str(data.get("webLink", "")),
                snippet=clean_snippet(body, acc.max_snippet_chars),
                badges=("draft",),
                extra={"draft": True, "sent": False, "to": to, "subject": subject},
            )
        ]
    if acc.provider == "gmail":
        msg = EmailMessage()
        msg["To"] = to
        msg["Subject"] = subject
        msg.set_content(body)
        raw_b64 = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")
        prefix = gmail_api_prefix(acc)
        data = transport.request_json(
            acc,
            cred,
            "POST",
            f"{prefix}/users/me/drafts",
            body={"message": {"raw": raw_b64}},
            required_mode="draft",
        )
        return [
            WorkstationItem(
                id=str(data.get("id", "draft")),
                domain="mail",
                account=acc.id,
                provider=acc.provider,
                title=subject,
                subtitle=f"Draft to {to}",
                snippet=clean_snippet(body, acc.max_snippet_chars),
                badges=("draft",),
                extra={"draft": True, "sent": False, "to": to, "subject": subject},
            )
        ]
    if acc.provider == "imap":
        return [
            WorkstationItem(
                id="local-draft",
                domain="mail",
                account=acc.id,
                provider=acc.provider,
                title=subject,
                subtitle=f"Draft preview to {to} (not sent)",
                snippet=clean_snippet(body, acc.max_snippet_chars),
                badges=("draft", "needs_approval"),
                extra={"draft": True, "sent": False, "preview_only": True, "to": to, "subject": subject, "body": body},
            )
        ]
    raise ValueError(f"Unsupported mail provider for draft: {acc.provider!r}")


def run_mail(
    acc: AccountConfig,
    cred: Credential,
    transport: JsonTransport,
    action: str,
    *,
    query: str = "",
    item_id: str = "",
    to: str = "",
    subject: str = "",
    body: str = "",
    limit: int = 20,
) -> list[WorkstationItem]:
    if action == "draft":
        return _create_mail_draft(acc, cred, transport, to=to, subject=subject, body=body)
    if acc.provider == "msgraph":
        if action in {"search", "unread"}:
            params: dict[str, str] = {
                "$top": str(limit),
                "$select": "id,subject,from,receivedDateTime,bodyPreview,isRead,webLink",
            }
            if action == "unread":
                params["$filter"] = "isRead eq false"
            elif query:
                escaped = query.replace("\\", "\\\\").replace('"', '\\"')
                params["$search"] = f'"{escaped}"'
            data = transport.request_json(acc, cred, "GET", "/me/messages", params=params)
            return [_msgraph_item(acc, m) for m in (data.get("value") or []) if isinstance(m, dict)]
        if action == "read":
            if not item_id:
                raise ValueError("mail read requires --id <message_id>")
            safe_id = safe_path_segment(item_id, "MS Graph message ID")
            data = transport.request_json(acc, cred, "GET", f"/me/messages/{safe_id}")
            return [_msgraph_item(acc, data)] if isinstance(data, dict) else []
    elif acc.provider == "gmail":
        prefix = gmail_api_prefix(acc)
        if action in {"search", "unread"}:
            q = "is:unread" if action == "unread" else query
            listed = transport.request_json(
                acc, cred, "GET", f"{prefix}/users/me/messages", params={"q": q, "maxResults": str(limit)}
            )
            items: list[WorkstationItem] = []
            for ref in (listed.get("messages") or [])[:limit]:
                if not isinstance(ref, dict) or not ref.get("id"):
                    continue
                ref_id = safe_path_segment(str(ref["id"]), "Gmail message ID")
                detail = transport.request_json(
                    acc, cred, "GET", f"{prefix}/users/me/messages/{ref_id}", params={"format": "metadata"}
                )
                if isinstance(detail, dict):
                    items.append(_gmail_item(acc, detail))
            return items
        if action == "read":
            if not item_id:
                raise ValueError("mail read requires --id <message_id>")
            safe_id = safe_path_segment(item_id, "Gmail message ID")
            detail = transport.request_json(acc, cred, "GET", f"{prefix}/users/me/messages/{safe_id}")
            return [_gmail_item(acc, detail)] if isinstance(detail, dict) else []
    elif acc.provider == "imap":
        return _run_imap(acc, cred, action, query, item_id, limit)
    else:
        raise ValueError(f"Unsupported mail provider: {acc.provider!r}")
    raise ValueError(f"Unsupported mail action {action!r} for provider {acc.provider!r}")
