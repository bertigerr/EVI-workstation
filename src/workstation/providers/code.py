"""Source code hosting adapters: GitLab, GitHub and Bitbucket Server/Data Center."""
from __future__ import annotations

from typing import Any

from workstation.config import AccountConfig, Credential
from workstation.http import JsonTransport, safe_numeric_id, safe_path_segment, safe_repo_slug
from workstation.schema import WorkstationItem, clean_snippet


def _gitlab_mr_item(acc: AccountConfig, row: dict[str, Any]) -> WorkstationItem:
    iid = str(row.get("iid", row.get("id", "")))
    state = str(row.get("state", ""))
    author = str((row.get("author") or {}).get("username", ""))
    ref = str((row.get("references") or {}).get("full", f"!{iid}"))
    return WorkstationItem(
        id=f"!{iid}",
        domain="code",
        account=acc.id,
        provider=acc.provider,
        title=str(row.get("title", "")),
        subtitle=ref,
        author=author,
        ts=str(row.get("updated_at", "")),
        url=str(row.get("web_url", "")),
        snippet=clean_snippet(str(row.get("description") or ""), acc.max_snippet_chars),
        badges=(state,) if state else (),
    )


def _github_pr_item(acc: AccountConfig, row: dict[str, Any]) -> WorkstationItem:
    num = str(row.get("number", ""))
    state = str(row.get("state", ""))
    author = str((row.get("user") or {}).get("login", ""))
    return WorkstationItem(
        id=f"#{num}",
        domain="code",
        account=acc.id,
        provider=acc.provider,
        title=str(row.get("title", "")),
        subtitle=f"PR #{num} · {state}" if state else f"PR #{num}",
        author=author,
        ts=str(row.get("updated_at", "")),
        url=str(row.get("html_url", "")),
        snippet=clean_snippet(str(row.get("body") or ""), acc.max_snippet_chars),
        badges=(state,) if state else (),
    )


def _bitbucket_item(acc: AccountConfig, row: dict[str, Any], *, pr: bool) -> WorkstationItem:
    if not isinstance(row, dict):
        raise ValueError("Invalid Bitbucket result")
    repo = (row.get("toRef") or {}).get("repository") if pr else row
    if not isinstance(repo, dict) or not repo.get("slug") or not (repo.get("project") or {}).get("key"):
        raise ValueError("Bitbucket result is missing a repository or project")
    if pr and not row.get("id"):
        raise ValueError("Bitbucket result is missing the pull request ID")
    slug = f"{repo['project']['key']}/{repo['slug']}"
    ref = f"{slug}#{row['id']}" if pr else slug
    links = (row.get("links") or {}).get("self") or []
    user = (row.get("author") or {}).get("user") or {}
    return WorkstationItem(
        id=ref,
        domain="code",
        account=acc.id,
        provider=acc.provider,
        title=str(row.get("title") or slug),
        subtitle=ref if pr else str(repo.get("name") or ""),
        author=str(user.get("displayName") or user.get("name") or ""),
        url=str(links[0].get("href", "")) if links else "",
        snippet=clean_snippet(str(row.get("description") or ""), acc.max_snippet_chars),
        badges=(str(row["state"]),) if pr and row.get("state") else (),
    )


def _bitbucket(
    acc: AccountConfig, cred: Credential, transport: JsonTransport,
    action: str, query: str, item_id: str, limit: int, offset: int,
) -> list[WorkstationItem]:
    api = "/rest/api/1.0"
    params = {"limit": str(limit), "start": str(offset)}
    if action == "repos":
        path = f"{api}/repos"
        if query:
            params["name"] = query
    elif action == "prs" and not item_id:
        path = f"{api}/dashboard/pull-requests"
        params.update(state="OPEN", role="REVIEWER")
    elif action in {"pr", "prs"}:
        slug, sep, number = item_id.partition("#")
        project, repo = safe_repo_slug(slug, "Bitbucket PROJECT/repo").split("/")
        path = f"{api}/projects/{project}/repos/{repo}/pull-requests"
        if action == "pr":
            pr_id = safe_numeric_id(number, "Bitbucket pull request ID")
            row = transport.request_json(acc, cred, "GET", f"{path}/{pr_id}")
            return [_bitbucket_item(acc, row, pr=True)]
        if sep:
            raise ValueError("Bitbucket prs expects --id PROJECT/repo")
        params["state"] = "OPEN"
    else:
        raise ValueError(f"Unsupported Bitbucket action {action!r}")
    data = transport.request_json(acc, cred, "GET", path, params=params)
    if not isinstance(data, dict) or not isinstance(data.get("values"), list):
        raise ValueError("Invalid Bitbucket page")
    return [_bitbucket_item(acc, row, pr=action != "repos") for row in data["values"][:limit]]


