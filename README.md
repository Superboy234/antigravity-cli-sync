<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/media/hero-dark.webp">
  <img src="docs/media/hero-light.webp" width="100%" alt="The name antigravity-cli-sync in raised red letters runs round the corner of a block with a brass edge. The left wall stands for the Antigravity app, the right wall for the terminal. Below the name, the same sample question about a tide clock and its answer stand on both walls, on the left under a sidebar entry.">
</picture>

<sub>Sample conversation. The terminal and the app are drawn.</sub>

# antigravity-cli-sync

An **Antigravity Sidecar Plugin** that automatically syncs local `agy` CLI conversations into the **Antigravity Desktop App** sidebar and search index — with **zero external dependencies**, **no binary patching**, **live hot reload**, **sidebar readability controls**, and a built-in **Settings UI**.

<a href="docs/media/promo.mp4"><img src="docs/media/promo-preview.webp" width="100%" alt="Five sample questions on a terminal wall lift off, run round a brass corner, change typeface as they pass it, and land in the plugin's own Synced History list. The originals stay in the terminal."></a>

Click to open the full film with sound. Sample conversations; the terminal and the app are drawn, not screenshots.

<sub>The rows near the end are captured from the plugin's own Synced History tab; the dates, the search controls and the row of the first conversation are left out, and the typeface is changed. 3 seconds is the default interval. The text under the sidebar entry shows what the copy contains; the copy is not open in the app. A copy that is open in the app, or was continued there, is not overwritten.</sub>

## Features

- **Automatic Background Sync (`sync` Sidecar)**: Managed directly by Antigravity App — starts and stops with the App, hot-reloads `~/.gemini/antigravity/cli_sync_config.json` automatically without restarting, and tolerates malformed JSON safely by keeping the last valid config. If the file is already broken when the daemon starts, syncing is paused until it is fixed, and actions that depend on the config are refused.
- **Integrated Settings UI (`settings` Sidecar)**:
  - **Antigravity Settings Modal Integration (optional, zero binary patching)**: When Antigravity App runs with a local loopback DevTools port (CDP), the `settings` sidecar automatically mounts a **CLI Sync** tab inside the native **Settings** dialog sidebar — styled to match the App theme and coexisting cleanly with other custom Settings tabs. When no CDP port is active, it stays completely silent without errors (disable with `--no-settings-modal` or `AGY_DISABLE_SETTINGS_MODAL=1`; override port with `AGY_CDP_URL` / `AGY_CDP_PORT`). The port is taken from the App's own `DevToolsActivePort` file or `argv.json`; well-known ports such as 9222 are not tried unless you name them.
  - **Native Sidecar Aux Pane & Standalone Browser**: Always available via `sidecar://cli-conversation-sync/settings/` inside Antigravity App or `http://127.0.0.1:8765/` in any local browser. Zero CDN / zero npm build, bilingual (Traditional Chinese / English), strictly loopback-bound with CSRF / Origin / CSP guards.
- **Two-Layer CLI Conversation Filtering & Safe Cleanup**:
  - **Pre-import Filters**: Master `enabled` toggle, `exclude_non_interactive` (filters out scripted `-p` / headless sessions), explicit `interaction_modes` (`1` interactive / `2` non-interactive), `min_steps`, `max_age_days`, `max_imported_total`, `include_projects` / `exclude_projects`, `include_workspace_patterns` / `exclude_workspace_patterns`, and `exclude_title_regex`.
  - **App-Native Sidebar Organization**: Route CLI chats via `project_routing` (`match`, `standalone` collapsible bottom section with zero timestamp shifting, `dedicated` project folder, or `keep`), optionally import as archived (`archive_on_import`), attach `import_tags` (default `["cli-sync"]`), and toggle visibility across all already-imported CLI chats in one click (`--hide-imported` / `--show-imported`).
  - **Safe Batch Cleanup (App Clones Only)**: Preview exact counts (`--preview-prune`) and prune clones that no longer match your filters (`--prune-filtered`) or clear imported clones (`--remove-imported`). Automatically protects `pinned`, `starred`, `locked`, unreadable, and App-diverged conversations, copies with artifacts edited in the App, and copies whose CLI original is gone, damaged or shorter, and **never** deletes source CLI databases in `~/.gemini/antigravity-cli/`.
- **Configurable Auto Mark-as-Read**:
  - Enable `auto_mark_read` so newly synced CLI conversations never flood unread badges, with optional `inbox_auto_resolve` to collapse them into Inbox Resolved.
  - Mark already-imported CLI conversations as read **in place** without changing UUIDs (`--mark-imported-read` or via Settings UI).
