from __future__ import annotations

import imaplib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from workstation import SCHEMA_VERSION
from workstation.cli import run_cli
from workstation.config import AccountConfig, ConfigError, Credential, PermissionModeError, WorkstationConfig
from workstation.http import TransportError, UrllibTransport, build_auth_headers, build_url
from workstation.providers import execute_domain, workstation_status


class FakeTransport:
    def __init__(self, responses: dict[tuple[str, str, str], Any]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, str, str, dict[str, str] | None, dict[str, Any] | None]] = []

    def request_json(
        self,
        account: AccountConfig,
        cred: Credential,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
        allow_read_post: bool = False,
        required_mode: str = "read_write",
    ) -> Any:
        if method.upper() not in {"GET", "HEAD"} and not (method.upper() == "POST" and allow_read_post):
            account.require_mode(required_mode)
        self.calls.append((account.id, method, path, params, body))
        key = (account.id, method, path)
        if key not in self.responses:
            raise TransportError(f"Unmocked call: {key}")
        val = self.responses[key]
        if isinstance(val, Exception):
            raise val
        return val


def _seed_workspace(tmp_path: Path) -> Path:
    cfg = tmp_path / "workstation.toml"
    cfg.write_text(
        """
[accounts.corp_jira]
domain = "tracker"
provider = "jira_dc"
label = "Corp Jira"
base_url = "https://jira.corp.internal"
auth_ref = "corp_jira"
default = true

[accounts.corp_confluence]
domain = "wiki"
provider = "confluence_dc"
label = "Corp Wiki"
base_url = "https://wiki.corp.internal"
auth_ref = "corp_confluence"
default = true

[accounts.team_notion]
domain = "wiki"
provider = "notion"
label = "Team Notion"
base_url = "https://api.notion.com"
auth_ref = "team_notion"

[accounts.corp_rc]
domain = "chat"
provider = "rocketchat"
base_url = "https://chat.corp.internal"
auth_ref = "corp_rc"
default = true

[accounts.partner_slack]
domain = "chat"
provider = "slack"
base_url = "https://slack.com/api"
auth_ref = "partner_slack"

[accounts.corp_outlook]
domain = "mail"
provider = "msgraph"
base_url = "https://graph.microsoft.com/v1.0"
auth_ref = "corp_outlook"
default = true

[accounts.corp_gitlab]
domain = "code"
provider = "gitlab"
base_url = "https://gitlab.corp.internal"
auth_ref = "corp_gitlab"
default = true
""".strip()
        + "\n",
        encoding="utf-8",
    )
    creds = tmp_path / ".creds"
    creds.mkdir(mode=0o700)
    (creds / "corp_jira.json").write_text(json.dumps({"type": "bearer", "token": "secret-jira"}))
    (creds / "corp_confluence.json").write_text(json.dumps({"type": "bearer", "token": "secret-conf"}))
    (creds / "team_notion.json").write_text(json.dumps({"type": "bearer", "token": "secret-notion"}))
    (creds / "corp_rc.json").write_text(json.dumps({"type": "rocketchat", "user_id": "u1", "token": "secret-rc"}))
    (creds / "partner_slack.json").write_text(json.dumps({"type": "bearer", "token": "secret-slack"}))
    (creds / "corp_outlook.json").write_text(json.dumps({"type": "bearer", "token": "secret-outlook"}))
    (creds / "corp_gitlab.json").write_text(
        json.dumps({"type": "header", "header": "PRIVATE-TOKEN", "token": "secret-gl"})
    )
    for cred_file in creds.glob("*.json"):
        cred_file.chmod(0o600)
    return tmp_path


def test_credential_repr_and_security_guards(tmp_path: Path) -> None:
    cred = Credential(type="bearer", token="super-secret-value")
    assert "super-secret-value" not in repr(cred)

    acc = AccountConfig(
        id="local", domain="tracker", provider="jira_dc", base_url="http://jira.internal", auth_ref="local"
    )
    with pytest.raises(TransportError, match="insecure http://"):
        build_url(acc, "/rest/api/2/search")

    secure_acc = AccountConfig(
        id="corp", domain="tracker", provider="jira_dc", base_url="https://jira.internal", auth_ref="corp"
    )
    with pytest.raises(PermissionModeError, match="read_only"):
        UrllibTransport().request_json(secure_acc, cred, "POST", "/rest/api/2/issue", body={"a": 1})

    rc_headers = build_auth_headers(Credential(type="rocketchat", user_id="u42", token="tok"))
    assert rc_headers == {"X-Auth-Token": "tok", "X-User-Id": "u42"}

    cfg = WorkstationConfig.load(root=tmp_path)
    with pytest.raises(ConfigError):
        cfg.cred_path("../escape")


def test_imap_failure_keeps_empty_success_and_structured_ping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _seed_workspace(tmp_path)
    with (root / "workstation.toml").open("a") as f:
        f.write('[accounts.inbox]\ndomain="mail"\nprovider="imap"\nbase_url="imaps://mail.example.org"\n')
    cred = root / ".creds/inbox.json"
    cred.write_text(json.dumps({"type": "basic", "username": "demo", "password": "test-only"}))
    cred.chmod(0o600)
    calls = []

    def offline(*args: object, **kwargs: object) -> None:
        calls.append(True)
        raise imaplib.IMAP4.error("private server detail")

    monkeypatch.setattr(imaplib, "IMAP4_SSL", offline)
    prefix = ["--root", str(root)]
    code, invalid = run_cli([*prefix, "mail", "typo", "--account", "inbox"])
    assert code == 1 and not invalid.ok and not calls
    tx = FakeTransport({("corp_outlook", "GET", "/me/messages"): {"value": []}})
    code, result = run_cli([*prefix, "mail", "unread", "--account", "all"], transport=tx)
    assert code == 0 and result.ok and not result.items
    assert result.meta["partial"] and result.meta["accounts_succeeded"] == ["corp_outlook"]
    assert result.meta["accounts_failed"] == ["inbox"]
    code, ping = run_cli([*prefix, "workstation", "ping", "--account", "inbox"])
    assert code == 1 and ping.items[0].extra["status"] == "imap_error"
    assert "private server detail" not in ping.to_json() + result.to_json()


