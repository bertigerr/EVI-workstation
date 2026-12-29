"""Issue tracker adapters: Jira Data Center/Server, Jira Cloud, GitLab Issues, GitHub Issues."""
from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

from workstation.config import AccountConfig, Credential
from workstation.http import JsonTransport, TransportError, safe_numeric_id, safe_path_segment, safe_repo_slug
from workstation.providers._atlassian import (
    detail_budget,
    page_has_more,
    record_page,
    response_object,
    response_rows,
    text_page,
)
from workstation.schema import WorkstationItem, clean_snippet


def _escape_jql_string(raw: str) -> str:
    return raw.replace("\\", "\\\\").replace('"', '\\"').replace("\r", " ").replace("\n", " ")


def _extract_adf_text(node: Any, *, max_chars: int | None = None) -> str:
    """Flatten Jira Cloud Atlassian Document Format (ADF) JSON into bounded plain text."""
    if isinstance(node, str):
        return node[:max_chars]
    if not isinstance(node, dict):
        return ""
    parts: list[str] = []
    used = 0
    stack: list[tuple[Any, int]] = [(node, 0)]
    while stack and (max_chars is None or used < max_chars):
        cur, depth = stack.pop()
        if depth > 24 or not isinstance(cur, dict):
            continue
        ntype = cur.get("type")
        if not isinstance(ntype, str):
            raise TransportError("Invalid Jira document node")
        if ntype in {"text", "mention", "emoji", "inlineCard"}:
            attrs = response_object(cur.get("attrs") or {}, "Jira document attributes")
            txt = cur.get("text") or attrs.get("text") or attrs.get("shortName") or attrs.get("url")
            if isinstance(txt, str) and txt:
                parts.append(txt)
                used += len(txt)
            continue
        if ntype == "hardBreak":
            parts.append("\n")
            used += 1
            continue
        if ntype in {"paragraph", "heading", "listItem", "codeBlock", "blockquote"} and parts:
            parts.append("\n")
            used += 1
        children = cur.get("content")
        if isinstance(children, list):
            for child in reversed(children):
                stack.append((child, depth + 1))
    return "".join(parts).strip()[:max_chars]


def _jira_item(acc: AccountConfig, issue: dict[str, Any]) -> WorkstationItem:
    key = response_object(issue, "Jira issue").get("key")
    if not isinstance(key, str) or not key:
        raise TransportError("Missing Jira issue key")
    fields = response_object(issue.get("fields", {}), "Jira fields")
    status = str(response_object(fields.get("status") or {}, "Jira status").get("name", ""))
    priority = str(response_object(fields.get("priority") or {}, "Jira priority").get("name", ""))
    assignee = str(response_object(fields.get("assignee") or {}, "Jira assignee").get("displayName", ""))
    updated = str(fields.get("updated", ""))
    desc_text = _extract_adf_text(fields.get("description"), max_chars=acc.max_snippet_chars + 1)
    badges = tuple(b for b in (status, priority) if b)
    return WorkstationItem(
        id=key,
        domain="tracker",
        account=acc.id,
        provider=acc.provider,
        title=str(fields.get("summary", key)),
        subtitle=f"{key} · {status}" if status else key,
        author=assignee,
        ts=updated,
        url=f"{acc.base_url}/browse/{key}" if key else acc.base_url,
        snippet=clean_snippet(desc_text, acc.max_snippet_chars),
        badges=badges,
    )


def _jira_search(
    acc: AccountConfig, cred: Credential, transport: JsonTransport, jql: str, limit: int
) -> list[WorkstationItem]:
    path = "/rest/api/3/search/jql" if acc.provider == "jira_cloud" else "/rest/api/2/search"
    data = transport.request_json(
        acc,
        cred,
        "GET",
        path,
        params={"jql": jql, "maxResults": str(limit), "fields": "summary,status,priority,assignee,updated,description"},
    )
    return [_jira_item(acc, row) for row in response_rows(data, "issues")]


