# Changelog

## 1.3.0

The config file, import map and command line stay compatible with 1.2.0.

### Behaviour changes

- `max_imported_total` keeps the newest N conversations. Before, imports stopped silently once the limit was reached. The first pass after the update may therefore replace old App copies with newer conversations. Copies you continued in the App, pinned or starred, copies with artifacts edited in the App, and copies whose CLI original is gone, damaged or shorter, are never replaced.
- A config file that is already broken when the daemon starts pauses the sync, and actions that depend on it (`sync_now`, `apply_existing`, `apply_sort_to_bottom`, `prune_filtered`) are refused. Before, the defaults were used and everything was imported.
- A damaged import map stops the sync or is restored from its backup. Before, it counted as empty and every conversation was imported again.
- Copies without an intact CLI original, copies that cannot be read, and copies with artifacts edited in the App are protected from pruning.
- Only one process changes the App store at a time (`cli_sync_write.lock`). A manual run waits up to 20 seconds for the daemon and then exits with an error.
- The Settings dialog integration no longer tries the ports 9222 and 9223 on its own. Set `AGY_CDP_PORT` if your App does not write a `DevToolsActivePort` file.
- On Linux and macOS, workspace paths keep their leading `/`. Globs match with and without it.

### Added

- `--self-check`: a read-only health report without conversation names.
- Import limit and sync errors are shown in both settings views.
- `-PluginDir` / `--plugin-dir` and `AGY_SYNC_PLUGIN_DIR` choose another install directory.
- A queue for action requests, so two settings windows no longer overwrite each other's request.

### Fixed

- A conversation is published completely or not at all, and a failed update keeps the existing copy.
- Read-only, locked and busy CLI databases no longer hang the daemon or leave temporary files behind.
- A write-ahead log left by a crashed App no longer damages the updated copy.
- Messages, pins, renames and artifacts added in the App while the sync is working on a copy are kept.
- A copy that cannot be deleted right away is remembered in `cli_sync_leftovers.json` and deleted later, instead of piling up.
- An App that does not answer no longer holds up the sync for 8 seconds per conversation.
- Replacing a copy keeps the newest version of every artifact.
- A failed install puts the previous files back, and only a working Python 3.9+ is accepted.
- The settings page allows a direct sync 180 seconds instead of 30.
- The Settings dialog no longer takes away text while you are typing.
- Requests to the App never go through a proxy.
- Saving or resetting the settings keeps a copy of a config file that cannot be read (`cli_sync_config.json.unusable-<time>`), and changes nothing if that fails.
- The settings pages ignore outdated answers and do not run two writing actions at once.
- The Settings dialog bridge only talks to the App's own pages and detaches when a window navigates elsewhere.

### Faster

- Unchanged databases are no longer copied to be inspected, and results are remembered between passes.