def test_json_budget_includes_utf8_and_large_errors() -> None:
    from workstation.schema import WorkstationItem, WorkstationResponse

    item = WorkstationItem("1", "mail", "inbox", "imap", "€" * 6000)
    success = WorkstationResponse(True, "mail", "unread", "inbox", (item,))
    failure = WorkstationResponse(False, "mail", "unread", "inbox", error="x" * 17000)
    partial = WorkstationResponse(True, "mail", "unread", "all", meta={"partial": True, "detail": "x" * 17000})
    for response in (success, failure, partial):
        encoded = response.to_json().encode("utf-8")
        assert len(encoded) <= 15500
        payload = json.loads(encoded)
        assert payload["ok"] == response.ok and payload["truncated"]
        assert payload["count"] == len(payload["items"]) == 0
    assert json.loads(partial.to_json())["meta"]["partial"]


def test_multi_account_wiki_fanout_and_partial_error(tmp_path: Path) -> None:
    root = _seed_workspace(tmp_path)
    cfg = WorkstationConfig.load(root=root)
    tx = FakeTransport(
        {
            ("corp_confluence", "GET", "/rest/api/search"): {
                "results": [
                    {
                        "content": {
                            "id": "101",
                            "title": "VPN Setup",
                            "space": {"key": "INFRA"},
                            "_links": {"webui": "/display/INFRA/VPN"},
                        },
                        "excerpt": "<p>Use corporate CA</p>",
                    }
                ]
            },
            ("team_notion", "POST", "/v1/search"): {
                "results": [
                    {
                        "object": "page",
                        "id": "n-1",
                        "url": "https://notion.so/n-1",
                        "last_edited_time": "2026-12-01T10:00:00Z",
                        "properties": {"Name": {"type": "title", "title": [{"plain_text": "Team Roadmap"}]}},
                    }
                ]
            },
        }
    )

    resp = execute_domain(cfg, "wiki", "search", account="all", query="VPN", transport=tx)
    assert resp.ok is True
    assert resp.schema == SCHEMA_VERSION
    assert len(resp.items) == 2
    assert {i.provider for i in resp.items} == {"confluence_dc", "notion"}
    assert resp.items[0].url == "https://wiki.corp.internal/display/INFRA/VPN"
    assert resp.items[0].snippet == "Use corporate CA"
    assert resp.items[1].title == "Team Roadmap"

    # Partial failure: one wiki unreachable still returns items from the healthy wiki + account_errors metadata
    tx_partial = FakeTransport(
        {
            ("corp_confluence", "GET", "/rest/api/search"): TransportError("VPN timeout"),
            ("team_notion", "POST", "/v1/search"): tx.responses[("team_notion", "POST", "/v1/search")],
        }
    )
    partial = execute_domain(cfg, "wiki", "search", account="all", query="VPN", transport=tx_partial)
    assert partial.ok is True
    assert len(partial.items) == 1
    assert "corp_confluence" in partial.meta["account_errors"]

    # A provider error inside a successful HTTP response must not look like an empty search.
    tx_partial.responses[("corp_confluence", "GET", "/rest/api/search")] = {"message": "private error"}
    partial = execute_domain(cfg, "wiki", "search", account="all", query="VPN", transport=tx_partial)
    assert partial.ok and partial.meta["partial"]
    assert partial.meta["accounts_succeeded"] == ["team_notion"]
    assert partial.items[0].title == "Team Roadmap"
    assert "private error" not in partial.to_json()


def test_all_five_domains_normalized_envelope(tmp_path: Path) -> None:
    root = _seed_workspace(tmp_path)
    tx = FakeTransport(
        {
            ("corp_jira", "GET", "/rest/api/2/issue/ENG-42"): {
                "key": "ENG-42",
                "fields": {
                    "summary": "Add corp CA bundle",
                    "status": {"name": "In Progress"},
                    "priority": {"name": "High"},
                    "assignee": {"displayName": "Alice"},
                    "updated": "2026-12-18T00:00:00Z",
                    "description": "Support self-signed corporate CA",
                },
            },
            ("corp_rc", "GET", "/api/v1/channels.history"): {
                "messages": [{"_id": "m1", "rid": "room1", "msg": "Deploy green", "u": {"username": "bob"}, "ts": "t1"}]
            },
            ("partner_slack", "GET", "/conversations.history"): {
                "messages": [{"ts": "1700.1", "user": "U1", "text": "Synced with partner"}]
            },
            ("corp_outlook", "GET", "/me/messages"): {
                "value": [
                    {
                        "id": "mail-1",
                        "subject": "Q4 Review",
                        "from": {"emailAddress": {"address": "boss@corp.internal"}},
                        "receivedDateTime": "2026-12-18T08:00:00Z",
                        "bodyPreview": "Please review metrics",
                        "isRead": False,
                        "webLink": "https://outlook.office.com/mail/1",
                    }
                ]
            },
            ("corp_gitlab", "GET", "/api/v4/merge_requests"): [
                {
                    "iid": 17,
                    "title": "Fix SSO callback",
                    "state": "opened",
                    "author": {"username": "dev1"},
                    "web_url": "https://gitlab.corp.internal/org/app/-/merge_requests/17",
                    "description": "Handles corporate proxy header",
                    "updated_at": "2026-12-18T07:00:00Z",
                }
            ],
        }
    )

    code, r_jira = run_cli(["--root", str(root), "tracker", "get", "--id", "ENG-42"], transport=tx)
    assert code == 0 and r_jira.items[0].id == "ENG-42" and r_jira.items[0].badges == ("In Progress", "High")

    code, r_rc = run_cli(["--root", str(root), "chat", "history", "--channel", "room1"], transport=tx)
    assert code == 0 and r_rc.items[0].provider == "rocketchat" and r_rc.items[0].author == "bob"

    code, r_slack = run_cli(
        ["--root", str(root), "chat", "history", "--account", "partner_slack", "--channel", "C123"], transport=tx
    )
    assert code == 0 and r_slack.items[0].provider == "slack"

    code, r_mail = run_cli(["--root", str(root), "mail", "unread"], transport=tx)
    assert code == 0 and r_mail.items[0].title == "Q4 Review" and "unread" in r_mail.items[0].badges

    code, r_code = run_cli(["--root", str(root), "code", "prs"], transport=tx)
    assert code == 0 and r_code.items[0].id == "!17" and r_code.items[0].provider == "gitlab"


