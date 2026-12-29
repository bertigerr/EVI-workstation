# EVI Workstation (`evi-workstation`) — 1.0.0

**Look up issues, documentation, messages, email, pull requests, and local documents from one place.** Run the skills directly with Python 3.12+ (standard library only), or connect them to [EVI (`evi`)](https://github.com/bertigerr/EVI-core) as a workbench.

For example, with Jira and Confluence configured, ask Entity: *“Read ENG-42, find the related rollout guide and list any requirements the ticket is missing. Link both sources.”*

Accounts default to `read_only`. Each skill returns structured JSON for scripts and [EVI UI clients](https://github.com/bertigerr/EVI-core/blob/main/docs/UI_API.md). Direct Python calls do not use an LLM. When invoked through chat, results can become part of the context sent to your model provider.

## Supported Domains & Providers

Multiple accounts per domain are supported simultaneously (e.g., on-prem Confluence + team Notion, corporate Rocket.Chat + partner Slack + Telegram, M365 Outlook + on-prem Exchange IMAP).

| Domain | Providers | Connection | Read Actions | Draft Actions (`mode = "draft"`) |
| --- | --- | --- | --- | --- |
| `tracker` | `jira_dc`, `jira_cloud`, `gitlab_issues`, `github_issues` | `base_url` + PAT/Basic + `ca_bundle` | `search`, `my-open`, `get`; Jira: `comments`, `links`, `fields` | `draft-comment` (preview card) |
| `wiki` | `confluence_dc`, `confluence_cloud`, `notion` | `base_url` + PAT/Basic + `ca_bundle` | `search`, `get`; Confluence: `body`, `storage`, `attachments` | `draft` (preview card) |
| `chat` | `rocketchat`, `slack` | `base_url`; Rocket.Chat user ID and token or Slack bearer token | `channels`, `history`, `search`; Rocket.Chat: `groups`, `dms`, `threads`, `thread` | `draft` (preview only) |
| `chat` | `telegram_export` | [Private Telegram Desktop JSON export](skills/chat/SKILL.md) | Offline `channels`, `history`, `search` | — |
| `chat` | `telegram` | Bot API and bot token | `history` (pending bot updates, not a chat archive) | `draft` (preview only) |
| `mail` | `msgraph`, `gmail` | `base_url` + bearer token | `unread`, `search`, `read` | `draft` saves to the remote Drafts folder; never sends |
| `mail` | `imap` | `imaps://<host>:993` + username/password | `unread`, `search`, `read` | `draft` (preview only) |
| `code` | `gitlab`, `github`, `bitbucket_dc` | Site URL (including Bitbucket context path), optional `ca_bundle` | `repos`, `prs`, `pr` | — |

## Offline Document Skills (No Credentials Required)

In addition to six corporate skills and the optional MCP bridge, this repository ships two zero-dependency local skills that run offline inside `bwrap` without `.creds/`:

- **`skills/pdf-reader`** — extract bounded text from local `.pdf` files (`pdftotext` when installed, stdlib fallback otherwise).
- **`skills/doc-reader`** — extract bounded Markdown/text from `.docx`, `.xlsx`, `.csv`, `.tsv`, `.json`, `.jsonl`, `.md`, `.txt` (pure stdlib).

See [Tools, Skills & MCP Guide](docs/TOOLS.md) for custom tools, Agent Skills, broker permissions, and local MCP stdio examples.

## Quick Setup

**1. Start with one account.** From a fresh checkout, copy the [example configuration](workstation.example.toml). Both `workstation.toml` and `.creds/` are ignored by Git.

```bash
git clone https://github.com/bertigerr/EVI-workstation.git
cd EVI-workstation
cp workstation.example.toml workstation.toml
mkdir -m 700 .creds
```

For the Jira example, keep `[defaults]` and `[accounts.corp_jira]`, remove the other sample accounts, and set your `base_url`. Replace `ca_bundle` with your CA file or remove that line to use the system trust store.

**2. Configure credentials.** Create `.creds/corp_jira.json` with permissions `0600` and put your Jira Data Center personal access token in it:

```json
{"type": "bearer", "token": "YOUR_PAT"}
```

The filename is `.creds/<auth_ref>.json`. Other credential types are `basic` (`username`, `password`), `rocketchat` (`user_id`, `token`), `header` (`header`, `token`) and `none`.

Already have a private dotenv file? Use `{"type":"bearer","token":"dotenv:///absolute/path/config.env#JIRA_TOKEN"}` instead. Both files must be owned by you and mode `0600`. No symlinks, shell execution or variable expansion. The broker does not inherit shell credentials.

**3. Check the connection and read an issue.** `status` checks the local configuration only. `ping` contacts the provider and checks authentication. Replace `ENG-42` with an issue you can read.

```bash
python3 skills/workstation/scripts/run.py status
python3 skills/workstation/scripts/run.py ping --account corp_jira
python3 skills/tracker/scripts/run.py get --account corp_jira --id ENG-42
```

With multiple accounts in one domain, set one `default = true`, pass `--account <id>`, or use `--account all` to query all of them. Check `meta.account_errors` for partial failures even when `ok` is true.

**4. Connect to EVI (optional).** Review `skills/tracker` and [workbench.toml](workbench.toml) before granting host execution. Inspect first, then approve only this connector:

```bash
evi workbench add-tool . tracker --account corp_jira
evi workbench add-tool . tracker --account corp_jira --mount --approve-broker
```

The second command queues a configuration reload. Rotate the chat epoch when prompted. Use `evi workbench add-tool . workstation --approve-broker` separately for account checks. Avoid blanket approval: it would include the optional MCP bridge.

Start `evi` or `evi up --ui` to load the new configuration. If you already had an active conversation, use `/rotate` in the terminal chat to refresh the assistant's list of skills.

## Optional local MCP bridge

`skills/mcp` is a standard-library client for local stdio MCP servers. **Nothing is enabled by default.** To use it through EVI, approve `workstation/mcp` in `[security].broker_skills` and configure the allowed servers and tools below. Existing node skill policies still apply. Direct script runs are operator actions outside EVI policy.

Create `.creds/mcp.servers.json` as the operator (directory `0700`, file `0600`, no symlinks). Use a fixed absolute executable and literal arguments. For example, with an audited catalog server installed locally:

```json
{
  "servers": {
    "catalog": {
      "argv": ["/opt/catalog/bin/server", "--stdio"],
      "tools": {"lookup": true},
      "timeout_sec": 15,
      "env": {
        "CATALOG_TOKEN": {"auth_ref": "catalog", "field": "token"}
      }
    }
  }
}
```

- Configure up to 32 server IDs and 64 exact tool names per server. These grants apply to **all inputs** of that tool. Never grant a generic command runner, unrestricted file access, or a tool with effects you cannot authorize. Scripts run as the operator, not inside a sandbox. Keep executables and their dependencies outside writable task directories. Never put secrets in `argv`.
- Omit `env` for an unauthenticated server. The example maps only the `token` from `.creds/catalog.json` using Workstation credential resolution. Supported fields: `token`, `password`, `username`, `user_id`. Use `TOKEN`, `PAT`, `API_KEY`, `API_ID`, `API_HASH`, `SESSION`, `SECRET`, `PASSWORD`, `USERNAME` or `USER_ID`, optionally with an uppercase prefix such as `CATALOG_`. The child gets a fresh working directory and `HOME`, a fixed `PATH`, and only the mapped fields, not the broker or shell environment.
- `servers` reads aliases only. Each `list` or `call` starts one server, initializes it, performs the request and closes the session. `timeout_sec` is optional (1–45 seconds, default 15). The session reads at most 256 KiB from stdout. Stderr and server error details are not returned.

```bash
python3 skills/mcp/scripts/run.py servers
python3 skills/mcp/scripts/run.py list --server catalog
python3 skills/mcp/scripts/run.py call --server catalog --tool lookup --arguments '{"query":"sample"}'
```

For `list`, inspect `items[].extra.inputSchema`; add `--tool lookup` to narrow large catalogs. For `call`, pass one non-secret JSON object (up to 16 KiB, `{}` for no inputs). Text blocks and structured results are in `items[].extra.text` and `items[].extra.structuredContent`. Check `truncated` for omitted data, including non-text blocks or oversized schemas and results. Calls can have side effects even if a response times out. Verify the outcome before retrying.

## UI & Kernel Contract (`evi.workstation.v1`)

Every skill outputs one JSON document:
```json
{
  "schema": "evi.workstation.v1",
  "ok": true,
  "domain": "wiki",
  "action": "search",
  "account": "all",
  "count": 1,
  "truncated": false,
  "items": [
    {
      "id": "12345",
      "domain": "wiki",
      "account": "corp_confluence",
      "provider": "confluence_dc",
      "title": "Architecture Overview",
      "subtitle": "Space: ENG",
      "author": "Alice",
      "ts": "2026-12-01T10:00:00Z",
      "url": "https://wiki.corp.internal/display/ENG/Architecture",
      "snippet": "...",
      "badges": ["ENG"]
    }
  ],
  "meta": {
    "accounts_queried": ["corp_confluence", "team_notion"]
  }
}
```
