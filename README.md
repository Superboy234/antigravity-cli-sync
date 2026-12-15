# antigravity-cli-sync

An official-style **Antigravity Sidecar Plugin** that automatically syncs local `agy` CLI conversations into the **Antigravity Desktop App** sidebar and search index — with **zero external dependencies**, **no binary patching**, and **live hot reload (no App restart required)**.

## Features

- **Automatic Background Sync (Sidecar)**: Managed directly by Antigravity App — starts and stops with the App, with automatic restart on failure.
- **Instant Live Hot Reload**: Uses the sidecar's inherited local `product.v1.ConversationService` endpoint to load newly synced conversations directly into the running App sidebar and full-text search without restarting.
- **Atomic Hot-Replace for Continued CLI Sessions**: When you resume a CLI conversation and add more turns, the sidecar atomically loads a fresh snapshot with all new steps while preserving any `title`, `starred`, `pinned`, `archived`, `tags`, or `conversationGroupId` set in the App, then cleans up the stale snapshot.
- **Automatic Project Mapping**: Normalizes Windows/POSIX `file://` workspace URIs so CLI sessions created under `default-cli-project` automatically appear under your matching Antigravity App project.
- **Smart Auto-Titles**: Preserves existing CLI titles and synthesizes readable `[CLI · <folder>] <preview>` titles for non-interactive (`-p`) sessions.
- **Safety Guards Built In**:
  - Non-blocking OS lock probing (`LockFileEx` on Windows / `flock` on macOS & Linux) on `presence/<uuid>.lock` and `-wal` checks to skip actively running CLI sessions.
  - Crash-safe SQLite online `backup()` API for read snapshots.
  - **App-side divergence guard**: never overwrites a synced conversation if you opened or continued chatting in it inside the App.
  - **Respects manual deletion**: deleting a synced conversation inside the App will not cause it to be re-imported (unless `--reimport-deleted` is explicitly passed).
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

The installer copies the plugin into `~/.gemini/config/plugins/cli-conversation-sync/` and generates `sidecars/sync/sidecar.json` pointing to your resolved Python 3 executable.

After installing, open **Antigravity App → Plugins** and ensure **CLI Conversation Sync** (and its sidecar) is enabled (restart the App once if the newly added plugin does not appear immediately).

## Manual CLI Usage

You can also run the sync script directly for dry-runs or selective imports:

```powershell
# Preview eligible CLI conversations (read-only)
python scripts/cli_to_app_sync.py --dry-run

# Import the latest 3 completed CLI conversations once
python scripts/cli_to_app_sync.py --apply --limit 3 --copy-brain --auto-title

# Import a specific CLI conversation by UUID
python scripts/cli_to_app_sync.py --apply --id <cli-conversation-uuid> --copy-brain --auto-title

# Run as a standalone watcher (live hot reload activates automatically when LS env vars are present)
python scripts/cli_to_app_sync.py --watch --interval 3 --copy-brain --auto-title --hot-reload
```

### Useful Flags

| Flag | Description |
| :--- | :--- |
| `--dry-run` | Preview what would be cloned/updated without modifying any files (default when `--apply`/`--watch` is omitted). |
| `--apply` | Run a single sync pass and exit. |
| `--watch` | Run continuously as a background watcher / Antigravity Sidecar. |
| `--interval <sec>` | Polling interval in `--watch` mode (default: `3.0`). |
| `--copy-brain` | Incrementally copy `brain/<old_uuid>` logs and artifacts to `antigravity/brain/<app_uuid>`. |
| `--auto-title` | Generate `annotations/<app_uuid>.pbtxt` titles for untitled CLI sessions (such as `-p` runs). |
| `--hot-reload` | Use inherited `ANTIGRAVITY_LS_ADDRESS` & `ANTIGRAVITY_CSRF_TOKEN` to live-load new and updated conversations into the running App. |
| `--min-steps <N>` | Skip empty/trivial sessions with fewer than `N` steps (default: `1`). |
| `--keep-project` | Keep `default-cli-project` instead of matching workspace URIs to existing App projects. |
| `--reimport-deleted` | Re-import CLI sessions whose cloned App copy was manually deleted. |

## State & Logs

- Sync mapping state: `~/.gemini/antigravity/cli_import_map.json`
- Single-instance lock: `~/.gemini/antigravity/cli_sync_watch.lock`
- Sidecar logs: `~/.gemini/antigravity/sidecar_data/cli-conversation-sync/sync/logs/sidecar.log`

## Disclaimer

This is an independent community plugin and is not affiliated with or endorsed by Google. It operates only on your local `~/.gemini/` data directory and documented local sidecar interfaces, and never modifies the Antigravity application binaries.

## License

[MIT](LICENSE)
