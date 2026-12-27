"""Issue tracker adapters: Jira Data Center/Server, Jira Cloud, GitLab Issues, GitHub Issues."""
from __future__ import annotations

from typing import Any

from workstation.config import AccountConfig, Credential
from workstation.http import JsonTransport, safe_numeric_id, safe_path_segment, safe_repo_slug
from workstation.schema import WorkstationItem, clean_snippet


def _escape_jql_string(raw: str) -> str:
    return raw.replace("\\", "\\\\").replace('"', '\\"').replace("\r", " ").replace("\n", " ")


def _extract_adf_text(node: Any, *, max_chars: int = 4096) -> str:
    """Flatten Jira Cloud Atlassian Document Format (ADF) JSON into bounded plain text."""
    if isinstance(node, str):
        return node
    if not isinstance(node, dict):
        return ""
    parts: list[str] = []
    used = 0
    stack: list[tuple[Any, int]] = [(node, 0)]
    while stack and used < max_chars:
        cur, depth = stack.pop()
        if depth > 24 or not isinstance(cur, dict):
            continue
        ntype = cur.get("type")
        if ntype == "text":
            txt = cur.get("text")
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
    return "".join(parts).strip()


def _jira_item(acc: AccountConfig, issue: dict[str, Any]) -> WorkstationItem:
    key = str(issue.get("key", ""))
    fields = issue.get("fields") or {}
    status = str((fields.get("status") or {}).get("name", ""))
    priority = str((fields.get("priority") or {}).get("name", ""))
    assignee = str((fields.get("assignee") or {}).get("displayName", ""))
    updated = str(fields.get("updated", ""))
    desc_text = _extract_adf_text(fields.get("description"))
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
    return [_jira_item(acc, row) for row in (data.get("issues") or []) if isinstance(row, dict)]


def _jira_get(
    acc: AccountConfig, cred: Credential, transport: JsonTransport, key: str
) -> list[WorkstationItem]:
    api_ver = "3" if acc.provider == "jira_cloud" else "2"
    safe_key = safe_path_segment(key, "Jira issue key")
    data = transport.request_json(
        acc,
        cred,
        "GET",
        f"/rest/api/{api_ver}/issue/{safe_key}",
        params={"fields": "summary,status,priority,assignee,updated,description"},
    )
    return [_jira_item(acc, data)] if isinstance(data, dict) else []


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
        if action == "get":
            if not item_id:
                raise ValueError("tracker get requires --id <ISSUE-KEY>")
            return _jira_get(acc, cred, transport, item_id)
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
