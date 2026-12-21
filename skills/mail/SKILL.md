---
name: mail
description: Search, list unread, and read emails across Outlook (MS Graph), Gmail API, and On-Prem/generic IMAP.
---
Actions:
- `unread [--account <id|all>] [--limit 20]`
- `search --query "<text>" [--account <id|all>] [--limit 20]`
- `read --id <message_id_or_uid> [--account <id>]`
- `draft --to <email> --subject "<text>" --body "<text>" [--account <id>]` (requires `mode = "draft"` or `"read_write"`; creates a draft, never sends)
Returns `evi.workstation.v1` JSON.
