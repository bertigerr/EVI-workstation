---
name: wiki
description: Search and read knowledge bases (Confluence Data Center/Server, Confluence Cloud, Notion) across one or all accounts.
---
Actions:
- `search --query "<CQL or text>" [--account <id|all>] [--limit 20]`
- `get --id <page_id> [--account <id>]`
- `draft --title "<text>" --body "<text>" [--id <parent_id>] [--account <id>]` (requires `mode = "draft"`; preview card only, never publishes)
Returns `evi.workstation.v1` JSON.