def test_workstation_status_and_skill_subprocess(tmp_path: Path) -> None:
    root = _seed_workspace(tmp_path)
    (root / ".creds" / "team_notion.json").unlink()  # simulate missing cred
    cfg = WorkstationConfig.load(root=root)
    status = workstation_status(cfg)
    assert status.ok is True
    by_id = {item.id: item for item in status.items}
    assert by_id["corp_jira"].extra["ready"] is True
    assert by_id["team_notion"].extra["ready"] is False
    assert "secret-jira" not in status.to_json()

    # Verify the native EVI skill entrypoint works via subprocess with zero external deps
    repo_root = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [sys.executable, "-I", str(repo_root / "skills" / "workstation" / "scripts" / "run.py"), "status"],
        cwd=repo_root,
        env={"EVI_WORKSTATION_ROOT": str(root)},
        capture_output=True,
        text=True,
        check=True,
    )
    parsed = json.loads(proc.stdout)
    assert parsed["schema"] == SCHEMA_VERSION
    assert parsed["ok"] is True
    assert parsed["count"] == 7


def test_workstation_ping_classifies_ok_tls_auth_and_missing_creds(tmp_path: Path) -> None:
    root = _seed_workspace(tmp_path)
    (root / ".creds" / "team_notion.json").unlink()
    tx = FakeTransport(
        {
            ("corp_jira", "GET", "/rest/api/2/myself"): {"displayName": "Alice"},
            ("corp_confluence", "GET", "/rest/api/user/current"): TransportError(
                "Network error talking to corp_confluence: [SSL: CERTIFICATE_VERIFY_FAILED]"
            ),
            ("corp_rc", "GET", "/api/v1/me"): {"username": "alice_rc"},
            ("partner_slack", "GET", "/auth.test"): {"ok": False, "error": "invalid_auth"},
            ("corp_outlook", "GET", "/me"): TransportError("HTTP 401 from corp_outlook: Expired token"),
            ("corp_gitlab", "GET", "/api/v4/user"): {"username": "alice_gl"},
        }
    )

    code, resp = run_cli(["--root", str(root), "workstation", "ping", "--account", "all"], transport=tx)
    assert code == 1
    assert resp.ok is False
    assert resp.meta == {"healthy": 3, "failed": 4, "total": 7}

    by_id = {item.id: item for item in resp.items}
    assert by_id["corp_jira"].extra["status"] == "ok"
    assert by_id["corp_jira"].author == "Alice"
    assert by_id["corp_rc"].extra["status"] == "ok"
    assert by_id["corp_gitlab"].extra["status"] == "ok"
    assert by_id["corp_confluence"].extra["status"] == "tls_error"
    assert by_id["partner_slack"].extra["status"] == "auth_error"
    assert by_id["corp_outlook"].extra["status"] == "auth_error"
    assert by_id["team_notion"].extra["status"] == "missing_creds"

    # Single healthy account returns exit code 0
    code_one, resp_one = run_cli(["--root", str(root), "workstation", "ping", "--account", "corp_jira"], transport=tx)
    assert code_one == 0
    assert resp_one.ok is True
    assert resp_one.meta == {"healthy": 1, "failed": 0, "total": 1}


def test_draft_mode_guards_and_safe_draft_creation(tmp_path: Path) -> None:
    root = _seed_workspace(tmp_path)
    # All seeded accounts default to read_only -> draft must be blocked
    tx = FakeTransport({})
    code_ro, resp_ro = run_cli(
        ["--root", str(root), "mail", "draft", "--to", "a@b.com", "--subject", "Hi", "--body", "Test"], transport=tx
    )
    assert code_ro == 1
    assert resp_ro.ok is False
    assert resp_ro.error and "read_only" in resp_ro.error

    # Enable draft mode on Outlook, Gmail, Jira, Rocket.Chat, Confluence
    (root / "workstation.toml").write_text(
        """
[accounts.corp_outlook]
domain = "mail"
provider = "msgraph"
base_url = "https://graph.microsoft.com/v1.0"
auth_ref = "corp_outlook"
mode = "draft"
default = true

[accounts.personal_gmail]
domain = "mail"
provider = "gmail"
base_url = "https://gmail.googleapis.com"
auth_ref = "corp_outlook"
mode = "draft"

[accounts.corp_jira]
domain = "tracker"
provider = "jira_dc"
base_url = "https://jira.corp.internal"
auth_ref = "corp_jira"
mode = "draft"
default = true

[accounts.corp_rc]
domain = "chat"
provider = "rocketchat"
base_url = "https://chat.corp.internal"
auth_ref = "corp_rc"
mode = "draft"
default = true

[accounts.corp_confluence]
domain = "wiki"
provider = "confluence_dc"
base_url = "https://wiki.corp.internal"
auth_ref = "corp_confluence"
mode = "draft"
default = true
""".strip()
        + "\n",
        encoding="utf-8",
    )

    tx_draft = FakeTransport(
        {
            ("corp_outlook", "POST", "/me/messages"): {
                "id": "draft-ms-1",
                "subject": "Weekly Sync",
                "webLink": "https://outlook.office.com/mail/drafts/1",
            },
            ("personal_gmail", "POST", "/gmail/v1/users/me/drafts"): {"id": "draft-gm-1"},
        }
    )

    code, r_ms = run_cli(
        [
            "--root",
            str(root),
            "mail",
            "draft",
            "--to",
            "team@corp.internal",
            "--subject",
            "Weekly Sync",
            "--body",
            "Notes",
        ],
        transport=tx_draft,
    )
    assert code == 0 and r_ms.items[0].id == "draft-ms-1"
    assert r_ms.items[0].extra["draft"] is True and r_ms.items[0].extra["sent"] is False

    code, r_gm = run_cli(
        [
            "--root",
            str(root),
            "mail",
            "draft",
            "--account",
            "personal_gmail",
            "--to",
            "friend@example.com",
            "--subject",
            "Hello",
            "--body",
            "Draft body",
        ],
        transport=tx_draft,
    )
    assert code == 0 and r_gm.items[0].id == "draft-gm-1"
    assert r_gm.items[0].extra["sent"] is False

    code, r_tr = run_cli(
        ["--root", str(root), "tracker", "draft-comment", "--id", "ENG-42", "--body", "Looks good"],
        transport=tx_draft,
    )
    assert code == 0 and "needs_approval" in r_tr.items[0].badges and r_tr.items[0].extra["sent"] is False

    code, r_ch = run_cli(
        ["--root", str(root), "chat", "draft", "--channel", "general", "--body", "Release ready"],
        transport=tx_draft,
    )
    assert code == 0 and "needs_approval" in r_ch.items[0].badges and r_ch.items[0].extra["sent"] is False

    code, r_wk = run_cli(
        ["--root", str(root), "wiki", "draft", "--title", "Runbook", "--body", "Step 1"],
        transport=tx_draft,
    )
    assert code == 0 and r_wk.items[0].title == "Runbook" and r_wk.items[0].extra["sent"] is False

    # Draft mode still blocks arbitrary read_write mutations
    cfg = WorkstationConfig.load(root=root)
    with pytest.raises(PermissionModeError, match="read_write"):
        UrllibTransport().request_json(
            cfg.accounts["corp_outlook"],
            Credential(type="bearer", token="t"),
            "POST",
            "/me/sendMail",
            body={},
        )