- **Dual-Track Sort-to-Bottom & Real Relative Time Display (Zero Private Store Patching)**:
  - **Track A (Zero-Shift Standalone Bucket)**: Set `project_routing: "standalone"` with `sort_to_bottom: false` to keep all CLI chats in the collapsible bottom **Standalone** section with 100% real timestamps and without taking up the per-project top-6 visible slots.
  - **Track B (Per-Project Bottom + Restored Relative Time Labels)**: Enable `sort_to_bottom` (configurable 1–25 year offset, default `10`) together with `restore_display_timestamps: true` (default). Cloned databases sort cleanly below native App chats across both **Last Updated** and **Last Prompt** views while preserving exact relative order, and when the Settings Modal CDP bridge is active, the sidebar replaces `10y` labels with real relative ages (`just now` / `5m` / `2h` / `3d` / `2w` / `3mo`) cleanly and reversibly.
  - **Quick Presets** in Settings UI let you switch between both recommended setups in one click. Source CLI databases in `~/.gemini/antigravity-cli/` are never modified, and existing conversations can be shifted or reverted safely via atomic Hot-Replace (`--apply-sort-to-bottom`, `--restore-timestamps`).
- **Instant Live Hot Reload & Atomic Hot-Replace**:
  - Uses the sidecar's inherited local `product.v1.ConversationService` endpoint to load new and updated conversations directly into the running App without restarting.
  - Resumed CLI sessions atomically Hot-Replace their App snapshot while preserving user-set `title`, `starred`, `pinned`, `archived`, `tags`, and `conversationGroupId`.
- **Safety Guards Built In**:
  - Non-blocking OS lock probing (`LockFileEx` on Windows / `flock` on macOS & Linux) on `presence/<uuid>.lock` and `-wal` checks to skip active CLI sessions.
  - Idle CLI databases are read in place without locks or side files. Anything in use is read from a verified copy, with SQLite's online `backup()` API as the fallback.
  - A conversation is published completely or not at all, and an unusable import map stops the sync instead of importing everything again (a rolling backup is kept as `cli_import_map.json.bak`).
  - **App-side divergence guard**: never overwrites or Hot-Replaces a synced conversation if you opened or continued chatting in it inside the App.
  - **Respects manual deletion**: deleting a synced conversation inside the App will not cause it to be re-imported (unless `reimport_deleted` / `--reimport-deleted` is explicitly enabled).
  - Single-instance lock (`cli_sync_watch.lock`) and per-item atomic state persistence (`cli_import_map.json`).

## Requirements

- **Python 3.9+** (standard library only — zero `pip install` needed)
- **Antigravity Desktop App** & **`agy` CLI**

## Installation

### Windows (PowerShell)

```powershell
git clone https://github.com/Superboy234/antigravity-cli-sync.git
cd antigravity-cli-sync
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

### macOS / Linux

```bash
git clone https://github.com/Superboy234/antigravity-cli-sync.git
cd antigravity-cli-sync
chmod +x ./install.sh
./install.sh
```

The installer copies the plugin into `~/.gemini/config/plugins/cli-conversation-sync/` (including `scripts/`, `ui/`, `skills/`, and both `sidecars/sync/sidecar.json` and `sidecars/settings/sidecar.json` rendered with your resolved Python 3 executable). All files are staged first; if a step fails, the previous install is put back. To install somewhere else, pass `-PluginDir <path>` (`install.ps1`) or `--plugin-dir <path>` (`install.sh`), or set `AGY_SYNC_PLUGIN_DIR`.

After installing, open **Antigravity App → Plugins** and ensure **CLI Conversation Sync** (and both its `sync` and `settings` sidecars) is enabled (restart the App once if the newly added plugin or sidecar does not appear immediately).

## Opening the Settings Page

1. **Inside Antigravity App Settings Dialog (Automatic when local CDP is active)**:
   - Open Antigravity **Settings** (`Ctrl+,` / `Cmd+,`) → click **CLI Sync** in the left navigation menu.
   - Completely optional and zero-patch: uses loopback CDP only when present, silently backs off otherwise, and cleans up its DOM on sidecar shutdown. Pass `--no-settings-modal` (or set `AGY_DISABLE_SETTINGS_MODAL=1`) to disable, or `AGY_CDP_URL` / `AGY_CDP_PORT` to specify a custom loopback CDP endpoint.
2. **Inside Antigravity App Aux Pane (Official `sidecar://` Link)**:
   - Open the native auxiliary sidecar pane via **`sidecar://cli-conversation-sync/settings/`** (or ask your Antigravity agent to open the CLI Conversation Sync settings pane).
