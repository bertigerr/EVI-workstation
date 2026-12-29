"""Domain dispatch and multi-account fan-out for EVI Workstation."""
from __future__ import annotations

import imaplib
import ssl
import time
import urllib.parse
from typing import Any

from workstation.config import AccountConfig, ConfigError, Credential, WorkstationConfig
from workstation.http import JsonTransport, TransportError, UrllibTransport
from workstation.providers.chat import probe_telegram, run_chat
from workstation.providers.code import run_code
from workstation.providers.mail import gmail_api_prefix, run_mail
from workstation.providers.tracker import run_tracker
from workstation.providers.wiki import NOTION_VERSION, confluence_api_prefix, run_wiki
from workstation.schema import WorkstationItem, WorkstationResponse

PROVIDER_CATALOG: dict[str, tuple[str, ...]] = {
    "tracker": ("jira_dc", "jira_cloud", "gitlab_issues", "github_issues", "custom"),
    "wiki": ("confluence_dc", "confluence_cloud", "notion", "custom"),
    "chat": ("rocketchat", "slack", "telegram", "telegram_export", "custom"),
    "mail": ("msgraph", "gmail", "imap", "custom"),
    "code": ("gitlab", "github", "bitbucket_dc", "custom"),
}


def _safe_custom_path(raw: str) -> str:
    clean = raw.strip()
    if not clean or clean == "/":
        return ""
    if (
        "://" in clean
        or "\\" in clean
        or "?" in clean
        or "#" in clean
        or any(ord(ch) < 32 or ch.isspace() for ch in clean)
    ):
        raise ValueError(f"Invalid custom endpoint path: {raw!r}")
    parts = [p for p in clean.split("/") if p]
    if any(p in {".", ".."} for p in parts):
        raise ValueError(f"Path traversal not allowed in custom endpoint path: {raw!r}")
    return "/" + "/".join(urllib.parse.quote(p, safe="._:@-") for p in parts)


def _run_custom(
    acc: AccountConfig,
    cred: Credential,
    transport: JsonTransport,
    action: str,
    *,
    query: str = "",
    item_id: str = "",
    title: str = "",
    body: str = "",
    limit: int = 20,
) -> list[WorkstationItem]:
    path = _safe_custom_path(item_id)
    if action in {"draft", "post", "create"}:
        req_mode = "draft" if action == "draft" else "read_write"
        acc.require_mode(req_mode)
        payload: dict[str, Any] = {}
        if title:
            payload["title"] = title
        if body:
            payload["body"] = body
        data = transport.request_json(acc, cred, "POST", path, body=payload, required_mode=req_mode)
    else:
        params = {"q": query} if query else None
        data = transport.request_json(acc, cred, "GET", path, params=params)

    records: list[Any]
    if isinstance(data, list):
        records = data[:limit]
    elif isinstance(data, dict):
        for key in ("items", "results", "data", "values"):
            if isinstance(data.get(key), list):
                records = data[key][:limit]
                break
        else:
            records = [data]
    else:
        records = [{"value": data}]

    items: list[WorkstationItem] = []
    for idx, rec in enumerate(records):
        if isinstance(rec, dict):
            rid = str(rec.get("id") or rec.get("key") or rec.get("slug") or f"item-{idx + 1}")
            rtitle = str(rec.get("title") or rec.get("name") or rec.get("subject") or rid)
            rurl = str(rec.get("url") or rec.get("html_url") or rec.get("web_url") or "")
            raw_snip = str(rec.get("snippet") or rec.get("description") or rec.get("summary") or rec)
        else:
            rid = f"item-{idx + 1}"
            rtitle = acc.display_name
            rurl = ""
            raw_snip = str(rec)
        items.append(
            WorkstationItem(
                id=rid,
                domain=acc.domain,
                account=acc.id,
                provider="custom",
                title=rtitle[:200],
                subtitle=f"{acc.display_name} · custom",
                url=rurl if rurl.startswith("https://") else "",
                snippet=raw_snip[: acc.max_snippet_chars],
                badges=("custom",),
            )
        )
    return items