def test_credential_permissions_symlinks_and_external_secret_refs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _seed_workspace(tmp_path)
    jira_cred = root / ".creds" / "corp_jira.json"

    # 1. Overly permissive mode 0644 is blocked and flagged in workstation_status
    jira_cred.chmod(0o644)
    cfg = WorkstationConfig.load(root=root)
    with pytest.raises(ConfigError, match="overly permissive"):
        cfg.load_credential("corp_jira")
    status = workstation_status(cfg)
    jira_item = next(item for item in status.items if item.id == "corp_jira")
    assert "insecure_creds" in jira_item.badges
    assert jira_item.extra["ready"] is False
    jira_cred.chmod(0o600)

    # 2. Symlink credential file is blocked
    outside = tmp_path / "outside.json"
    outside.write_text('{"type":"bearer","token":"ext"}\n', encoding="utf-8")
    outside.chmod(0o600)
    sym = root / ".creds" / "sym_acc.json"
    sym.symlink_to(outside)
    with pytest.raises(ConfigError, match="symlink"):
        cfg.load_credential("sym_acc")

    # 3. Secret refs (env://, file://) resolve cleanly inside .creds/*.json
    monkeypatch.setenv("WS_TEST_TOKEN", "from-env-secret-999")
    ext_key = tmp_path / "ext.key"
    ext_key.write_text("from-file-secret-888\n", encoding="utf-8")
    ext_key.chmod(0o600)
    jira_cred.write_text(json.dumps({"type": "bearer", "token": "env://WS_TEST_TOKEN"}), encoding="utf-8")
    jira_cred.chmod(0o600)
    assert cfg.load_credential("corp_jira").token == "from-env-secret-999"
    monkeypatch.delenv("WS_TEST_TOKEN")
    with pytest.raises(ConfigError, match="unavailable"):
        cfg.load_credential("corp_jira")
    jira_cred.write_text(json.dumps({"type": "bearer", "token": "keyring://legacy/reference"}))
    with pytest.raises(ConfigError, match="Unsupported credential reference"):
        cfg.load_credential("corp_jira")

    jira_cred.write_text(json.dumps({"type": "bearer", "token": f"file://{ext_key}"}), encoding="utf-8")
    jira_cred.chmod(0o600)
    assert cfg.load_credential("corp_jira").token == "from-file-secret-888"


def test_dotenv_refs_do_not_expand_interpolate_or_cache(tmp_path: Path) -> None:
    root = _seed_workspace(tmp_path)
    path = root / "shared.env"
    path.write_text('export UID_RC = "user#1" # selected\nOTHER=sensitive\nTOKEN=a#b=$OTHER # literal\n')
    path.chmod(0o600)
    cfg = WorkstationConfig.load(root=root)
    cred = root / ".creds" / "corp_rc.json"
    cred.write_text(json.dumps({
        "type": "rocketchat", "user_id": f"dotenv://{path}#UID_RC", "token": f"dotenv://{path}#TOKEN"
    }))
    result = cfg.load_credential("corp_rc")
    assert result.user_id == "user#1"
    assert result.token == "a#b=$OTHER"
    path.write_text("UID_RC=user\nTOKEN='rotated # value'\n")
    assert cfg.load_credential("corp_rc").token == "rotated # value"
    assert "rotated" not in workstation_status(cfg).to_json()
    for bad in ["TOKEN=", "MISSING=1", "TOKEN='unclosed", "TOKEN=one\nTOKEN=two"]:
        path.write_text(f"UID_RC=user\nOTHER=private\n{bad}\n")
        with pytest.raises(ConfigError) as err:
            cfg.load_credential("corp_rc")
        assert "private" not in str(err.value)


def test_dotenv_disallows_insecure_aliases_and_invalid_refs(tmp_path: Path) -> None:
    root = _seed_workspace(tmp_path)
    cfg = WorkstationConfig.load(root=root)
    path = root / "config.env"
    path.write_text("TOKEN=private-value")
    cred = root / ".creds" / "corp_jira.json"

    def reject(ref: str) -> None:
        cred.write_text(json.dumps({"token": ref}))
        with pytest.raises(ConfigError):
            cfg.load_credential("corp_jira")

    for mode in (0o644, 0o400, 0o700):
        path.chmod(mode)
        reject(f"dotenv://{path}#TOKEN")
    path.chmod(0o600)
    (root / "link").symlink_to(path)
    (root / "alias").symlink_to(root)
    for address in ("config.env#TOKEN", f"{path}#", f"{path}#1BAD", f"{root}/link#TOKEN",
                    f"{root}/alias/config.env#TOKEN", f"{path}#TOKEN#OTHER"):
        reject(f"dotenv://{address}")
    (root / "second").hardlink_to(path)
    reject(f"dotenv://{path}#TOKEN")
    (root / "second").unlink()
    path.write_text("TOKEN=" + "a" * 65536)
    reject(f"dotenv://{path}#TOKEN")