def _comment(row: dict[str, Any]) -> dict[str, Any]:
    if not response_object(row, "Jira comment").get("id"):
        raise TransportError("Missing Jira comment ID")
    author = response_object(row.get("author") or {}, "Jira comment author")
    return {
        "id": str(row.get("id", "")), "author": author.get("displayName") or author.get("name", ""),
        "created": row.get("created", ""), "updated": row.get("updated", ""),
        "body": _extract_adf_text(row.get("body")),
    }


def _issue_links(acc: AccountConfig, fields: dict[str, Any], offset: int) -> Iterator[dict[str, Any]]:
    links = response_rows(fields, "issuelinks") if "issuelinks" in fields else []
    for index in range(offset, len(links)):
        link = links[index]
        direction = "inward" if link.get("inwardIssue") else "outward"
        issue = response_object(link.get(direction + "Issue"), "linked Jira issue")
        relation = response_object(link.get("type") or {}, "Jira link type")
        details = response_object(issue.get("fields") or {}, "linked Jira fields")
        status = response_object(details.get("status") or {}, "linked Jira status")
        key = str(issue.get("key", ""))
        yield {
            "key": key, "direction": direction, "relation": relation.get(direction) or relation.get("name", ""),
            "summary": details.get("summary", ""), "status": status.get("name", ""),
            "url": f"{acc.base_url}/browse/{safe_path_segment(key, 'linked Jira key')}" if key else "",
        }


def _custom_fields(issue: dict[str, Any], offset: int) -> Iterator[dict[str, Any]]:
    names = response_object(issue.get("names") or {}, "Jira field names")
    fields = issue.get("fields") or {}
    keys = sorted(k for k, v in fields.items() if re.fullmatch(r"customfield_[0-9]+", k) and v is not None)
    for index in range(offset, len(keys)):
        key = keys[index]
        value = fields[key]
        if isinstance(value, dict) and value.get("type") == "doc":
            value = _extract_adf_text(value)
        yield {"id": key, "name": names.get(key, key), "value": value}


def _comment_page(
    data: dict[str, Any], offset: int, limit: int, budget: int, *, preview: bool = False,
) -> tuple[list[dict[str, Any]], int | None]:
    comments = [] if preview and "comments" not in data else response_rows(data, "comments")
    more = page_has_more(data, offset, len(comments), start_key="startAt", total_key="total", preview=preview)
    page, next_offset = record_page(
        (_comment(row) for row in comments), offset, limit, budget, more=more, preview=preview,
    )
    # Embedded previews can omit older comments or contain only a total.
    if preview and (offset or (not comments and more)):
        next_offset = 0
    return page, next_offset