def _dispatch_one(
    acc: AccountConfig,
    cred: Credential,
    transport: JsonTransport,
    action: str,
    *,
    query: str = "",
    item_id: str = "",
    channel: str = "",
    to: str = "",
    subject: str = "",
    title: str = "",
    body: str = "",
    limit: int = 20,
    offset: int = 0,
) -> list[WorkstationItem]:
    if acc.provider == "custom":
        return _run_custom(
            acc, cred, transport, action, query=query, item_id=item_id, title=title, body=body, limit=limit
        )
    if acc.domain == "tracker":
        return run_tracker(
            acc, cred, transport, action, query=query, item_id=item_id, body=body, limit=limit, offset=offset
        )
    if acc.domain == "wiki":
        return run_wiki(
            acc, cred, transport, action, query=query, item_id=item_id, title=title, body=body,
            limit=limit, offset=offset,
        )
    if acc.domain == "chat":
        return run_chat(
            acc, cred, transport, action, channel=channel, query=query, body=body, item_id=item_id, limit=limit
        )
    if acc.domain == "mail":
        return run_mail(
            acc, cred, transport, action, query=query, item_id=item_id, to=to, subject=subject, body=body, limit=limit
        )
    if acc.domain == "code":
        return run_code(acc, cred, transport, action, query=query, item_id=item_id, limit=limit, offset=offset)
    raise ValueError(f"Unknown domain: {acc.domain!r}")


def execute_domain(
    cfg: WorkstationConfig,
    domain: str,
    action: str,
    *,
    account: str | None = None,
    query: str = "",
    item_id: str = "",
    channel: str = "",
    to: str = "",
    subject: str = "",
    title: str = "",
    body: str = "",
    limit: int = 20,
    offset: int = 0,
    transport: JsonTransport | None = None,
) -> WorkstationResponse:
    """Run a domain action across one account, default account, or all accounts ('all')."""
    tx: JsonTransport = transport or UrllibTransport()
    try:
        if offset < 0:
            raise ConfigError("Offset must be non-negative")
        targets = cfg.resolve_accounts(domain, account)
    except ConfigError as exc:
        return WorkstationResponse(ok=False, domain=domain, action=action, account=account or "", error=str(exc))

    all_items: list[WorkstationItem] = []
    errors: dict[str, str] = {}
    succeeded: list[str] = []
    for acc in targets:
        try:
            cred = cfg.load_credential(acc.auth_ref)
            items = _dispatch_one(
                acc,
                cred,
                tx,
                action,
                query=query,
                item_id=item_id,
                channel=channel,
                to=to,
                subject=subject,
                title=title,
                body=body,
                limit=limit,
                offset=offset,
            )
            all_items.extend(items)
            succeeded.append(acc.id)
        except imaplib.IMAP4.error:
            errors[acc.id] = "IMAP request failed"
        except (ConfigError, TransportError, ValueError, PermissionError, OSError) as exc:
            errors[acc.id] = str(exc)

    label = account if account else (targets[0].id if len(targets) == 1 else "all")
    meta: dict[str, Any] = {
        "accounts_queried": [a.id for a in targets],
        "accounts_succeeded": succeeded,
    }
    if errors:
        meta["account_errors"] = errors
        meta["accounts_failed"] = sorted(errors)
    if errors and not succeeded:
        joined = "; ".join(f"{k}: {v}" for k, v in errors.items())
        return WorkstationResponse(ok=False, domain=domain, action=action, account=label, meta=meta, error=joined)
    if errors:
        meta["partial"] = True

    truncated = len(all_items) > limit and len(targets) > 1
    out_items = all_items[:limit] if truncated else all_items
    return WorkstationResponse(
        ok=True,
        domain=domain,
        action=action,
        account=label,
        items=tuple(out_items),
        meta=meta,
        truncated=truncated,
    )