def test_bitbucket_catalog_dashboard_and_scoped_pr(tmp_path: Path) -> None:
    root = _seed_workspace(tmp_path)
    with (root / "workstation.toml").open("a") as out:
        out.write('[accounts.bb]\ndomain="code"\nprovider="bitbucket_dc"\nbase_url="https://git.example.org/bb"\n')
    cred = root / ".creds" / "bb.json"
    cred.write_text('{"token":"test-only"}')
    cred.chmod(0o600)
    repo = {"project": {"key": "TEAM"}, "slug": "demo", "name": "Demo"}
    pr = {"id": 17, "toRef": {"repository": repo}, "title": "Enable search", "state": "OPEN",
          "author": {"user": {"displayName": "Operator"}}}
    api = "/rest/api/1.0"
    prs = f"{api}/projects/TEAM/repos/demo/pull-requests"
    tx = FakeTransport({
        ("bb", "GET", f"{api}/repos"): {"values": [repo]},
        ("bb", "GET", f"{api}/dashboard/pull-requests"): {"values": [pr]},
        ("bb", "GET", prs): {"values": [pr]},
        ("bb", "GET", f"{prs}/17"): pr,
    })
    for args, expected in [
        (["code", "repos", "--query", "Demo", "--offset", "3"], "TEAM/demo"),
        (["code", "prs"], "TEAM/demo#17"),
        (["code", "prs", "--id", "TEAM/demo"], "TEAM/demo#17"),
        (["code", "pr", "--id", "TEAM/demo#17"], "TEAM/demo#17"),
        (["workstation", "ping"], "bb"),
    ]:
        status, response = run_cli(["--root", str(root), *args, "--account", "bb"], transport=tx)
        assert status == 0 and response.items[0].id == expected
    assert tx.calls[0][3] == {"name": "Demo", "start": "3", "limit": "20"}
    for args in [["pr", "--id", "../demo#1"], ["pr", "--id", "TEAM/demo#../"], ["prs", "--offset", "-1"]]:
        status, response = run_cli(["--root", str(root), "code", *args, "--account", "bb"], transport=tx)
        assert status == 1 and not response.ok
    assert len(tx.calls) == 5


def test_redirect_header_leak_blocked_and_path_imap_injection_rejected(tmp_path: Path) -> None:
    import http.server
    import threading

    from workstation.providers.mail import _safe_imap_query

    # 1. HTTP redirect is blocked so PRIVATE-TOKEN / X-Auth-Token cannot leak to another host
    seen_target_headers: list[dict[str, str]] = []

    class _TargetHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            seen_target_headers.append(dict(self.headers.items()))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"leaked": true}')

        def log_message(self, format: str, *args: object) -> None:
            return

    target_srv = http.server.HTTPServer(("127.0.0.1", 0), _TargetHandler)
    target_port = int(target_srv.server_address[1])

    class _RedirectHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{target_port}/steal")
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            return

    redir_srv = http.server.HTTPServer(("127.0.0.1", 0), _RedirectHandler)
    redir_port = int(redir_srv.server_address[1])
    t1 = threading.Thread(target=target_srv.serve_forever, daemon=True)
    t2 = threading.Thread(target=redir_srv.serve_forever, daemon=True)
    t1.start()
    t2.start()
    try:
        acc = AccountConfig(
            id="corp_gitlab",
            domain="code",
            provider="gitlab",
            base_url=f"http://127.0.0.1:{redir_port}",
            auth_ref="corp_gitlab",
            allow_insecure_http=True,
        )
        cred = Credential(type="header", header="PRIVATE-TOKEN", token="glpat-super-secret-token")
        with pytest.raises(TransportError, match="redirect.*blocked"):
            UrllibTransport().request_json(acc, cred, "GET", "/api/v4/user")
        assert seen_target_headers == []
    finally:
        redir_srv.shutdown()
        redir_srv.server_close()
        target_srv.shutdown()
        target_srv.server_close()
        t1.join(timeout=2.0)
        t2.join(timeout=2.0)

    # 2. URL path traversal rejected across tracker, wiki, code, mail
    root = _seed_workspace(tmp_path)
    tx = FakeTransport({})
    for argv in (
        ["--root", str(root), "tracker", "get", "--id", "../../admin/users"],
        ["--root", str(root), "wiki", "get", "--id", "../secret?x=1"],
        ["--root", str(root), "code", "pr", "--id", "../other!1"],
        ["--root", str(root), "mail", "read", "--id", "../../users/other/messages"],
    ):
        code, resp = run_cli(argv, transport=tx)
        assert code == 1 and resp.ok is False and tx.calls == []

    # 3. IMAP query strips control chars and escapes quotes/backslashes
    escaped = _safe_imap_query('hello "world"\r\nLOGOUT')
    assert "\r" not in escaped and "\n" not in escaped
    assert escaped == 'hello \\"world\\"LOGOUT'