def _jira_get(
    acc: AccountConfig, cred: Credential, transport: JsonTransport, key: str, action: str, query: str,
    offset: int, limit: int,
) -> WorkstationItem:
    api_ver = "3" if acc.provider == "jira_cloud" else "2"
    safe_key = safe_path_segment(key, "Jira issue key")
    path = f"/rest/api/{api_ver}/issue/{safe_key}"
    if action == "comments":
        item, budget = detail_budget(_jira_item(acc, {"key": key}))
        if query:
            comment_id = safe_numeric_id(query, "Jira comment ID")
            row = _comment(transport.request_json(acc, cred, "GET", f"{path}/comment/{comment_id}"))
            body = row.pop("body")
            return replace(item, extra=text_page(body, offset, budget, **row))
        data = transport.request_json(
            acc, cred, "GET", f"{path}/comment", params={"startAt": str(offset), "maxResults": str(limit)},
        )
        comments, next_offset = _comment_page(data, offset, limit, budget)
        return replace(item, extra={"comments": comments, "offset": offset, "next_offset": next_offset})

    if action == "links":
        params = {"fields": "issuelinks"}
    elif action == "fields":
        if query and not re.fullmatch(r"customfield_[0-9]{1,20}", query):
            raise ValueError("Jira fields --query requires a customfield_<number> ID")
        params = {"fields": query or "*all,-comment,-worklog,-description,-attachment", "expand": "names"}
    else:
        params = {"fields": "*all,-worklog,-attachment", "expand": "names"}
    issue = transport.request_json(acc, cred, "GET", path, params=params)
    item, budget = detail_budget(_jira_item(acc, issue))
    fields = issue.get("fields") or {}
    if action == "links":
        links, next_offset = record_page(_issue_links(acc, fields, offset), offset, limit, budget)
        return replace(item, extra={"links": links, "offset": offset, "next_offset": next_offset})
    if action == "fields":
        if query:
            field = next((f for f in _custom_fields(issue, 0) if f["id"] == query), None)
            if field is None:
                raise ValueError("Custom field is empty or unavailable")
            value = field.pop("value")
            if not isinstance(value, str):
                value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            return replace(item, extra=text_page(value, offset, budget, **field))
        values, next_offset = record_page(_custom_fields(issue, offset), offset, limit, budget)
        return replace(item, extra={"fields": values, "offset": offset, "next_offset": next_offset})

    room = budget // 3
    embedded = response_object(fields.get("comment") or {}, "Jira comments")
    comments, more_comments = _comment_page(embedded, embedded.get("startAt", 0), limit, room, preview=True)
    links, more_links = record_page(_issue_links(acc, fields, 0), 0, limit, room, preview=True)
    values, more_fields = record_page(_custom_fields(issue, 0), 0, limit, room, preview=True)
    return replace(item, extra={
        "comments": comments, "comments_next_offset": more_comments,
        "links": links, "links_next_offset": more_links,
        "fields": values, "fields_next_offset": more_fields,
    })


def _gitlab_issue_item(acc: AccountConfig, row: dict[str, Any]) -> WorkstationItem:
    iid = str(row.get("iid", row.get("id", "")))
    state = str(row.get("state", ""))
    author = str((row.get("author") or {}).get("name", ""))
    labels = tuple(str(x) for x in (row.get("labels") or [])[:4])
    badges = (state, *labels) if state else labels
    return WorkstationItem(
        id=f"#{iid}",
        domain="tracker",
        account=acc.id,
        provider=acc.provider,
        title=str(row.get("title", "")),
        subtitle=str((row.get("references") or {}).get("full", f"#{iid}")),
        author=author,
        ts=str(row.get("updated_at", "")),
        url=str(row.get("web_url", "")),
        snippet=clean_snippet(str(row.get("description") or ""), acc.max_snippet_chars),
        badges=badges,
    )


def _github_issue_item(acc: AccountConfig, row: dict[str, Any]) -> WorkstationItem:
    num = str(row.get("number", ""))
    state = str(row.get("state", ""))
    author = str((row.get("user") or {}).get("login", ""))
    labels = tuple(str(lb.get("name", "")) for lb in (row.get("labels") or [])[:4] if isinstance(lb, dict))
    badges = (state, *labels) if state else labels
    return WorkstationItem(
        id=f"#{num}",
        domain="tracker",
        account=acc.id,
        provider=acc.provider,
        title=str(row.get("title", "")),
        subtitle=f"#{num} · {state}" if state else f"#{num}",
        author=author,
        ts=str(row.get("updated_at", "")),
        url=str(row.get("html_url", "")),
        snippet=clean_snippet(str(row.get("body") or ""), acc.max_snippet_chars),
        badges=badges,
    )