3. **Standalone Local Browser (Fallback)**:
   ```powershell
   python "$env:USERPROFILE\.gemini\config\plugins\cli-conversation-sync\scripts\settings_ui.py" --open
   ```
   ```bash
   python3 "$HOME/.gemini/config/plugins/cli-conversation-sync/scripts/settings_ui.py" --open
   ```
   Opens on `http://127.0.0.1:8765/` (or pass `--port <N>`). The server binds strictly to loopback (`127.0.0.1`) and enforces per-session CSRF token + same-origin verification on all writes and actions.

## Configuration (`~/.gemini/antigravity/cli_sync_config.json`)

The `sync` sidecar monitors `cli_sync_config.json` automatically and hot-reloads changes on its next cycle (typically within 0.5 seconds). You can edit it through the Settings UI, initialize defaults with `--init-config`, or edit it directly:

```json
{
  "schema_version": 1,
  "enabled": true,
  "interval": 3.0,
  "copy_brain": true,
  "auto_title": true,
  "hot_reload": true,
  "auto_mark_read": false,
  "inbox_auto_resolve": false,
  "sort_to_bottom": false,
  "sort_to_bottom_years": 10,
  "restore_display_timestamps": true,
  "archive_on_import": false,
  "import_tags": ["cli-sync"],
  "project_routing": "match",
  "dedicated_project_id": "",
  "fallback_unmatched_to_standalone": true,
  "include_active": false,
  "reimport_deleted": false,
  "filters": {
    "min_steps": 1,
    "exclude_non_interactive": false,
    "interaction_modes": [],
    "include_projects": [],
    "exclude_projects": [],
    "include_workspace_patterns": [],
    "exclude_workspace_patterns": [],
    "exclude_title_regex": [],
    "max_age_days": 0,
    "max_imported_total": 0
  }
}
```

### Configuration Reference

| Key | Default | Description |
| :--- | :--- | :--- |
| `enabled` | `true` | Master toggle. Set `false` to pause automatic imports without stopping the sidecar. |
| `interval` | `3.0` | Poll interval in seconds (`0.5`–`3600`). |
| `copy_brain` | `true` | Incrementally copy `brain/<cli_uuid>` artifacts/logs into `antigravity/brain/<app_uuid>`. |
| `auto_title` | `true` | Generate `[CLI · <folder>] <preview>` titles for untitled CLI sessions (such as `-p` runs). |
| `hot_reload` | `true` | Call inherited local `ConversationService` RPCs for instant sidebar & FTS updates. |
| `auto_mark_read` | `false` | Mark newly imported/updated CLI conversations as read automatically. |
| `inbox_auto_resolve` | `false` | Also write `inbox_resolved_at` so CLI chats collapse into the Inbox Resolved section. |
| `sort_to_bottom` | `false` | Shift cloned timestamps backwards so CLI chats sort below native App chats while preserving relative order. |
| `sort_to_bottom_years` | `10` | Year offset (`1`–`25`) used when `sort_to_bottom` is enabled. |
| `restore_display_timestamps` | `true` | When `sort_to_bottom` is active and the Settings Modal CDP bridge is connected, restores real relative time labels (`5m`, `2h`, `3d`, etc.) in the sidebar without affecting bottom sort order. |
| `archive_on_import` | `false` | Import CLI chats as archived (hidden from main sidebar; visible under **Archived Only** or `Ctrl+K`). |
| `import_tags` | `["cli-sync"]` | Tags written to `annotations.tags` on imported conversations. |
| `project_routing` | `"match"` | `"match"` (map by workspace URI), `"standalone"` (`outside-of-project` collapsible section), `"dedicated"` (route all to `dedicated_project_id`), or `"keep"`. |
| `dedicated_project_id` | `""` | Registered App project ID used when `project_routing` is `"dedicated"`. |
| `fallback_unmatched_to_standalone` | `true` | In `"match"` mode, routes unmatched `default-cli-project` chats to `"outside-of-project"` so they remain visible in the sidebar. |
| `include_active` | `false` | When `false`, skips CLI sessions holding an active OS lock or `-wal` file. |
| `reimport_deleted` | `false` | When `false`, never re-imports a conversation whose App clone was manually deleted. |
| `filters.min_steps` | `1` | Skip sessions with fewer than `N` steps. |
| `filters.exclude_non_interactive` | `false` | Skip non-interactive (`-p` / headless) CLI sessions. |
| `filters.interaction_modes` | `[]` | Explicit mode allowlist: `[]` (any), `[1]` (interactive only), or `[2]` (non-interactive only). |
| `filters.include_projects` / `exclude_projects` | `[]` | Allowlist / denylist matched against project IDs or project display names. |
| `filters.include_workspace_patterns` / `exclude_workspace_patterns` | `[]` | Case-insensitive `fnmatch` glob or substring rules against normalized workspace paths. |
| `filters.exclude_title_regex` | `[]` | Case-insensitive regex rules matched against title / preview text. The Settings UI refuses nested repetition such as `(a+)+`, which can hang the sync. |
| `filters.max_age_days` | `0` | Only import CLI conversations from the last `N` days (`0`–`3650`, `0` = unlimited). Existing copies stay until you run `--prune-filtered`. |
| `filters.max_imported_total` | `0` | Cap total imported CLI conversations kept in the App (`0`–`10000`, `0` = unlimited). Keeps the newest `N`: a newer conversation replaces the oldest App copy. Protected copies are never replaced but take up a place; the CLI databases stay untouched. |