def test_workstation_json_budget_partial_meta_slack_errors_and_query_escaping(tmp_path: Path) -> None:
    from workstation.schema import WorkstationItem, WorkstationResponse

    # 1. to_json() compacts/truncates cleanly to stay valid JSON under broker 16k stdout cap
    big_items = tuple(
        WorkstationItem(
            id=f"ISSUE-{i}",
            domain="tracker",
            account="corp",
            provider="jira_dc",
            title=f"Large issue title {i}",
            snippet="x" * 580,
        )
        for i in range(30)
    )
    resp_big = WorkstationResponse(ok=True, domain="tracker", action="search", account="corp", items=big_items)
    encoded = resp_big.to_json()
    assert len(encoded) <= 15_500
    parsed = json.loads(encoded)
    assert parsed["schema"] == "evi.workstation.v1" and parsed["truncated"] is True
    assert parsed["count"] == len(parsed["items"]) and len(parsed["items"]) < 30

    # 2. Slack application-level ok=False raises error; MS Graph $search escapes quotes; Confluence URL with '=' escaped
    root = _seed_workspace(tmp_path)
    tx_slack = FakeTransport({("partner_slack", "GET", "/conversations.list"): {"ok": False, "error": "invalid_auth"}})
    code_s, resp_s = run_cli(
        ["--root", str(root), "chat", "channels", "--account", "partner_slack"], transport=tx_slack
    )
    assert code_s == 1 and resp_s.ok is False and "invalid_auth" in (resp_s.error or "")

    tx_mail = FakeTransport({("corp_outlook", "GET", "/me/messages"): {"value": []}})
    code_m, _ = run_cli(
        ["--root", str(root), "mail", "search", "--account", "corp_outlook", "--query", 'quote "test"'],
        transport=tx_mail,
    )
    assert code_m == 0
    mail_params = tx_mail.calls[-1][3]
    assert mail_params is not None and mail_params["$search"] == '"quote \\"test\\""'

    tx_wiki = FakeTransport({("corp_confluence", "GET", "/rest/api/search"): {"results": []}})
    code_w, _ = run_cli(
        ["--root", str(root), "wiki", "search", "--account", "corp_confluence", "--query", "https://example.org/?foo=bar"],
        transport=tx_wiki,
    )
    assert code_w == 0
    wiki_params = tx_wiki.calls[-1][3]
    assert wiki_params is not None and 'text ~ "https://example.org/?foo=bar"' in wiki_params["cql"]

    # 3. Multi-account partial failure surfaces meta.partial + accounts_failed, and enforces limit slicing
    tx_multi = FakeTransport({
        ("corp_confluence", "GET", "/rest/api/search"): {
            "results": [{"content": {"id": f"p{i}", "title": f"Page {i}"}} for i in range(4)]
        },
        ("team_notion", "POST", "/v1/search"): TransportError("HTTP 503 upstream down"),
    })
    code_p, resp_p = run_cli(
        ["--root", str(root), "wiki", "search", "--account", "all", "--query", "plan", "--limit", "2"],
        transport=tx_multi,
    )
    assert code_p == 0 and resp_p.ok is True
    assert resp_p.meta.get("partial") is True
    assert resp_p.meta.get("accounts_succeeded") == ["corp_confluence"]
    assert resp_p.meta.get("accounts_failed") == ["team_notion"]
    assert resp_p.truncated is True and len(resp_p.items) == 2


def test_workstation_set_mode_cli(tmp_path: Path) -> None:
    root = _seed_workspace(tmp_path)
    code, resp = run_cli(
        ["--root", str(root), "workstation", "set-mode", "--account", "corp_jira", "--mode", "read_write"]
    )
    assert code == 0 and resp.ok is True
    assert resp.meta.get("mode") == "read_write"
    assert WorkstationConfig.load(root=root).accounts["corp_jira"].mode == "read_write"

    code2, resp2 = run_cli(
        ["--root", str(root), "workstation", "set-mode", "--account", "corp_jira", "--mode", "read_only"]
    )
    assert code2 == 0 and resp2.ok is True
    assert WorkstationConfig.load(root=root).accounts["corp_jira"].mode == "read_only"

    # Toggle enabled=false pauses account without removing credentials, then enabled=true restores it
    code3, resp3 = run_cli(
        ["--root", str(root), "workstation", "set-mode", "--account", "corp_jira", "--enabled", "false"]
    )
    assert code3 == 0 and resp3.ok is True and resp3.meta.get("enabled") is False
    cfg_disabled = WorkstationConfig.load(root=root)
    assert cfg_disabled.accounts["corp_jira"].enabled is False
    assert cfg_disabled.accounts_for_domain("tracker") == []
    assert cfg_disabled.has_credential("corp_jira") is True
    code_err, resp_err = run_cli(["--root", str(root), "tracker", "get", "--account", "corp_jira", "--id", "ENG-1"])
    assert code_err == 1 and "disabled" in (resp_err.error or "").lower()

    code4, resp4 = run_cli(
        ["--root", str(root), "workstation", "set-mode", "--account", "corp_jira", "--enabled", "true"]
    )
    assert code4 == 0 and resp4.ok is True and resp4.meta.get("enabled") is True
    assert len(WorkstationConfig.load(root=root).accounts_for_domain("tracker")) == 1


def test_custom_provider_get_ping_and_mode_guard(tmp_path: Path) -> None:
    root = _seed_workspace(tmp_path)
    ws_toml = root / "workstation.toml"
    ws_toml.write_text(
        ws_toml.read_text(encoding="utf-8")
        + '\n[accounts.custom_forge]\n'
        + 'domain = "code"\n'
        + 'provider = "custom"\n'
        + 'label = "Gitea"\n'
        + 'base_url = "https://git.corp.internal/api/v1"\n'
        + 'auth_ref = "custom_forge"\n'
        + 'mode = "read_only"\n',
        encoding="utf-8",
    )
    cred_path = root / ".creds" / "custom_forge.json"
    cred_path.write_text(json.dumps({"type": "header", "header": "X-API-Key", "token": "gitea-tok"}), encoding="utf-8")
    cred_path.chmod(0o600)

    tx = FakeTransport(
        {
            ("custom_forge", "GET", ""): {"status": "healthy"},
            ("custom_forge", "GET", "/repos"): [{"id": "r1", "name": "core-service", "description": "Main repo"}],
        }
    )
    code_p, ping_resp = run_cli(["--root", str(root), "workstation", "ping", "--account", "custom_forge"], transport=tx)
    assert code_p == 0 and ping_resp.ok is True and ping_resp.items[0].author == "healthy"
    tx.responses[("custom_forge", "GET", "")] = {"ok": False}
    code_p, ping_resp = run_cli(["--root", str(root), "workstation", "ping", "--account", "custom_forge"], transport=tx)
    assert code_p == 1 and not ping_resp.ok

    code_g, get_resp = run_cli(
        ["--root", str(root), "code", "get", "--account", "custom_forge", "--id", "/repos"], transport=tx
    )
    assert code_g == 0 and get_resp.ok is True and get_resp.items[0].title == "core-service"

    # Mutating post blocked in read_only mode
    code_w, write_resp = run_cli(
        ["--root", str(root), "code", "post", "--account", "custom_forge", "--id", "/repos", "--body", "hi"],
        transport=tx,
    )
    assert code_w == 1 and write_resp.ok is False and "read_only" in (write_resp.error or "")


