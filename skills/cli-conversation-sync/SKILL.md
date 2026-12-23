---
name: cli-conversation-sync
description: >-
  Manage, configure, and inspect the local `cli-conversation-sync` sidecar plugin
  that clone-syncs `agy` CLI conversations into Antigravity App with live hot
  reload, readability filters, auto mark-as-read, sort-to-bottom, and a native
  Settings UI pane.
---

# CLI Conversation Sync

This plugin runs two managed Antigravity Sidecars:

1. **`cli-conversation-sync/sync`** — Background watcher that polls
   `~/.gemini/antigravity-cli/conversations/*.db`, hot-reloads
   `~/.gemini/antigravity/cli_sync_config.json`, applies configured filters and
   readability rules (`auto_mark_read`, `inbox_auto_resolve`, `sort_to_bottom`,
   `restore_display_timestamps`, `archive_on_import`, `project_routing`,
   `filters.max_age_days`, `filters.max_imported_total`), clones/updates
   completed CLI conversations into `~/.gemini/antigravity/`, and notifies the
   running Language Server via `product.v1.ConversationService` for instant hot
   reload.
2. **`cli-conversation-sync/settings`** — Native Web UI sidecar hosting the
   interactive Settings & Batch Actions page (with Quick Presets and two-step
   safe clone cleanup) in the auxiliary pane, plus an optional loopback CDP
   bridge that integrates into Antigravity's Settings modal and restores real
   relative timestamps on shifted CLI rows in the sidebar.

## Opening the Settings Page

1. **Antigravity Settings Modal**: When local loopback CDP is active, the
   `settings` sidecar automatically adds a **CLI Sync** tab to the left menu of
   Antigravity's **Settings** dialog (`Ctrl+,` / `Cmd+,`).
2. **Aux Pane Pill Link**: When the `cli-conversation-sync/settings` sidecar is
   enabled and running, offer this one-click pill link in chat to open the
   native auxiliary pane:

```markdown
[CLI Sync Settings](sidecar://cli-conversation-sync/settings/)
```

3. **Standalone Local Browser Fallback** (works even if the sidecar UI pane is not open):

```powershell
python "$env:USERPROFILE\.gemini\config\plugins\cli-conversation-sync\scripts\settings_ui.py" --open
```

## Key Paths

- Hot-reloaded config: `~/.gemini/antigravity/cli_sync_config.json`
- Live sidecar status: `~/.gemini/antigravity/cli_sync_status.json`
- UI batch action requests: `~/.gemini/antigravity/cli_sync_action_request.json`, then `cli_sync_action_queue/`
- Import state map: `~/.gemini/antigravity/cli_import_map.json`
- Single-instance daemon lock: `~/.gemini/antigravity/cli_sync_watch.lock`
- Sync sidecar logs: `~/.gemini/antigravity/sidecar_data/cli-conversation-sync/sync/logs/sidecar.log`
- Settings sidecar logs: `~/.gemini/antigravity/sidecar_data/cli-conversation-sync/settings/logs/sidecar.log`

## Manual & Batch Commands

```powershell
$sync = "$env:USERPROFILE\.gemini\config\plugins\cli-conversation-sync\scripts\cli_to_app_sync.py"

# Preview pending CLI conversations (read-only)
python $sync --dry-run

# Create default config or inspect merged effective config
python $sync --init-config
python $sync --show-config

# Read-only health report (run this first when something does not sync)
python $sync --self-check

# Run one-shot sync immediately with hot reload
python $sync --apply --hot-reload

# One-click batch actions on already-imported CLI conversations
python $sync --hide-imported          # Archive all imported CLI chats
python $sync --show-imported          # Unarchive all imported CLI chats
python $sync --mark-imported-read     # Mark all imported CLI chats read in place
python $sync --apply-sort-to-bottom --sort-to-bottom
python $sync --restore-timestamps     # Restore original CLI timestamps
python $sync --apply-existing --sync-archive

# Safe App-clone cleanup (never deletes ~/.gemini/antigravity-cli/ source DBs)
python $sync --preview-prune          # Read-only prune preview (counts + reasons)
python $sync --prune-filtered         # Remove App clones failing current filters (protects pinned/starred/diverged)
python $sync --remove-imported        # Remove all unprotected App clones (tombstoned against re-import)
```