def run_code(
    acc: AccountConfig,
    cred: Credential,
    transport: JsonTransport,
    action: str,
    *,
    query: str = "",
    item_id: str = "",
    limit: int = 20,
    offset: int = 0,
) -> list[WorkstationItem]:
    if acc.provider == "bitbucket_dc":
        return _bitbucket(acc, cred, transport, action, query, item_id, limit, offset)
    if acc.provider == "gitlab":
        if action == "repos":
            rows = transport.request_json(
                acc,
                cred,
                "GET",
                "/api/v4/projects",
                params={"membership": "true", "search": query, "per_page": str(limit)},
            )
            return [
                WorkstationItem(
                    id=str(p.get("id", "")),
                    domain="code",
                    account=acc.id,
                    provider=acc.provider,
                    title=str(p.get("path_with_namespace", p.get("name", ""))),
                    subtitle=str(p.get("default_branch", "")),
                    ts=str(p.get("last_activity_at", "")),
                    url=str(p.get("web_url", "")),
                    snippet=clean_snippet(str(p.get("description") or ""), acc.max_snippet_chars),
                )
                for p in (rows if isinstance(rows, list) else [])
                if isinstance(p, dict)
            ]
        if action == "prs":
            params = {"state": "opened", "scope": "all", "per_page": str(limit)}
            if query:
                params["search"] = query
            rows = transport.request_json(acc, cred, "GET", "/api/v4/merge_requests", params=params)
            return [_gitlab_mr_item(acc, r) for r in (rows if isinstance(rows, list) else []) if isinstance(r, dict)]
        if action == "pr":
            if not item_id or "!" not in item_id:
                raise ValueError("gitlab pr requires --id <project_id>!<mr_iid>")
            proj, _, iid = item_id.partition("!")
            safe_proj = safe_path_segment(proj, "GitLab project ID")
            safe_iid = safe_numeric_id(iid, "GitLab MR IID")
            row = transport.request_json(acc, cred, "GET", f"/api/v4/projects/{safe_proj}/merge_requests/{safe_iid}")
            return [_gitlab_mr_item(acc, row)] if isinstance(row, dict) else []
    elif acc.provider == "github":
        if action == "repos":
            if query:
                data = transport.request_json(
                    acc, cred, "GET", "/search/repositories", params={"q": query, "per_page": str(limit)}
                )
                rows = data.get("items") or []
            else:
                rows = transport.request_json(
                    acc, cred, "GET", "/user/repos", params={"sort": "updated", "per_page": str(limit)}
                )
            return [
                WorkstationItem(
                    id=str(p.get("full_name", p.get("id", ""))),
                    domain="code",
                    account=acc.id,
                    provider=acc.provider,
                    title=str(p.get("full_name", "")),
                    subtitle=str(p.get("default_branch", "")),
                    ts=str(p.get("updated_at", "")),
                    url=str(p.get("html_url", "")),
                    snippet=clean_snippet(str(p.get("description") or ""), acc.max_snippet_chars),
                )
                for p in (rows if isinstance(rows, list) else [])
                if isinstance(p, dict)
            ]
        if action == "prs":
            q = f"is:pr is:open {query}".strip()
            data = transport.request_json(
                acc, cred, "GET", "/search/issues", params={"q": q, "per_page": str(limit)}
            )
            return [_github_pr_item(acc, r) for r in (data.get("items") or []) if isinstance(r, dict)]
        if action == "pr":
            if not item_id or "#" not in item_id:
                raise ValueError("github pr requires --id <owner>/<repo>#<number>")
            repo, _, num = item_id.partition("#")
            safe_repo = safe_repo_slug(repo, "GitHub repository")
            safe_num = safe_numeric_id(num, "GitHub PR number")
            row = transport.request_json(acc, cred, "GET", f"/repos/{safe_repo}/pulls/{safe_num}")
            return [_github_pr_item(acc, row)] if isinstance(row, dict) else []
    else:
        raise ValueError(f"Unsupported code provider: {acc.provider!r}")
    raise ValueError(f"Unsupported code action {action!r} for provider {acc.provider!r}")
