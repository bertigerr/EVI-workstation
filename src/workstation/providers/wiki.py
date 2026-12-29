"""Knowledge base / wiki adapters: Confluence DC/Server, Confluence Cloud, Notion."""
from __future__ import annotations

import re
from dataclasses import replace
from html.parser import HTMLParser
from typing import Any
from urllib.parse import quote, quote_plus, urlsplit

from workstation.config import AccountConfig, Credential
from workstation.http import JsonTransport, safe_path_segment
from workstation.providers._atlassian import (
    detail_budget,
    page_has_more,
    record_page,
    response_object,
    response_rows,
    text_page,
)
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
    base = acc.base_url.rstrip("/")
    if not webui:
        return base
    if webui.startswith(("https://", "http://")):
        return webui
    context = urlsplit(base).path
    if acc.provider == "confluence_cloud" and not context.lower().endswith("/wiki"):
        base += "/wiki"
        context += "/wiki"
    path = "/" + webui.lstrip("/")
    if context and path.lower().startswith(context.lower() + "/"):
        return base[:-len(context)] + path
    return base + path


class _StorageReader(HTMLParser):
    """Render Confluence storage XHTML as readable text without fetching embeds."""

    def __init__(self, acc: AccountConfig, page_id: str) -> None:
        super().__init__()
        self.acc = acc
        self.page_id = page_id
        self.parts: list[str] = []
        self.in_row = False
        self.literal = False
        self.macro = ""
        self.parameter = ""
        self.href = ""

    def _line(self) -> None:
        if self.parts and not self.parts[-1].endswith("\n"):
            self.parts.append("\n")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"p", "div", "ul", "ol", "table", "blockquote"} and not self.in_row:
            self._line()
        elif tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            self._line()
            self.parts.append("#" * int(tag[1]) + " ")
        elif tag == "li":
            self._line()
            self.parts.append("- ")
        elif tag == "br":
            self.parts.append("\n")
        elif tag == "tr":
            self._line()
            self.in_row = True
            self.parts.append("|")
        elif tag in {"th", "td"}:
            self.parts.append(" ")
        elif tag in {"ac:structured-macro", "ac:macro"}:
            self.macro = (dict(attrs).get("ac:name") or "").lower()
        elif tag == "ac:parameter":
            self.parameter = dict(attrs).get("ac:name") or ""
        elif tag in {"ac:plain-text-body", "pre"}:
            self._line()
            self.literal = True
            self.parts.append("```plantuml\n" if "plantuml" in self.macro else "```\n")
        elif tag == "a":
            self.href = dict(attrs).get("href") or ""
        elif tag in {"ri:attachment", "ri:page", "ri:url"}:
            fields = dict(attrs)
            label = fields.get("ri:filename") or fields.get("ri:content-title") or fields.get("ri:value")
            if label:
                self.parts.append(f"[{label}]")
                space = fields.get("ri:space-key")
                if tag == "ri:attachment":
                    path = f"/download/attachments/{self.page_id}/{quote(label, safe='')}"
                    self.parts.append(f" ({_confluence_web_url(self.acc, path)})")
                elif tag == "ri:page" and space:
                    path = f"/display/{quote(space, safe='')}/{quote_plus(label, safe='')}"
                    self.parts.append(f" ({_confluence_web_url(self.acc, path)})")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"td", "th"}:
            self.parts.append(" |")
        elif tag == "tr":
            self.in_row = False
            self._line()
        elif tag in {"ac:structured-macro", "ac:macro"}:
            self.macro = ""
        elif tag == "ac:parameter":
            self.parameter = ""
        elif tag in {"ac:plain-text-body", "pre"}:
            self.literal = False
            self._line()
            self.parts.append("```\n")
        elif tag == "a":
            if self.href.startswith(("https://", "http://", "/")):
                self.parts.append(f" ({_confluence_web_url(self.acc, self.href)})")
            self.href = ""
        elif tag in {"p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6"} and not self.in_row:
            self._line()

    def handle_data(self, data: str) -> None:
        if self.parameter == "language" and data.strip().lower() == "plantuml":
            self.macro = "plantuml"
        elif self.literal:
            self.parts.append(data)
        elif data.strip() or (self.parts and not self.parts[-1].endswith("\n") and not self.in_row):
            self.parts.append(re.sub(r"\s+", " ", data))

    def unknown_decl(self, data: str) -> None:
        # HTMLParser delivers <![CDATA[...]]> here, including PlantUML source.
        if data.startswith("CDATA["):
            self.parts.append(data[6:])


def _attachment(acc: AccountConfig, page_id: str, row: dict[str, Any]) -> dict[str, Any]:
    title = str(row.get("title") or "")
    download = str(response_object(row.get("_links") or {}, "attachment links").get("download") or "")
    # Never relay signed query strings or use a response URL as a transport target.
    if download.startswith(acc.base_url.rstrip("/") + "/"):
        download = download[len(acc.base_url.rstrip("/")):]
    if not download.startswith("/") or download.startswith("//") or "\\" in download:
        download = f"/download/attachments/{page_id}/{quote(title, safe='')}"
    path = quote(download.split("?", 1)[0].split("#", 1)[0], safe="/%")
    ext = response_object(row.get("extensions") or {}, "attachment extensions")
    metadata = response_object(row.get("metadata") or {}, "attachment metadata")
    return {
        "id": str(row.get("id", "")), "title": title,
        "media_type": ext.get("mediaType") or metadata.get("mediaType", ""),
        "size_bytes": ext.get("fileSize"), "url": _confluence_web_url(acc, path),
    }