def workstation_status(cfg: WorkstationConfig) -> WorkstationResponse:
    """Return UI-ready overview of all configured accounts and credential readiness (no secrets)."""
    items: list[WorkstationItem] = []
    for acc in cfg.accounts.values():
        perm_issue = cfg.credential_permission_issue(acc.auth_ref)
        ready = (not perm_issue) and cfg.has_credential(acc.auth_ref)
        if not acc.enabled:
            status_badge = "disabled"
        elif ready:
            status_badge = "ready"
        else:
            status_badge = "insecure_creds" if perm_issue else "missing_creds"
        badges: tuple[str, ...] = (acc.provider, acc.mode, status_badge)
        if acc.default:
            badges = (*badges, "default")
        items.append(
            WorkstationItem(
                id=acc.id,
                domain=acc.domain,
                account=acc.id,
                provider=acc.provider,
                title=acc.display_name,
                subtitle=f"{acc.domain} · {acc.base_url}",
                url=acc.base_url if acc.base_url.startswith("https://") else "",
                badges=badges,
                extra={
                    "ready": ready and acc.enabled,
                    "enabled": acc.enabled,
                    "mode": acc.mode,
                    "default": acc.default,
                    "has_ca_bundle": bool(acc.ca_bundle),
                    "credential_issue": perm_issue,
                },
            )
        )
    return WorkstationResponse(
        ok=True,
        domain="workstation",
        action="status",
        account="all",
        items=tuple(items),
        meta={"supported_providers": {k: list(v) for k, v in PROVIDER_CATALOG.items()}},
    )


def _classify_ping_error(exc: Exception) -> str:
    if isinstance(exc, ConfigError):
        return "missing_creds"
    msg = str(exc).lower()
    if "certificate" in msg or "ssl" in msg or "tls" in msg:
        return "tls_error"
    if "http 401" in msg or "http 403" in msg or "unauthorized" in msg or "invalid_auth" in msg:
        return "auth_error"
    if "http " in msg:
        return "http_error"
    return "network_error"


def _probe_account(acc: AccountConfig, cred: Credential, transport: JsonTransport) -> str:
    """Execute a lightweight read-only identity/health check and return a safe identity string."""
    p = acc.provider

    def get(
        path: str, *, params: dict[str, str] | None = None, extra_headers: dict[str, str] | None = None
    ) -> dict[str, Any]:
        reply = transport.request_json(acc, cred, "GET", path, params=params, extra_headers=extra_headers)
        if not isinstance(reply, dict) or not reply:
            raise TransportError("Invalid identity response")
        # These APIs return their own structured authentication errors below.
        if p not in {"slack", "telegram"} and (reply.get("ok") is False or reply.get("error") or reply.get("errors")):
            raise TransportError("Provider rejected identity check")
        return reply

    if p in {"jira_dc", "jira_cloud"}:
        ver = "3" if p == "jira_cloud" else "2"
        data = get(f"/rest/api/{ver}/myself")
        return str(data.get("displayName") or data.get("emailAddress") or data.get("name") or "ok")
    if p in {"confluence_dc", "confluence_cloud"}:
        prefix = confluence_api_prefix(acc)
        data = get(f"{prefix}/user/current")
        return str(data.get("displayName") or data.get("username") or "ok")
    if p == "notion":
        data = get("/v1/users/me", extra_headers={"Notion-Version": NOTION_VERSION})
        return str(data.get("name") or data.get("id") or "ok")
    if p == "telegram_export":
        return probe_telegram(acc, cred)
    if p == "bitbucket_dc":
        data = get("/rest/api/1.0/dashboard/pull-requests", params={"limit": "1", "role": "REVIEWER"})
        if not isinstance(data.get("values"), list):
            raise TransportError("Invalid Bitbucket dashboard response")
        return acc.display_name
    if p == "rocketchat":
        data = get("/api/v1/me")
        return str(data.get("username") or data.get("name") or "ok")
    if p == "slack":
        data = get("/auth.test")
        if data.get("ok") is not True:
            raise TransportError(f"Slack auth.test failed: {data.get('error', 'unknown')}")
        return str(data.get("user") or data.get("team") or "ok")
    if p == "telegram":
        data = get(f"/bot{cred.token}/getMe")
        if data.get("ok") is not True:
            raise TransportError(f"Telegram getMe failed: {data.get('description', 'unknown')}")
        res = data.get("result")
        if not isinstance(res, dict) or not res:
            raise TransportError("Invalid Telegram identity response")
        return str(res.get("username") or res.get("first_name") or "ok")
    if p == "msgraph":
        data = get("/me", params={"$select": "displayName,mail,userPrincipalName"})
        return str(data.get("mail") or data.get("userPrincipalName") or data.get("displayName") or "ok")
    if p == "gmail":
        prefix = gmail_api_prefix(acc)
        data = get(f"{prefix}/users/me/profile")
        return str(data.get("emailAddress") or "ok")
    if p == "imap":
        parsed = urllib.parse.urlsplit(acc.base_url)
        if parsed.scheme != "imaps" or not parsed.hostname:
            raise TransportError(f"IMAP account {acc.id!r} requires imaps://<host>[:port]")
        ctx = ssl.create_default_context(cafile=acc.ca_bundle) if acc.ca_bundle else ssl.create_default_context()
        with imaplib.IMAP4_SSL(parsed.hostname, parsed.port or 993, ssl_context=ctx, timeout=acc.timeout_sec) as conn:
            conn.login(cred.username, cred.password)
            conn.noop()
        return cred.username
    if p in {"gitlab", "gitlab_issues"}:
        data = get("/api/v4/user")
        return str(data.get("username") or data.get("name") or "ok")
    if p in {"github", "github_issues"}:
        data = get("/user")
        return str(data.get("login") or data.get("name") or "ok")
    if p == "custom":
        health_path = _safe_custom_path(str(acc.extra.get("health_path", "")))
        data = transport.request_json(acc, cred, "GET", health_path)
        if isinstance(data, dict):
            if data.get("ok") is False:
                raise TransportError("Provider rejected health check")
            return str(data.get("user") or data.get("name") or data.get("status") or "ok")
        return "ok"
    raise ValueError(f"Unsupported provider for ping: {p!r}")


