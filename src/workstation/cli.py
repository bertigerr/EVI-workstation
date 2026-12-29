"""Unified CLI entrypoint for EVI Workstation (used directly and by EVI skills)."""
from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path

from workstation import DOMAINS, MODES, __version__
from workstation.config import ConfigError, WorkstationConfig, set_account_permissions
from workstation.http import JsonTransport
from workstation.providers import execute_domain, workstation_ping, workstation_status
from workstation.schema import WorkstationResponse


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="evi-workstation",
        description="Multi-account, self-hosted-ready corporate workstation CLI for EVI.",
    )
    parser.add_argument("--version", action="version", version=f"evi-workstation {__version__}")
    parser.add_argument("--config", type=Path, default=None, help="Path to workstation.toml")
    parser.add_argument("--root", type=Path, default=None, help="Workbench root directory")

    sub = parser.add_subparsers(dest="domain", required=True)

    p_ws = sub.add_parser("workstation", help="Inspect accounts, auth readiness, live connectivity, and providers")
    p_ws.add_argument("action", choices=("status", "accounts", "ping", "set-mode"), default="status", nargs="?")
    p_ws.add_argument("--account", default=None, help="Account ID for ping/set-mode, or 'all'")
    p_ws.add_argument("--mode", choices=sorted(MODES), default=None, help="Target mode for set-mode")
    p_ws.add_argument("--enabled", choices=("true", "false"), default=None, help="Enable or disable an account")
    p_ws.add_argument(
        "--allow-insecure-http",
        choices=("true", "false"),
        default=None,
        help="Optional allow_insecure_http flag for set-mode",
    )

    for dom in DOMAINS:
        p = sub.add_parser(dom, help=f"Run {dom} domain action")
        p.add_argument("action", help="Domain action (e.g. search, get, history, unread, repos, prs)")
        p.add_argument("--account", default=None, help="Account ID from workstation.toml, or 'all'")
        p.add_argument("--query", "-q", default="", help="Search query / JQL / CQL")
        p.add_argument(
            "--id", dest="item_id", default="", help="Item identifier (issue key, page ID, message ID, PR ID)"
        )
        p.add_argument("--channel", default="", help="Channel / room ID for chat history, search, or draft")
        p.add_argument("--to", default="", help="Recipient email address(es) for mail draft")
        p.add_argument("--subject", default="", help="Email subject for mail draft")
        p.add_argument("--title", default="", help="Page title for wiki draft")
        p.add_argument("--body", default="", help="Text body for draft actions (never auto-sent)")
        p.add_argument("--limit", type=int, default=20, help="Maximum combined results (default: 20)")
        if dom in {"tracker", "wiki", "code"}:
            p.add_argument("--offset", type=int, default=0, help="Page start for Jira, Confluence or Bitbucket")

    return parser


def run_cli(
    argv: Sequence[str] | None = None, *, transport: JsonTransport | None = None
) -> tuple[int, WorkstationResponse]:
    parser = build_parser()
    ns = parser.parse_args(argv)
    try:
        cfg = WorkstationConfig.load(root=ns.root, config_path=ns.config)
    except ConfigError as exc:
        resp = WorkstationResponse(ok=False, domain=str(ns.domain), action=str(ns.action), account="", error=str(exc))
        return 1, resp

    if ns.domain == "workstation":
        if ns.action == "set-mode":
            if not ns.account:
                resp = WorkstationResponse(
                    ok=False, domain="workstation", action="set-mode", account="", error="--account is required"
                )
                return 1, resp
            allow_http: bool | None = None
            if ns.allow_insecure_http is not None:
                allow_http = ns.allow_insecure_http == "true"
            enabled_flag: bool | None = None
            if ns.enabled is not None:
                enabled_flag = ns.enabled == "true"
            try:
                updated = set_account_permissions(
                    ns.root,
                    ns.account,
                    mode=ns.mode,
                    enabled=enabled_flag,
                    allow_insecure_http=allow_http,
                    config_path=ns.config,
                )
            except ConfigError as exc:
                resp = WorkstationResponse(
                    ok=False, domain="workstation", action="set-mode", account=str(ns.account), error=str(exc)
                )
                return 1, resp
            resp = WorkstationResponse(
                ok=True,
                domain="workstation",
                action="set-mode",
                account=str(updated["account"]),
                meta=updated,
            )
            return 0, resp
        if ns.action == "ping":
            resp = workstation_ping(cfg, account=ns.account, transport=transport)
        else:
            resp = workstation_status(cfg)
        return (0 if resp.ok else 1), resp

    limit = max(1, min(int(ns.limit), 100))
    resp = execute_domain(
        cfg,
        domain=ns.domain,
        action=ns.action,
        account=ns.account,
        query=ns.query,
        item_id=ns.item_id,
        channel=ns.channel,
        to=ns.to,
        subject=ns.subject,
        title=ns.title,
        body=ns.body,
        limit=limit,
        offset=getattr(ns, "offset", 0),
        transport=transport,
    )
    return (0 if resp.ok else 1), resp


def main(argv: Sequence[str] | None = None) -> int:
    code, resp = run_cli(argv)
    print(resp.to_json())
    return code


if __name__ == "__main__":
    raise SystemExit(main())