def _attachments(
    acc: AccountConfig, page_id: str, data: dict[str, Any], offset: int, limit: int, budget: int,
    *, preview: bool = False,
) -> tuple[list[dict[str, Any]], int | None]:
    rows = [] if preview and "results" not in data else response_rows(data, "results")
    links = response_object(data.get("_links") or {}, "attachment page links")
    more = page_has_more(
        data, offset, len(rows), start_key="start", total_key="totalSize", has_next=bool(links.get("next")),
        preview=preview,
    )
    if not rows and more:
        return [], offset
    return record_page(
        (_attachment(acc, page_id, row) for row in rows),
        offset, limit, budget, more=more, preview=preview,
    )


def _confluence_item(acc: AccountConfig, row: dict[str, Any], *, preview: str | None = None) -> WorkstationItem:
    raw_content = row.get("content")
    content: dict[str, Any] = raw_content if isinstance(raw_content, dict) else row
    page_id = str(content.get("id", ""))
    title = str(content.get("title", row.get("title", page_id)))
    space = str(response_object(content.get("space") or {}, "Confluence space").get("key", ""))
    links = response_object(content.get("_links") or row.get("_links") or {}, "Confluence links")
    webui = str(links.get("webui", ""))
    url = _confluence_web_url(acc, webui)
    if preview is None:
        body = response_object(content.get("body") or {}, "Confluence body")
        storage = response_object(body.get("storage") or {}, "Confluence storage")
        preview = str(storage.get("value") or row.get("excerpt") or "")
    version = response_object(content.get("version") or {}, "Confluence version")
    author = str(response_object(version.get("by") or {}, "Confluence author").get("displayName", ""))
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
        snippet=clean_snippet(preview, acc.max_snippet_chars),
        badges=(space,) if space else (),
    )


def _confluence_read(
    acc: AccountConfig, cred: Credential, transport: JsonTransport, action: str, item_id: str, limit: int, offset: int,
) -> WorkstationItem:
    if not item_id:
        raise ValueError(f"wiki {action} requires --id <page_id>")
    safe_id = safe_path_segment(item_id, "Confluence page ID")
    path = f"{confluence_api_prefix(acc)}/content/{safe_id}"
    if action == "attachments":
        data = transport.request_json(
            acc, cred, "GET", f"{path}/child/attachment", params={"start": str(offset), "limit": str(limit)},
        )
        item = WorkstationItem(
            id=item_id, domain="wiki", account=acc.id, provider=acc.provider, title=f"Attachments on {item_id}",
            url=_confluence_web_url(acc, f"/pages/viewpageattachments.action?pageId={safe_id}"),
        )
        item, budget = detail_budget(item)
        rows, next_offset = _attachments(acc, safe_id, data, offset, limit, budget)
        return replace(item, extra={"attachments": rows, "offset": offset, "next_offset": next_offset})

    expand = "body.storage,version,space"
    if action == "get" and not offset:
        expand += ",children.attachment"
    data = transport.request_json(acc, cred, "GET", path, params={"expand": expand})
    body = response_object(response_object(data, "Confluence page").get("body") or {}, "Confluence body")
    storage = response_object(body.get("storage") or {}, "Confluence storage").get("value")
    if not isinstance(storage, str):
        raise ValueError("Confluence page has no readable storage body")
    if action == "storage":
        text = storage
    else:
        reader = _StorageReader(acc, safe_id)
        reader.feed(storage)
        reader.close()
        text = "".join(reader.parts).strip()
    item, budget = detail_budget(_confluence_item(acc, data, preview=text[:2000]))
    extra: dict[str, Any] = {
        "format": "storage" if action == "storage" else "text", "version": (data.get("version") or {}).get("number"),
    }
    attachments = response_object(data.get("children") or {}, "Confluence children").get("attachment")
    if isinstance(attachments, dict) and ("results" in attachments or "totalSize" in attachments):
        room = budget // 3 if attachments.get("results") else 0
        extra["attachments"], extra["attachments_next_offset"] = _attachments(
            acc, safe_id, attachments, 0, limit, room, preview=True,
        )
        budget -= room
    extra.update(text_page(text, offset, budget))
    return replace(item, extra=extra)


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
    offset: int = 0,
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
        if action == "search":
            prefix = confluence_api_prefix(acc)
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
            return [_confluence_item(acc, r) for r in response_rows(data, "results")]
        if action in {"get", "body", "storage", "attachments"}:
            return [_confluence_read(acc, cred, transport, action, item_id, limit, offset)]
    elif acc.provider == "notion":
        headers = {"Notion-Version": NOTION_VERSION}
        if action == "search":
            payload: dict[str, Any] = {"page_size": limit}
            if query:
                payload["query"] = query
            data = transport.request_json(
                acc, cred, "POST", "/v1/search", body=payload, extra_headers=headers, allow_read_post=True
            )
            return [_notion_item(acc, r) for r in response_rows(data, "results")]
        if action == "get":
            if not item_id:
                raise ValueError("notion get requires --id <page_id>")
            safe_id = safe_path_segment(item_id, "Notion page ID")
            data = transport.request_json(acc, cred, "GET", f"/v1/pages/{safe_id}", extra_headers=headers)
            return [_notion_item(acc, data)] if isinstance(data, dict) else []
    else:
        raise ValueError(f"Unsupported wiki provider: {acc.provider!r}")
    raise ValueError(f"Unsupported wiki action {action!r} for provider {acc.provider!r}")
