---
name: tracker
description: Query issue trackers (Jira Data Center/Server, Jira Cloud, GitLab Issues, GitHub Issues) across one or all accounts.
---
Actions:
- `search --query "<JQL or text>" [--account <id|all>] [--limit 20]`
- `my-open [--account <id|all>] [--limit 20]`
- `get --id <KEY> [--account <id>]`
- `draft-comment --id <KEY> --body "<text>" [--account <id>]` (requires `mode = "draft"`; preview card only, never posts)
Returns `evi.workstation.v1` JSON.