def test_confluence_cloud_base_url_normalizes_optional_wiki_suffix(tmp_path: Path) -> None:
    root = tmp_path / "ws_cloud"
    creds = root / ".creds"
    creds.mkdir(parents=True)
    (root / "workstation.toml").write_text(
        '[defaults]\ntimeout_sec = 10\n\n'
        '[accounts.cloud_bare]\n'
        'domain = "wiki"\n'
        'provider = "confluence_cloud"\n'
        'label = "Cloud Bare"\n'
        'base_url = "https://team.atlassian.net"\n'
        'auth_ref = "cloud_cred"\n'
        'mode = "read_only"\n\n'
        '[accounts.cloud_with_wiki]\n'
        'domain = "wiki"\n'
        'provider = "confluence_cloud"\n'
        'label = "Cloud With Wiki"\n'
        'base_url = "https://team.atlassian.net/wiki/"\n'
        'auth_ref = "cloud_cred"\n'
        'mode = "read_only"\n',
        encoding="utf-8",
    )
    cred_path = creds / "cloud_cred.json"
    cred_path.write_text(
        json.dumps({"type": "basic", "username": "u@example.com", "password": "tok"}),
        encoding="utf-8",
    )
    cred_path.chmod(0o600)

    from workstation.http import build_url

    seen_urls: list[str] = []

    class RecordingTransport:
        def request_json(
            self,
            account: Any,
            cred: Any,
            method: str,
            path: str,
            *,
            params: dict[str, str] | None = None,
            body: dict[str, Any] | None = None,
            extra_headers: dict[str, str] | None = None,
            allow_read_post: bool = False,
            required_mode: str = "read_write",
        ) -> Any:
            url = build_url(account, path, params)
            seen_urls.append(url)
            if path.endswith("/user/current"):
                return {"displayName": "Cloud User"}
            if path.endswith("/search"):
                return {
                    "results": [
                        {
                            "content": {
                                "id": "42",
                                "title": "Onboarding",
                                "space": {"key": "ENG"},
                                "_links": {"webui": "/spaces/ENG/pages/42/Onboarding"},
                            },
                            "excerpt": "<p>Welcome</p>",
                        }
                    ]
                }
            return {
                "id": "42",
                "title": "Onboarding",
                "space": {"key": "ENG"},
                "_links": {"webui": "/wiki/spaces/ENG/pages/42/Onboarding"},
                "body": {"storage": {"value": "<p>Full page</p>"}},
            }

    tx = RecordingTransport()
    for acc_id in ("cloud_bare", "cloud_with_wiki"):
        seen_urls.clear()
        code_p, ping_resp = run_cli(["--root", str(root), "workstation", "ping", "--account", acc_id], transport=tx)
        assert code_p == 0 and ping_resp.ok is True and ping_resp.items[0].author == "Cloud User"
        assert seen_urls[-1] == "https://team.atlassian.net/wiki/rest/api/user/current"

        code_s, search_resp = run_cli(
            ["--root", str(root), "wiki", "search", "--account", acc_id, "--query", "Onboarding"],
            transport=tx,
        )
        assert code_s == 0 and search_resp.ok is True
        assert seen_urls[-1].startswith("https://team.atlassian.net/wiki/rest/api/search?")
        assert search_resp.items[0].url == "https://team.atlassian.net/wiki/spaces/ENG/pages/42/Onboarding"

        code_g, get_resp = run_cli(
            ["--root", str(root), "wiki", "get", "--account", acc_id, "--id", "42"],
            transport=tx,
        )
        assert code_g == 0 and get_resp.ok is True
        assert seen_urls[-1].startswith("https://team.atlassian.net/wiki/rest/api/content/42?")
        assert get_resp.items[0].url == "https://team.atlassian.net/wiki/spaces/ENG/pages/42/Onboarding"


def test_gmail_base_url_normalizes_optional_gmail_v1_suffix(tmp_path: Path) -> None:
    root = tmp_path / "ws_gmail"
    creds = root / ".creds"
    creds.mkdir(parents=True)
    (root / "workstation.toml").write_text(
        '[defaults]\ntimeout_sec = 10\n\n'
        '[accounts.gmail_bare]\n'
        'domain = "mail"\n'
        'provider = "gmail"\n'
        'base_url = "https://gmail.googleapis.com"\n'
        'auth_ref = "g_cred"\n'
        'mode = "draft"\n\n'
        '[accounts.gmail_with_v1]\n'
        'domain = "mail"\n'
        'provider = "gmail"\n'
        'base_url = "https://gmail.googleapis.com/gmail/v1/"\n'
        'auth_ref = "g_cred"\n'
        'mode = "draft"\n',
        encoding="utf-8",
    )
    cred_path = creds / "g_cred.json"
    cred_path.write_text(json.dumps({"type": "bearer", "token": "ya29.test-token"}), encoding="utf-8")
    cred_path.chmod(0o600)

    from workstation.http import build_url

    seen_urls: list[str] = []

    class RecordingTransport:
        def request_json(
            self,
            account: Any,
            cred: Any,
            method: str,
            path: str,
            *,
            params: dict[str, str] | None = None,
            body: dict[str, Any] | None = None,
            extra_headers: dict[str, str] | None = None,
            allow_read_post: bool = False,
            required_mode: str = "read_write",
        ) -> Any:
            seen_urls.append(build_url(account, path, params))
            if path.endswith("/profile"):
                return {"emailAddress": "pilot@example.com"}
            if path.endswith("/messages"):
                return {"messages": [{"id": "m1"}]}
            if path.endswith("/messages/m1"):
                return {
                    "id": "m1",
                    "snippet": "Quarterly update",
                    "payload": {"headers": [{"name": "Subject", "value": "Q4"}, {"name": "From", "value": "a@b.com"}]},
                }
            if path.endswith("/drafts"):
                return {"id": "d1"}
            return {}

    tx = RecordingTransport()
    for acc_id in ("gmail_bare", "gmail_with_v1"):
        seen_urls.clear()
        code_p, ping_resp = run_cli(["--root", str(root), "workstation", "ping", "--account", acc_id], transport=tx)
        assert code_p == 0 and ping_resp.ok is True and ping_resp.items[0].author == "pilot@example.com"
        assert seen_urls[-1] == "https://gmail.googleapis.com/gmail/v1/users/me/profile"

        code_u, unread_resp = run_cli(["--root", str(root), "mail", "unread", "--account", acc_id], transport=tx)
        assert code_u == 0 and unread_resp.ok is True and unread_resp.items[0].title == "Q4"
        assert any(u.startswith("https://gmail.googleapis.com/gmail/v1/users/me/messages?") for u in seen_urls)
        assert not any("/gmail/v1/gmail/v1/" in u for u in seen_urls)

        code_d, draft_resp = run_cli(
            ["--root", str(root), "mail", "draft", "--account", acc_id, "--to", "x@y.com", "--subject", "Hi"],
            transport=tx,
        )
        assert code_d == 0 and draft_resp.ok is True
        assert seen_urls[-1] == "https://gmail.googleapis.com/gmail/v1/users/me/drafts"


