"""Knowledge base / wiki adapters: Confluence DC/Server, Confluence Cloud, Notion."""
from __future__ import annotations

import re
from typing import Any

from workstation.config import AccountConfig, Credential
from workstation.http import JsonTransport, safe_path_segment
from workstation.schema import WorkstationItem, clean_snippet

NOTION_VERSION = "2022-06-28"


def _escape_cql_string(raw: str) -> str:
    return raw.replace("\\", "\\\\").replace('"', '\\"').replace("\r", " ").replace("\n", " ")


def confluence_api_prefix(acc: AccountConfig) -> str:
    if acc.provider == "confluence_cloud":
        base = acc.base_url.rstrip("/")
        return "/rest/api" if base.lower().endswith("/wiki") else "/wiki/rest/api"
    return "/rest/api"


def _confluence_web_url(acc: AccountConfig, webui: str) -> str:
    if not webui.startswith("/"):
        return webui or acc.base_url
    if acc.provider != "confluence_cloud":
        return f"{acc.base_url}{webui}"
    base = acc.base_url.rstrip("/")
    has_wiki_base = base.lower().endswith("/wiki")
    has_wiki_path = webui.lower().startswith("/wiki/")
    if has_wiki_base:
        return f"{base[:-5]}{webui}" if has_wiki_path else f"{base}{webui}"
    return f"{base}{webui}" if has_wiki_path else f"{base}/wiki{webui}"


def _confluence_item(acc: AccountConfig, row: dict[str, Any]) -> WorkstationItem:
    raw_content = row.get("content")
    content: dict[str, Any] = raw_content if isinstance(raw_content, dict) else row
    page_id = str(content.get("id", ""))
    title = str(content.get("title", row.get("title", page_id)))
    space = str((content.get("space") or {}).get("key", ""))
    links = content.get("_links") or row.get("_links") or {}
    webui = str(links.get("webui", ""))
    url = _confluence_web_url(acc, webui)
    body_html = str((((content.get("body") or {}).get("storage") or {}).get("value")) or row.get("excerpt") or "")
    version = content.get("version") or {}
    author = str((version.get("by") or {}).get("displayName", ""))
    ts = str(version.get("when", row.get("lastModified", "")))
    return WorkstationItem(
        id=page_id,
        domain="wiki",
        account=acc.id,
        provider=acc.provider,
        title=title,
        subtitle=f"Space: {space}" if space else "",
        author=author,
        ts=ts,
        url=url,
        snippet=clean_snippet(body_html, acc.max_snippet_chars),
        badges=(space,) if space else (),
    )


def _notion_title(page: dict[str, Any]) -> str:
    props = page.get("properties") or {}
    if isinstance(props, dict):
        for prop in props.values():
            if isinstance(prop, dict) and prop.get("type") == "title":
                parts = [str(t.get("plain_text", "")) for t in (prop.get("title") or []) if isinstance(t, dict)]
                joined = "".join(parts).strip()
                if joined:
                    return joined
    if isinstance(page.get("title"), list):
        parts = [str(t.get("plain_text", "")) for t in page["title"] if isinstance(t, dict)]
        if joined := "".join(parts).strip():
            return joined
    return str(page.get("id", "Untitled"))


def _notion_item(acc: AccountConfig, row: dict[str, Any]) -> WorkstationItem:
    obj_type = str(row.get("object", "page"))
    return WorkstationItem(
        id=str(row.get("id", "")),
        domain="wiki",
        account=acc.id,
        provider=acc.provider,
        title=_notion_title(row),
        subtitle=obj_type,
        ts=str(row.get("last_edited_time", "")),
        url=str(row.get("url", "")),
        snippet="",
        badges=(obj_type,),
    )


def run_wiki(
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
    if action == "draft":
        acc.require_mode("draft")
        if not title or not body:
            raise ValueError("wiki draft requires --title <text> and --body <text>")
        return [
            WorkstationItem(
                id=f"draft:{item_id or 'new'}",
                domain="wiki",
                account=acc.id,
                provider=acc.provider,
                title=title,
                subtitle="Draft preview (not published)",
                url=acc.base_url,
                snippet=clean_snippet(body, acc.max_snippet_chars),
                badges=("draft", "needs_approval"),
                extra={"draft": True, "sent": False, "parent_id": item_id, "title": title, "proposed_body": body},
            )
        ]
    if acc.provider in {"confluence_dc", "confluence_cloud"}:
        prefix = confluence_api_prefix(acc)
        if action == "search":
            is_cql = bool(
                re.search(
                    r"\b(?:type|space|title|text|label|creator|contributor|ancestor|parent|id)\s*(?:=|!=|~|!~|\bin\b)",
                    query,
                    re.IGNORECASE,
                )
            )
            cql = query if is_cql else f'type = page AND text ~ "{_escape_cql_string(query)}"'
            data = transport.request_json(
                acc, cred, "GET", f"{prefix}/search", params={"cql": cql, "limit": str(limit)}
            )
            return [_confluence_item(acc, r) for r in (data.get("results") or []) if isinstance(r, dict)]
        if action == "get":
            if not item_id:
                raise ValueError("wiki get requires --id <page_id>")
            safe_id = safe_path_segment(item_id, "Confluence page ID")
            data = transport.request_json(
                acc, cred, "GET", f"{prefix}/content/{safe_id}", params={"expand": "body.storage,version,space"}
            )
            return [_confluence_item(acc, data)] if isinstance(data, dict) else []
    elif acc.provider == "notion":
        headers = {"Notion-Version": NOTION_VERSION}
        if action == "search":
            payload: dict[str, Any] = {"page_size": limit}
            if query:
                payload["query"] = query
            data = transport.request_json(
                acc, cred, "POST", "/v1/search", body=payload, extra_headers=headers, allow_read_post=True
            )
            return [_notion_item(acc, r) for r in (data.get("results") or []) if isinstance(r, dict)]
        if action == "get":
            if not item_id:
                raise ValueError("notion get requires --id <page_id>")
            safe_id = safe_path_segment(item_id, "Notion page ID")
            data = transport.request_json(acc, cred, "GET", f"/v1/pages/{safe_id}", extra_headers=headers)
            return [_notion_item(acc, data)] if isinstance(data, dict) else []
    else:
        raise ValueError(f"Unsupported wiki provider: {acc.provider!r}")
    raise ValueError(f"Unsupported wiki action {action!r} for provider {acc.provider!r}")