## Manual CLI & Batch Actions

```powershell
# Preview eligible CLI conversations (read-only)
python scripts/cli_to_app_sync.py --dry-run

# Create default config file or inspect merged effective config
python scripts/cli_to_app_sync.py --init-config
python scripts/cli_to_app_sync.py --show-config

# Read-only health report without conversation names, e.g. after an App or CLI update (exit code 1 = needs attention)
python scripts/cli_to_app_sync.py --self-check

# Import with readability options enabled
python scripts/cli_to_app_sync.py --apply --auto-mark-read --sort-to-bottom --exclude-non-interactive

# One-click batch management on already-imported CLI conversations
python scripts/cli_to_app_sync.py --hide-imported          # Archive all imported CLI chats
python scripts/cli_to_app_sync.py --show-imported          # Unarchive all imported CLI chats
python scripts/cli_to_app_sync.py --mark-imported-read     # Mark all imported CLI chats read in place
python scripts/cli_to_app_sync.py --apply-sort-to-bottom --sort-to-bottom --sort-to-bottom-years 10
python scripts/cli_to_app_sync.py --restore-timestamps     # Revert sort-to-bottom to original CLI timestamps
python scripts/cli_to_app_sync.py --apply-existing --sync-archive

# Safe cleanup of already-imported App clones (never touches ~/.gemini/antigravity-cli/)
python scripts/cli_to_app_sync.py --preview-prune          # Read-only count of clones to prune / keep / protect
python scripts/cli_to_app_sync.py --prune-filtered         # Remove App clones not matching current filters (protects pinned/starred/diverged)
python scripts/cli_to_app_sync.py --remove-imported        # Remove all unprotected App clones (keeps tombstones to prevent re-import)
python scripts/cli_to_app_sync.py --prune-filtered --include-protected  # Explicitly include pinned/starred/diverged clones
```

All batch actions accept `--id <cli-uuid>` (repeatable) to target specific conversations.

## State, Action Queue & Logs

- Hot-reloaded config: `~/.gemini/antigravity/cli_sync_config.json`
- UI → Sidecar action requests: `~/.gemini/antigravity/cli_sync_action_request.json`, and `cli_sync_action_queue/` while that one is taken
- Sidecar live status: `~/.gemini/antigravity/cli_sync_status.json`
- Sync mapping state: `~/.gemini/antigravity/cli_import_map.json`
- Single-instance lock: `~/.gemini/antigravity/cli_sync_watch.lock`
- Sync sidecar logs: `~/.gemini/antigravity/sidecar_data/cli-conversation-sync/sync/logs/sidecar.log`
- Settings sidecar logs: `~/.gemini/antigravity/sidecar_data/cli-conversation-sync/settings/logs/sidecar.log`

## Running Tests

```powershell
python -X utf8 -m unittest discover -s tests -p "test_*.py"
```

The frontend tests run the UI scripts in Node and are skipped without it.

## Disclaimer

This is an independent community plugin and is not affiliated with or endorsed by Google. It operates only on your local `~/.gemini/` data directory and documented local sidecar interfaces, and never modifies the Antigravity application binaries.

## License

[MIT](LICENSE)