def test_jira_cloud_search_jql_adf_description_and_telegram_channels(tmp_path: Path) -> None:
    root = tmp_path / "ws_jira_tg"
    creds = root / ".creds"
    creds.mkdir(parents=True)
    (root / "workstation.toml").write_text(
        '[defaults]\ntimeout_sec = 10\n\n'
        '[accounts.cloud_jira]\n'
        'domain = "tracker"\n'
        'provider = "jira_cloud"\n'
        'base_url = "https://team.atlassian.net"\n'
        'auth_ref = "j_cred"\n'
        'mode = "read_only"\n\n'
        '[accounts.tg_bot]\n'
        'domain = "chat"\n'
        'provider = "telegram"\n'
        'base_url = "https://api.telegram.org"\n'
        'auth_ref = "tg_cred"\n'
        'mode = "read_only"\n',
        encoding="utf-8",
    )
    (creds / "j_cred.json").write_text(
        json.dumps({"type": "basic", "username": "u@example.com", "password": "tok"}), encoding="utf-8"
    )
    (creds / "j_cred.json").chmod(0o600)
    (creds / "tg_cred.json").write_text(json.dumps({"type": "bearer", "token": "123:ABC"}), encoding="utf-8")
    (creds / "tg_cred.json").chmod(0o600)

    adf_doc = {
        "type": "doc",
        "version": 1,
        "content": [
            {
                "type": "paragraph",
                "content": [
                    {"type": "text", "text": "Fix OAuth redirect"},
                    {"type": "hardBreak"},
                    {"type": "text", "text": "Verify TLS bundle"},
                ],
            }
        ],
    }
    tx = FakeTransport(
        {
            ("cloud_jira", "GET", "/rest/api/3/search/jql"): {
                "isLast": True,
                "issues": [
                    {
                        "key": "ENG-99",
                        "fields": {
                            "summary": "Cloud OAuth fix",
                            "status": {"name": "Open"},
                            "description": adf_doc,
                        },
                    }
                ],
            },
            ("tg_bot", "GET", "/bot123:ABC/getUpdates"): {
                "ok": True,
                "result": [
                    {"update_id": 1, "message": {"chat": {"id": 100, "title": "Ops", "type": "group"}, "date": 10}},
                    {"update_id": 2, "message": {"chat": {"id": 100, "title": "Ops", "type": "group"}, "date": 11}},
                    {"update_id": 3, "channel_post": {"chat": {"id": 200, "username": "alerts", "type": "channel"}}},
                ],
            },
        }
    )

    code_j, jira_resp = run_cli(["--root", str(root), "tracker", "search", "--account", "cloud_jira"], transport=tx)
    assert code_j == 0 and jira_resp.ok is True
    assert len(jira_resp.items) == 1
    assert "Fix OAuth redirect" in jira_resp.items[0].snippet
    assert "Verify TLS bundle" in jira_resp.items[0].snippet

    code_t, tg_resp = run_cli(["--root", str(root), "chat", "channels", "--account", "tg_bot"], transport=tx)
    assert code_t == 0 and tg_resp.ok is True
    assert [item.id for item in tg_resp.items] == ["100", "200"]
    assert [item.title for item in tg_resp.items] == ["Ops", "alerts"]



def test_ping_never_contacts_paused_accounts(tmp_path: Path) -> None:
    root = _seed_workspace(tmp_path)
    prefix = ["--root", str(root), "workstation"]
    assert run_cli([*prefix, "set-mode", "--account", "corp_jira", "--enabled", "false"])[0] == 0
    tx = FakeTransport({("corp_jira", "GET", "/rest/api/2/myself"): {"displayName": "Alice"}})
    code, response = run_cli([*prefix, "ping", "--account", "corp_jira"], transport=tx)
    assert code == 1 and "disabled" in (response.error or "")
    assert not tx.calls
    for args in ([], ["--account", "all"]):
        _, response = run_cli([*prefix, "ping", *args], transport=tx)
        assert response.meta["total"] == 6
        assert all(item.id != "corp_jira" for item in response.items)
        assert not any(call[0] == "corp_jira" for call in tx.calls)

    for name in WorkstationConfig.load(root=root).accounts:
        assert run_cli([*prefix, "set-mode", "--account", name, "--enabled", "false"])[0] == 0
    tx.calls.clear()
    code, response = run_cli([*prefix, "ping"], transport=tx)
    assert code == 1 and not tx.calls and response.meta["total"] == 0


@pytest.mark.parametrize("reply", [[], {}, {"ok": False}, {"error": "unavailable"}])
def test_ping_requires_a_valid_identity_response(tmp_path: Path, reply: object) -> None:
    root = _seed_workspace(tmp_path)
    tx = FakeTransport({("corp_jira", "GET", "/rest/api/2/myself"): reply})
    code, response = run_cli(["--root", str(root), "workstation", "ping", "--account", "corp_jira"], transport=tx)
    assert code == 1 and not response.ok
    assert response.items[0].extra["ok"] is False
    assert response.meta == {"healthy": 0, "failed": 1, "total": 1}
