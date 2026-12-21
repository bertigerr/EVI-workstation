---
name: chat
description: Read channels, history, and search messages in Rocket.Chat (self-hosted/SaaS), Slack, and Telegram.
---
Actions:
- `channels [--account <id|all>] [--limit 20]`
- `history --channel <room_or_channel_id> [--account <id>] [--limit 20]`
- `search --query "<text>" [--channel <room_id>] [--account <id|all>] [--limit 20]`
- `draft --channel <room_or_channel_id> --body "<text>" [--account <id>]` (requires `mode = "draft"`; preview card only, never sends)
Returns `evi.workstation.v1` JSON.
