# EVI Workstation (`evi-workstation`) — 1.0.0

**Look up issues, documentation, messages, email, pull requests, and local documents from one place.** Run the skills directly with Python 3.12+ (standard library only), or connect them to [EVI (`evi`)](https://github.com/bertigerr/EVI-core) as a workbench.

For example, with Jira and Confluence configured, ask Entity: *“Read ENG-42, find the related rollout guide and list any requirements the ticket is missing. Link both sources.”*

Accounts default to `read_only`. Each skill returns structured JSON for scripts and [EVI UI clients](https://github.com/bertigerr/EVI-core/blob/main/docs/UI_API.md). Direct Python calls do not use an LLM. When invoked through chat, results can become part of the context sent to your model provider.

## Supported Domains & Providers

Multiple accounts per domain are supported simultaneously (e.g., on-prem Confluence + team Notion, corporate Rocket.Chat + partner Slack + Telegram, M365 Outlook + on-prem Exchange IMAP).

| Domain | Providers | Connection | Read Actions | Draft Actions (`mode = "draft"`) |
| --- | --- | --- | --- | --- |
| `tracker` | `jira_dc`, `jira_cloud`, `gitlab_issues`, `github_issues` | `base_url` + PAT/Basic + `ca_bundle` | `search`, `my-open`, `get` | `draft-comment` (preview card) |
| `wiki` | `confluence_dc`, `confluence_cloud`, `notion` | `base_url` + PAT/Basic + `ca_bundle` | `search`, `get` | `draft` (preview card) |
| `chat` | `rocketchat`, `slack` | `base_url`; Rocket.Chat user ID and token or Slack bearer token | `channels`, `history`, `search` | `draft` (preview only) |
| `chat` | `telegram` | Bot API and bot token | `history` (pending bot updates, not a chat archive) | `draft` (preview only) |
| `mail` | `msgraph`, `gmail` | `base_url` + bearer token | `unread`, `search`, `read` | `draft` saves to the remote Drafts folder; never sends |
| `mail` | `imap` | `imaps://<host>:993` + username/password | `unread`, `search`, `read` | `draft` (preview only) |
| `code` | `gitlab`, `github` | `base_url` (GitLab / GHE) + `ca_bundle` | `repos`, `prs`, `pr` | — |

## Offline Document Skills (No Credentials Required)

In addition to the 6 brokered corporate connectors above, this repository ships two zero-dependency local skills that run offline inside `bwrap` without `.creds/`:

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

**3. Check the connection and read an issue.** `status` checks the local configuration only. `ping` contacts the provider and checks authentication. Replace `ENG-42` with an issue you can read.

```bash
python3 skills/workstation/scripts/run.py status
python3 skills/workstation/scripts/run.py ping --account corp_jira
python3 skills/tracker/scripts/run.py get --account corp_jira --id ENG-42
```

With multiple accounts in one domain, set one `default = true`, pass `--account <id>`, or use `--account all` to query all of them. Check `meta.account_errors` for partial failures even when `ok` is true.

**4. Connect to EVI (optional).** [Install EVI](https://github.com/bertigerr/EVI-core#quick-start-2-minutes) and run `evi init` if you haven't set up a profile yet. Stop any running Entity service. Review `skills/` and [workbench.toml](workbench.toml) in this checkout. The following command authorizes **all six** declared skills to run on the host with access to workbench credentials:

```bash
evi workbench mount . --approve-brokers
```

For a narrower grant, **instead** run `evi workbench mount .` and add only the skills you need to the existing `[security]` table in `~/.evi/kernel.toml` (or `$EVI_HOME/kernel.toml`). For example, to enable account checks and the tracker, include these entries in `broker_skills`:

```toml
broker_skills = ["workstation/workstation", "workstation/tracker"]
```

Start `evi` or `evi up --ui` to load the new configuration. If you already had an active conversation, use `/rotate` in the terminal chat to refresh the assistant's list of skills.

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
