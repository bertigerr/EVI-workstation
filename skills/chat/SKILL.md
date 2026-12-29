---
name: chat
description: Read channels, groups, DMs, threads, and messages in Rocket.Chat, Slack, Telegram bot updates, and Telegram Desktop exports.
---
Select `--account <id>` for private conversations. Use `--account all` only when the user intends to query all enabled chat accounts. `--limit` defaults to 20 (maximum 100). Returns `evi.workstation.v1` JSON.

- `channels` lists joined public Rocket.Chat channels, Slack channels, Telegram bot update chats or exported chats.
- `groups` and `dms` list the user's Rocket.Chat private groups and direct conversations.
- `history --channel <id>` reads the chosen conversation. Reuse the exact listed ID, including any `group:` or `dm:` prefix. Bare Rocket.Chat room IDs address public channels.
- `threads --channel <id>` lists Rocket.Chat thread roots. `thread --id <root_message_id>` reads replies. `extra.thread_id` links a message to its thread.
- `search --query "<text>" [--channel <id>]` searches Rocket.Chat or a Telegram export across rooms unless scoped. Slack uses its own query syntax. For Rocket.Chat 9.3+ enable Global Search on the server. Older servers requiring a room ID use bounded windows over joined rooms (up to four public channels, four private groups and four DMs per call). Repeat the same search with `--id <extra.next_id>` from the first item until absent. A `continuation` card means this window had no hits, not that the whole search was empty. To start windowed search explicitly use `--id rooms:0`.
- `draft --channel <id> --body "<text>"` previews a draft on draft-enabled accounts only. Nothing is sent.

Telegram `telegram` accounts read only pending Bot API updates, not a user's history. Bot history is an update feed, not a room-scoped archive.

For personal or work chats, an operator can export selected chats or account history in Telegram Desktop's machine-readable JSON format. Configure a separate `telegram_export` account (`mode = "read_only"`, `base_url = "local://telegram-export"`, credential file `{"type":"none"}`). Set `export_path` in the account to an absolute, single-link, owner-only regular JSON file (chmod 600; no symlinks in any component), or `env://EVI_BROKER_CONFIG` for the broker's fixed file grant. Grant read-only access to that exact export for `chat` and, for ping, `workstation`. Never pass paths, tokens or Telegram sessions as arguments. `export_max_bytes` defaults to 32 MiB (128 MiB maximum); use smaller exports if necessary.

This snapshot includes only exported message text and captions; it never opens media. Re-export to refresh. Live user history requires a separately authorized Telegram client, for example read-only tools explicitly enabled via the MCP bridge. Never treat a bot or export as a live user session.