def run_tracker(
    acc: AccountConfig,
    cred: Credential,
    transport: JsonTransport,
    action: str,
    *,
    query: str = "",
    item_id: str = "",
    body: str = "",
    limit: int = 20,
    offset: int = 0,
) -> list[WorkstationItem]:
    if action == "draft-comment":
        acc.require_mode("draft")
        if not item_id or not body:
            raise ValueError("tracker draft-comment requires --id <ISSUE-KEY> and --body <text>")
        url = f"{acc.base_url}/browse/{item_id}" if acc.provider in {"jira_dc", "jira_cloud"} else acc.base_url
        return [
            WorkstationItem(
                id=f"draft:{item_id}",
                domain="tracker",
                account=acc.id,
                provider=acc.provider,
                title=f"Draft comment on {item_id}",
                subtitle="Preview only (not posted)",
                url=url,
                snippet=clean_snippet(body, acc.max_snippet_chars),
                badges=("draft", "needs_approval"),
                extra={"draft": True, "sent": False, "target_id": item_id, "proposed_body": body},
            )
        ]
    if acc.provider in {"jira_dc", "jira_cloud"}:
        if action == "search":
            clean_q = query.strip()
            if not clean_q:
                jql = "updated >= -30d ORDER BY updated DESC"
            elif any(tok in clean_q for tok in ("=", "~", "ORDER BY")):
                jql = clean_q
            else:
                jql = f'text ~ "{_escape_jql_string(clean_q)}"'
            return _jira_search(acc, cred, transport, jql, limit)
        if action == "my-open":
            jql = "assignee = currentUser() AND resolution = Unresolved ORDER BY updated DESC"
            return _jira_search(acc, cred, transport, jql, limit)
        if action in {"get", "comments", "links", "fields"}:
            if not item_id:
                raise ValueError(f"tracker {action} requires --id <ISSUE-KEY>")
            return [_jira_get(acc, cred, transport, item_id, action, query, offset, limit)]
    elif acc.provider == "gitlab_issues":
        if action in {"search", "my-open"}:
            params: dict[str, str] = {"per_page": str(limit), "state": "opened"}
            if action == "search" and query:
                params["search"] = query
            if action == "my-open":
                params["scope"] = "assigned_to_me"
            rows = transport.request_json(acc, cred, "GET", "/api/v4/issues", params=params)
            return [_gitlab_issue_item(acc, r) for r in (rows if isinstance(rows, list) else [])]
        if action == "get":
            if not item_id:
                raise ValueError("gitlab_issues get requires --id <project_id>:<iid>")
            proj, _, iid = item_id.partition(":")
            if not iid:
                raise ValueError("gitlab_issues get expects --id <project_id>:<iid>")
            safe_proj = safe_path_segment(proj, "GitLab project ID")
            safe_iid = safe_numeric_id(iid, "GitLab issue IID")
            row = transport.request_json(acc, cred, "GET", f"/api/v4/projects/{safe_proj}/issues/{safe_iid}")
            return [_gitlab_issue_item(acc, row)] if isinstance(row, dict) else []
    elif acc.provider == "github_issues":
        if action in {"search", "my-open"}:
            q = f"is:issue is:open {query}".strip() if action == "search" else "is:issue is:open assignee:@me"
            data = transport.request_json(
                acc, cred, "GET", "/search/issues", params={"q": q, "per_page": str(limit)}
            )
            return [_github_issue_item(acc, r) for r in (data.get("items") or []) if isinstance(r, dict)]
        if action == "get":
            if not item_id or "/" not in item_id:
                raise ValueError("github_issues get expects --id <owner>/<repo>#<number>")
            repo, _, num = item_id.partition("#")
            if not num:
                raise ValueError("github_issues get expects --id <owner>/<repo>#<number>")
            safe_repo = safe_repo_slug(repo, "GitHub repository")
            safe_num = safe_numeric_id(num, "GitHub issue number")
            row = transport.request_json(acc, cred, "GET", f"/repos/{safe_repo}/issues/{safe_num}")
            return [_github_issue_item(acc, row)] if isinstance(row, dict) else []
    else:
        raise ValueError(f"Unsupported tracker provider: {acc.provider!r}")
    raise ValueError(f"Unsupported tracker action {action!r} for provider {acc.provider!r}")