def workstation_ping(
    cfg: WorkstationConfig, *, account: str | None = None, transport: JsonTransport | None = None
) -> WorkstationResponse:
    """Live read-only connectivity and auth check across one or all enabled accounts."""
    tx: JsonTransport = transport or UrllibTransport()
    if account and account != "all":
        acc = cfg.accounts.get(account)
        if acc is None:
            return WorkstationResponse(
                ok=False, domain="workstation", action="ping", account=account, error=f"Unknown account {account!r}"
            )
        if not acc.enabled:
            return WorkstationResponse(
                ok=False, domain="workstation", action="ping", account=account, error=f"Account {account!r} is disabled"
            )
        targets = [acc]
    else:
        targets = [acc for acc in cfg.accounts.values() if acc.enabled]
        if not targets:
            return WorkstationResponse(
                ok=False, domain="workstation", action="ping", account="all",
                error="No enabled accounts to test", meta={"healthy": 0, "failed": 0, "total": 0},
            )

    items: list[WorkstationItem] = []
    healthy = 0
    failed = 0
    for acc in targets:
        started = time.monotonic()
        try:
            cred = cfg.load_credential(acc.auth_ref)
            identity = _probe_account(acc, cred, tx)
            latency_ms = int((time.monotonic() - started) * 1000)
            healthy += 1
            items.append(
                WorkstationItem(
                    id=acc.id,
                    domain=acc.domain,
                    account=acc.id,
                    provider=acc.provider,
                    title=acc.display_name,
                    subtitle=f"OK ({latency_ms}ms) · {identity}",
                    author=identity,
                    url=acc.base_url if acc.base_url.startswith("https://") else "",
                    badges=(acc.provider, "ok"),
                    extra={"ok": True, "latency_ms": latency_ms, "identity": identity, "status": "ok"},
                )
            )
        except (ConfigError, TransportError, ValueError, OSError, imaplib.IMAP4.error) as exc:
            latency_ms = int((time.monotonic() - started) * 1000)
            failed += 1
            is_imap_error = isinstance(exc, imaplib.IMAP4.error)
            err_kind = "imap_error" if is_imap_error else _classify_ping_error(exc)
            detail = "IMAP request failed" if is_imap_error else str(exc)
            items.append(
                WorkstationItem(
                    id=acc.id,
                    domain=acc.domain,
                    account=acc.id,
                    provider=acc.provider,
                    title=acc.display_name,
                    subtitle=f"{err_kind} ({latency_ms}ms)",
                    url=acc.base_url if acc.base_url.startswith("https://") else "",
                    snippet=detail,
                    badges=(acc.provider, err_kind),
                    extra={"ok": False, "latency_ms": latency_ms, "status": err_kind, "error": detail},
                )
            )

    return WorkstationResponse(
        ok=(failed == 0),
        domain="workstation",
        action="ping",
        account=account or "all",
        items=tuple(items),
        meta={"healthy": healthy, "failed": failed, "total": len(targets)},
        error=f"{failed} of {len(targets)} account(s) failed ping" if failed else None,
    )
