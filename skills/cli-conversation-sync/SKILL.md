---
name: cli-conversation-sync
description: >-
  Manage and inspect the local `cli-conversation-sync` sidecar plugin that
  automatically clone-syncs `agy` CLI conversations into Antigravity App with
  live hot reload.
---

# CLI Conversation Sync

This plugin runs a managed Antigravity Sidecar (`cli-conversation-sync/sync`)
that watches `~/.gemini/antigravity-cli/conversations/*.db` every 3 seconds,
safely clones or updates completed CLI conversations into
`~/.gemini/antigravity/` with fresh UUIDs, maps `default-cli-project` entries
back to matching App projects, and notifies the running Language Server via the
inherited `product.v1.ConversationService` API so they appear in the sidebar and
search index without restarting the App.

## Key Paths

- Import state map: `~/.gemini/antigravity/cli_import_map.json`
- Single-instance daemon lock: `~/.gemini/antigravity/cli_sync_watch.lock`
- Sidecar logs: `~/.gemini/antigravity/sidecar_data/cli-conversation-sync/sync/logs/sidecar.log`

## Manual Commands

```powershell
# Preview pending CLI conversations (read-only)
python "$env:USERPROFILE\.gemini\config\plugins\cli-conversation-sync\scripts\cli_to_app_sync.py" --dry-run

# Run one-shot sync immediately with hot reload (inside an Antigravity agent shell)
python "$env:USERPROFILE\.gemini\config\plugins\cli-conversation-sync\scripts\cli_to_app_sync.py" --apply --copy-brain --auto-title --hot-reload
```
