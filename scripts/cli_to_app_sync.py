#!/usr/bin/env python3
"""Safe CLI -> App conversation clone-sync & live Sidecar daemon for Antigravity.

Features:
- Defaults to `--dry-run` (read-only preview) unless `--apply`, `--watch`, or a
  batch management action is passed.
- Hot-reloads `~/.gemini/antigravity/cli_sync_config.json` on file change
  (mtime/size check) without restarting the Sidecar; malformed JSON keeps the
  last valid configuration and never crashes the daemon.
- Readability & filtering controls:
  - Pre-import filters: `enabled`, `min_steps`, `exclude_non_interactive`,
    `interaction_modes`, `include_projects`, `exclude_projects`,
    `include_workspace_patterns`, `exclude_workspace_patterns`, `exclude_title_regex`.
  - App-native sidebar organization: `project_routing` (`match` / `standalone` /
    `dedicated` / `keep`), `archive_on_import`, `import_tags`, plus one-click
    batch actions (`--hide-imported`, `--show-imported`).
  - Configurable `auto_mark_read` (and optional `inbox_auto_resolve`), plus
    in-place `--mark-imported-read` for already-imported conversations.
  - Configurable `sort_to_bottom` (with configurable year offset), shifting
    cloned conversation timestamps losslessly while preserving exact relative
    ordering among CLI conversations and never touching source CLI databases.
- Safety guards built in:
  - Non-blocking OS lock probing (`LockFileEx` on Windows / `flock` on POSIX)
    on `presence/<uuid>.lock` and `-wal` checks to skip active CLI sessions.
  - Crash-safe SQLite online `backup()` API for read snapshots.
  - App-side divergence guard and manual deletion respect.
  - Atomic Hot-Replace for continued CLI sessions and timestamp updates.
  - Single-instance daemon lock and per-item atomic state persistence.
- Zero third-party dependencies (Python 3 standard library only).
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import datetime
import fnmatch
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Set, Tuple, TypeVar

from decode_proto_wire import (
    MIN_TIMESTAMP_EPOCH,
    parse_wire_fields,
    rewrite_length_delimited_fields,
    shift_nested_timestamp_fields,
    shift_step_payload_timestamps,
)

CONFIG_SCHEMA_VERSION = 1
CONFIG_FILENAME = "cli_sync_config.json"
ACTION_REQUEST_FILENAME = "cli_sync_action_request.json"
ACTION_QUEUE_DIRNAME = "cli_sync_action_queue"  # one file per request while the file above is taken
MAX_RECENT_ACTIONS = 32
STATUS_FILENAME = "cli_sync_status.json"
IMPORT_MAP_FILENAME = "cli_import_map.json"
CONFIG_GONE_GRACE_SECONDS = 0.3
# Actions that would apply the defaults to everything if the config file cannot be used
CONFIG_DEPENDENT_ACTIONS = frozenset({"sync_now", "apply_existing", "apply_sort_to_bottom", "prune_filtered"})
WRITE_LOCK_FILENAME = "cli_sync_write.lock"
WRITER_WAIT_SECONDS = 20.0
LEFTOVERS_FILENAME = "cli_sync_leftovers.json"  # App copies that could not be deleted yet
WATCH_LOCK_FILENAME = "cli_sync_watch.lock"

# Bounded I/O: every file and RPC response this script parses is capped so a corrupt or
# runaway input cannot exhaust memory. Real files are orders of magnitude smaller.
MAX_CONFIG_BYTES = 4 * 1024 * 1024  # 4 MiB (config + App project registry JSON)
MAX_PBTXT_BYTES = 2 * 1024 * 1024  # 2 MiB
MAX_IMPORT_MAP_BYTES = 32 * 1024 * 1024  # 32 MiB
STEP_UPDATE_BATCH_ROWS = 500
STEP_UPDATE_BATCH_BYTES = 8 * 1024 * 1024  # 8 MiB
MAX_ACTION_REQUEST_BYTES = 1024 * 1024  # 1 MiB
MAX_RPC_RESPONSE_BYTES = 16 * 1024 * 1024  # 16 MiB
MAX_PREVIEW_CHARS = 512
SQLITE_BACKUP_SECONDS = 2.0  # longest wait for a locked source, per attempt
_SQLITE_BUSY, _SQLITE_LOCKED = 5, 6  # sqlite3 exports these only since Python 3.11

SECONDS_PER_YEAR = 365 * 86400
MIN_SORT_YEARS = 1
MAX_SORT_YEARS = 25
DEFAULT_SORT_TO_BOTTOM_YEARS = 10

# Protobuf field numbers for timestamp synchronization in cloned conversation DBs
TRAJECTORY_CREATED_AT_FIELD = 2
STEP_PAYLOAD_METADATA_FIELD = 5
STEP_METADATA_TIMESTAMP_FIELDS: Set[int] = {1, 6, 7, 8, 22, 32}

VALID_PROJECT_ROUTING = ("match", "standalone", "dedicated", "keep")
VALID_INTERACTION_MODES = (0, 1, 2)
INTERACTION_MODE_NON_INTERACTIVE = 2
STANDALONE_PROJECT_ID = "outside-of-project"
DEFAULT_CLI_PROJECT_ID = "default-cli-project"

DEFAULT_CONFIG: Dict[str, Any] = {
    "schema_version": CONFIG_SCHEMA_VERSION,
    "enabled": True,
    "interval": 3.0,
    "copy_brain": True,
    "auto_title": True,
    "hot_reload": True,
    "auto_mark_read": False,
    "inbox_auto_resolve": False,
    "sort_to_bottom": False,
    "sort_to_bottom_years": DEFAULT_SORT_TO_BOTTOM_YEARS,
    "restore_display_timestamps": True,
    "archive_on_import": False,
    "import_tags": ["cli-sync"],
    "project_routing": "match",
    "dedicated_project_id": "",
    "fallback_unmatched_to_standalone": True,
    "include_active": False,
    "reimport_deleted": False,
    "filters": {
        "min_steps": 1,
        "exclude_non_interactive": False,
        "interaction_modes": [],
        "max_age_days": 0,
        "max_imported_total": 0,
        "include_projects": [],
        "exclude_projects": [],
        "include_workspace_patterns": [],
        "exclude_workspace_patterns": [],
        "exclude_title_regex": [],
    },
}

GENERIC_LEAF_DIRS = {
    "_agy",
    ".agy",
    "tmp",
    "temp",
    "work",
    "workspace",
    "scratch",
    "desktop",
    "documents",
}


def _now_utc_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _read_text_bounded(path: Path, *, max_bytes: int) -> str:
    """Read a UTF-8 text file (optional BOM stripped) of at most `max_bytes` bytes.

    Raises ValueError when the file is larger and UnicodeDecodeError when it is not UTF-8.
    The read is binary, so line endings are returned untouched. On Windows a concurrent
    atomic replace of the file surfaces as a transient PermissionError (sharing violation),
    which is retried with a short backoff before giving up.
    """
    attempts = 6 if os.name == "nt" else 1
    for attempt in range(attempts):
        try:
            with open(path, "rb") as fh:
                size = os.fstat(fh.fileno()).st_size
                if size > max_bytes:
                    raise ValueError(f"{path.name} exceeds the {max_bytes}-byte safety limit ({size} bytes)")
                raw = fh.read(max_bytes + 1)
            if len(raw) > max_bytes:
                raise ValueError(f"{path.name} exceeds the {max_bytes}-byte safety limit")
            return raw.decode("utf-8-sig")
        except PermissionError:
            if attempt >= attempts - 1:
                raise
            time.sleep(0.005 * (2**attempt))
    raise AssertionError("unreachable")  # pragma: no cover


def _read_text_prefix(path: Path, *, max_bytes: int) -> str:
    """Best-effort read of at most the first `max_bytes` bytes, decoded leniently.

    For metadata probes only: the result may be truncated, so it must never be written back.
    """
    with open(path, "rb") as fh:
        raw = fh.read(max_bytes)
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    return raw.decode("utf-8", errors="replace")


def _replace_with_retry(src: Path, dst: Path) -> None:
    """os.replace() that waits out a brief use by another process (Windows: reader, virus scan)."""
    for attempt in range(6):
        try:
            os.replace(str(src), str(dst))
            return
        except PermissionError:
            if attempt == 5:
                raise
            time.sleep(0.01 * (2**attempt))


def _atomic_write_text(path: Path, text: str, *, durable: bool = True) -> None:
    """Atomically replace `path` with UTF-8 `text` (LF newlines, no BOM).

    The text goes to a uniquely named sibling temp file, so concurrent writers (threads share a
    pid) never touch each other's file; it is fsync'ed before the swap so a power loss cannot
    leave a truncated file behind the new name. `durable=False` skips the fsync for files that
    are cheap to regenerate (the status heartbeat). The temp file is removed on any failure.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:12]}.tmp")
    # O_EXCL + default mode keeps the permissions an ordinary open() would give (umask applies).
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o666)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            if durable:
                fh.flush()
                os.fsync(fh.fileno())
        _replace_with_retry(tmp, path)
    except BaseException:
        try:
            os.unlink(str(tmp))
        except OSError:
            pass
        raise


def _atomic_write_json(path: Path, data: Any, *, durable: bool = True) -> None:
    _atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n", durable=durable)


def default_config() -> Dict[str, Any]:
    return copy.deepcopy(DEFAULT_CONFIG)


def _clean_str_list(val: Any, field_name: str, warnings: List[str]) -> List[str]:
    if val is None:
        return []
    if not isinstance(val, list):
        warnings.append(f"'{field_name}' must be a list of strings; using default")
        return []
    out: List[str] = []
    seen: Set[str] = set()
    for item in val:
        if not isinstance(item, str):
            warnings.append(f"ignoring non-string item in '{field_name}'")
            continue
        cleaned = item.strip()
        if cleaned and cleaned not in seen:
            out.append(cleaned)
            seen.add(cleaned)
    return out


def normalize_config(raw: Any) -> Tuple[Dict[str, Any], List[str]]:
    """Validate and merge raw JSON config onto DEFAULT_CONFIG safely."""
    cfg = default_config()
    warnings: List[str] = []
    if not isinstance(raw, dict):
        return cfg, ["config root must be a JSON object"]

    bool_keys = (
        "enabled",
        "copy_brain",
        "auto_title",
        "hot_reload",
        "auto_mark_read",
        "inbox_auto_resolve",
        "sort_to_bottom",
        "restore_display_timestamps",
        "archive_on_import",
        "fallback_unmatched_to_standalone",
        "include_active",
        "reimport_deleted",
    )
    for k in bool_keys:
        if k in raw:
            if isinstance(raw[k], bool):
                cfg[k] = raw[k]
            else:
                warnings.append(f"'{k}' must be boolean; using default {cfg[k]}")

    if "interval" in raw:
        v = raw["interval"]
        if isinstance(v, (int, float)) and not isinstance(v, bool) and 0.5 <= float(v) <= 3600.0:
            cfg["interval"] = float(v)
        else:
            warnings.append("'interval' must be a number between 0.5 and 3600; using default")

    if "sort_to_bottom_years" in raw:
        v = raw["sort_to_bottom_years"]
        if isinstance(v, int) and not isinstance(v, bool) and MIN_SORT_YEARS <= v <= MAX_SORT_YEARS:
            cfg["sort_to_bottom_years"] = v
        else:
            warnings.append(
                f"'sort_to_bottom_years' must be an integer in [{MIN_SORT_YEARS}, {MAX_SORT_YEARS}]; using default"
            )

    if "project_routing" in raw:
        v = raw["project_routing"]
        if isinstance(v, str) and v in VALID_PROJECT_ROUTING:
            cfg["project_routing"] = v
        else:
            warnings.append(
                f"'project_routing' must be one of {VALID_PROJECT_ROUTING}; using default 'match'"
            )

    if "dedicated_project_id" in raw:
        v = raw["dedicated_project_id"]
        if isinstance(v, str):
            cfg["dedicated_project_id"] = v.strip()
        elif v is None:
            cfg["dedicated_project_id"] = ""
        else:
            warnings.append("'dedicated_project_id' must be a string; using default")

    if "import_tags" in raw:
        cfg["import_tags"] = _clean_str_list(raw["import_tags"], "import_tags", warnings)

    raw_filters = raw.get("filters")
    if raw_filters is not None:
        if not isinstance(raw_filters, dict):
            warnings.append("'filters' must be a JSON object; using defaults")
        else:
            fcfg = cfg["filters"]
            if "min_steps" in raw_filters:
                v = raw_filters["min_steps"]
                if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
                    fcfg["min_steps"] = v
                else:
                    warnings.append("'filters.min_steps' must be a non-negative integer; using default")

            if "max_age_days" in raw_filters:
                v = raw_filters["max_age_days"]
                if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 3650:
                    fcfg["max_age_days"] = v
                else:
                    warnings.append("'filters.max_age_days' must be an integer in [0, 3650]; using default")

            if "max_imported_total" in raw_filters:
                v = raw_filters["max_imported_total"]
                if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 10000:
                    fcfg["max_imported_total"] = v
                else:
                    warnings.append("'filters.max_imported_total' must be an integer in [0, 10000]; using default")

            if "exclude_non_interactive" in raw_filters:
                v = raw_filters["exclude_non_interactive"]
                if isinstance(v, bool):
                    fcfg["exclude_non_interactive"] = v
                else:
                    warnings.append("'filters.exclude_non_interactive' must be boolean; using default")

            if "interaction_modes" in raw_filters:
                v = raw_filters["interaction_modes"]
                if v is None:
                    fcfg["interaction_modes"] = []
                elif isinstance(v, list):
                    modes: List[int] = []
                    for m in v:
                        if isinstance(m, int) and not isinstance(m, bool) and m in VALID_INTERACTION_MODES:
                            if m not in modes:
                                modes.append(m)
                        else:
                            warnings.append(f"ignoring invalid interaction mode: {m!r}")
                    fcfg["interaction_modes"] = modes
                else:
                    warnings.append("'filters.interaction_modes' must be a list of integers")

            for lk in (
                "include_projects",
                "exclude_projects",
                "include_workspace_patterns",
                "exclude_workspace_patterns",
                "exclude_title_regex",
            ):
                if lk in raw_filters:
                    fcfg[lk] = _clean_str_list(raw_filters[lk], f"filters.{lk}", warnings)

            # Pre-validate regex patterns so bad patterns warn once and never crash sync passes
            valid_regexes: List[str] = []
            for pat in fcfg["exclude_title_regex"]:
                try:
                    re.compile(pat, re.IGNORECASE)
                    valid_regexes.append(pat)
                except re.error as e:
                    warnings.append(f"invalid regex in 'filters.exclude_title_regex' ({pat!r}): {e}")
            fcfg["exclude_title_regex"] = valid_regexes

    cfg["schema_version"] = CONFIG_SCHEMA_VERSION
    return cfg, warnings


class HotConfigLoader:
    """Stat-based hot config loader resilient to missing or malformed JSON files.

    A broken file keeps the last valid configuration. If there is none yet, syncing is paused:
    the defaults would import everything although the user's file may say `enabled: false`.
    """

    def __init__(self, config_path: Path) -> None:
        self.config_path = config_path
        self._loaded_once = False
        self._last_stat: Optional[Tuple[int, int]] = None
        self._last_good_config: Dict[str, Any] = default_config()
        self._last_error: Optional[str] = None
        self._last_warnings: List[str] = []
        self._retry_read = False
        self.is_usable = True  # False while the file is broken and no valid version was ever read

    def _current_stat(self) -> Optional[Tuple[int, int]]:
        try:
            st = self.config_path.stat()
            return (st.st_mtime_ns, st.st_size)
        except FileNotFoundError:
            return None
        except OSError:
            return (-1, -1)  # there, but not accessible right now: not the same as "no config"

    def has_stat_changed(self) -> bool:
        if not self._loaded_once:
            return True
        return self._current_stat() != self._last_stat

    @property
    def current_config(self) -> Dict[str, Any]:
        return copy.deepcopy(self._last_good_config)

    @property
    def last_error(self) -> Optional[str]:
        return self._last_error

    def _keep_last_good(
        self, err: str, was_loaded: bool, quiet: bool
    ) -> Tuple[Dict[str, Any], bool, Optional[str]]:
        if not was_loaded:
            self._last_good_config["enabled"] = False
            self.is_usable = False
        if not quiet and err != self._last_error:
            state = "keeping last valid configuration" if was_loaded else "sync is paused until it is fixed"
            print(f"[WARN] {err}; {state}.", flush=True)
        self._last_error = err
        return copy.deepcopy(self._last_good_config), False, err

    def load_if_changed(self, *, quiet: bool = False) -> Tuple[Dict[str, Any], bool, Optional[str]]:
        """Reload config only when file stat changes.

        Returns `(effective_config, changed, error_message)`.
        """
        cur_stat = self._current_stat()
        if cur_stat is None and self._loaded_once and self._last_stat is not None:
            # Some editors save by deleting and renaming; without a file the defaults would apply
            time.sleep(CONFIG_GONE_GRACE_SECONDS)
            cur_stat = self._current_stat()
        if self._loaded_once and cur_stat == self._last_stat and not self._retry_read:
            return copy.deepcopy(self._last_good_config), False, self._last_error
        self._retry_read = False

        was_loaded = self._loaded_once
        prev_stat = self._last_stat
        self._loaded_once = True
        self._last_stat = cur_stat

        if cur_stat is None:
            self.is_usable = True
            changed = was_loaded and prev_stat is not None
            self._last_good_config = default_config()
            self._last_error = None
            self._last_warnings = []
            if changed and not quiet:
                print(
                    f"[CONFIG] Config file removed ({self.config_path}); reverted to defaults.",
                    flush=True,
                )
            return copy.deepcopy(self._last_good_config), changed, None

        try:
            raw_text = _read_text_bounded(self.config_path, max_bytes=MAX_CONFIG_BYTES)
            parsed = json.loads(raw_text)
        except Exception as e:
            err = f"Failed to parse {self.config_path.name}: {e}"
            # The file could not even be read (locked, AV scan, vanished mid-swap): its stat may
            # never change again, so re-attempt on the next call instead of caching the failure.
            self._retry_read = isinstance(e, OSError)
            return self._keep_last_good(err, was_loaded, quiet)

        if not isinstance(parsed, dict):
            err = f"Invalid {self.config_path.name}: root must be a JSON object"
            return self._keep_last_good(err, was_loaded, quiet)

        cfg, warnings = normalize_config(parsed)
        changed = (not was_loaded) or (cfg != self._last_good_config) or (self._last_error is not None)
        self._last_good_config = cfg
        self.is_usable = True
        self._last_error = None
        self._last_warnings = warnings
        if not quiet:
            for w in warnings:
                print(f"[WARN] Config: {w}", flush=True)
            if was_loaded and changed:
                print(
                    f"[CONFIG] Hot-reloaded {self.config_path.name} | "
                    f"enabled={cfg['enabled']} | routing={cfg['project_routing']} | "
                    f"archive={cfg['archive_on_import']} | auto_read={cfg['auto_mark_read']} | "
                    f"sort_bottom={cfg['sort_to_bottom']}({cfg['sort_to_bottom_years']}y) | "
                    f"excl_non_int={cfg['filters']['exclude_non_interactive']}",
                    flush=True,
                )
        return copy.deepcopy(self._last_good_config), changed, None


def merge_cli_overrides(base_cfg: Dict[str, Any], args: argparse.Namespace) -> Dict[str, Any]:
    """Overlay explicit CLI flags (non-None) on top of loaded config."""
    cfg = copy.deepcopy(base_cfg)
    fcfg = cfg["filters"]

    direct_keys = (
        "enabled",
        "interval",
        "copy_brain",
        "auto_title",
        "hot_reload",
        "auto_mark_read",
        "inbox_auto_resolve",
        "sort_to_bottom",
        "sort_to_bottom_years",
        "restore_display_timestamps",
        "archive_on_import",
        "project_routing",
        "dedicated_project_id",
        "fallback_unmatched_to_standalone",
        "include_active",
        "reimport_deleted",
    )
    for k in direct_keys:
        val = getattr(args, k, None)
        if val is not None:
            cfg[k] = val

    # Legacy --keep-project compatibility
    if getattr(args, "keep_project", False) and getattr(args, "project_routing", None) is None:
        cfg["project_routing"] = "keep"

    if getattr(args, "no_import_tags", False):
        cfg["import_tags"] = []
    elif getattr(args, "import_tags", None) is not None:
        cfg["import_tags"] = [t.strip() for t in args.import_tags if t and t.strip()]

    if getattr(args, "min_steps", None) is not None:
        fcfg["min_steps"] = max(0, int(args.min_steps))
    if getattr(args, "max_age_days", None) is not None:
        fcfg["max_age_days"] = max(0, min(3650, int(args.max_age_days)))
    if getattr(args, "max_imported_total", None) is not None:
        fcfg["max_imported_total"] = max(0, min(10000, int(args.max_imported_total)))
    if getattr(args, "exclude_non_interactive", None) is not None:
        fcfg["exclude_non_interactive"] = bool(args.exclude_non_interactive)

    # Re-clamp numeric values in case CLI supplied out-of-range numbers
    cfg["interval"] = max(0.5, min(3600.0, float(cfg["interval"])))
    cfg["sort_to_bottom_years"] = max(
        MIN_SORT_YEARS, min(MAX_SORT_YEARS, int(cfg["sort_to_bottom_years"]))
    )
    return cfg


def normalize_uri_to_path(uri: str) -> Optional[str]:
    """Normalize all 3 Antigravity Windows file:// URI variants to lowercase POSIX path."""
    if not uri:
        return None
    s = uri.strip()
    # "file:///c:/x" leaves "/c:/x", fixed below; on Linux and macOS the leading slash belongs to the path
    rest = s[7:] if s.lower().startswith("file://") else s
    rest = urllib.parse.unquote(rest)
    rest = rest.replace("\\", "/")
    if rest.startswith("/") and len(rest) >= 3 and rest[2] == ":":
        rest = rest[1:]
    rest = rest.rstrip("/")
    return rest.lower() if rest else None


def extract_folder_tag(uris: List[str]) -> str:
    """Pick a concise, recognizable folder label from workspace URIs for auto titles."""
    for uri in uris:
        norm = normalize_uri_to_path(uri)
        if not norm:
            continue
        s = uri.strip()
        if s.lower().startswith("file:///"):
            raw = s[8:]
        elif s.lower().startswith("file://"):
            raw = s[7:]
        else:
            raw = s
        raw = urllib.parse.unquote(raw).replace("\\", "/").rstrip("/")
        parts = [p for p in raw.split("/") if p and not (len(p) == 2 and p[1] == ":")]
        if not parts:
            continue
        if len(parts) <= 2 and parts[0].lower() == "users":
            continue
        leaf = parts[-1]
        if leaf.lower() in GENERIC_LEAF_DIRS and len(parts) >= 2:
            leaf = parts[-2]
        if leaf.lower() in GENERIC_LEAF_DIRS or len(leaf) <= 1:
            continue
        return leaf[:28]
    return ""


def _load_project_json(path: Path) -> Optional[Dict[str, Any]]:
    """Return an App project registry file as a dict, or None when unreadable/oversized/not an object."""
    try:
        obj = json.loads(_read_text_bounded(path, max_bytes=MAX_CONFIG_BYTES))
    except Exception:
        return None
    return obj if isinstance(obj, dict) else None


def _project_id_and_name(obj: Dict[str, Any], path: Path) -> Tuple[str, str]:
    raw_id = obj.get("id")
    pid = raw_id if isinstance(raw_id, str) and raw_id else path.stem
    raw_name = obj.get("name")
    pname = raw_name if isinstance(raw_name, str) and raw_name else pid
    return pid, pname


def load_app_projects(projects_dir: Path) -> List[Tuple[str, str, str]]:
    """Return list of (normalized_folder_path, project_id, project_name), longest path first."""
    entries: List[Tuple[str, str, str]] = []
    if not projects_dir.exists():
        return entries
    for p in projects_dir.glob("*.json"):
        obj = _load_project_json(p)
        if obj is None:
            continue
        pid, pname = _project_id_and_name(obj, p)
        if pid in (DEFAULT_CLI_PROJECT_ID, STANDALONE_PROJECT_ID):
            continue
        proj_res = obj.get("projectResources")
        resources = proj_res.get("resources") if isinstance(proj_res, dict) else None
        if not isinstance(resources, list):
            continue
        for r in resources:
            if not isinstance(r, dict):
                continue
            for key in ("gitFolder", "localFolder", "folder"):
                sub = r.get(key)
                if isinstance(sub, dict) and isinstance(sub.get("folderUri"), str) and sub["folderUri"]:
                    norm = normalize_uri_to_path(sub["folderUri"])
                    if norm:
                        entries.append((norm, pid, pname))
            if isinstance(r.get("folderUri"), str) and r["folderUri"]:
                norm = normalize_uri_to_path(r["folderUri"])
                if norm:
                    entries.append((norm, pid, pname))
    entries.sort(key=lambda x: len(x[0]), reverse=True)
    return entries


def load_project_name_map(projects_dir: Path) -> Dict[str, str]:
    """Return {project_id: project_name} for registered App projects plus built-in buckets."""
    names: Dict[str, str] = {
        STANDALONE_PROJECT_ID: "Standalone",
        DEFAULT_CLI_PROJECT_ID: DEFAULT_CLI_PROJECT_ID,
    }
    if not projects_dir.exists():
        return names
    for p in projects_dir.glob("*.json"):
        obj = _load_project_json(p)
        if obj is None:
            continue
        pid, pname = _project_id_and_name(obj, p)
        names[pid] = pname
    return names


def match_project_for_uris(
    uris: List[str], projects: List[Tuple[str, str, str]]
) -> Optional[Tuple[str, str]]:
    for uri in uris:
        norm = normalize_uri_to_path(uri)
        if not norm:
            continue
        for proj_path, pid, pname in projects:
            if norm == proj_path or norm.startswith(proj_path + "/"):
                return pid, pname
    return None


def resolve_target_project(
    *,
    orig_proj: Optional[str],
    uris: List[str],
    proj_list: List[Tuple[str, str, str]],
    project_routing: str,
    dedicated_project_id: str,
    fallback_unmatched_to_standalone: bool,
    existing_target_project_id: Optional[str] = None,
    prefer_existing: bool = True,
) -> Tuple[Optional[str], str, bool]:
    """Resolve target project ID according to `project_routing`.

    Returns `(target_project_id, label_for_log, was_remapped)`.
    """
    if prefer_existing and existing_target_project_id:
        return existing_target_project_id, f"kept:{existing_target_project_id[:12]}", False

    if project_routing == "keep":
        return orig_proj, orig_proj or "(none)", False

    if project_routing == "standalone":
        remapped = orig_proj != STANDALONE_PROJECT_ID
        return STANDALONE_PROJECT_ID, "standalone", remapped

    if project_routing == "dedicated":
        target = dedicated_project_id.strip() if dedicated_project_id else STANDALONE_PROJECT_ID
        if not target:
            target = STANDALONE_PROJECT_ID
        remapped = orig_proj != target
        return target, f"dedicated:{target[:12]}", remapped

    # Default: "match"
    if orig_proj in (None, "", DEFAULT_CLI_PROJECT_ID):
        matched = match_project_for_uris(uris, proj_list)
        if matched:
            return matched[0], f"mapped:{matched[0][:8]}..", True
        if fallback_unmatched_to_standalone:
            return STANDALONE_PROJECT_ID, "standalone(fallback)", orig_proj != STANDALONE_PROJECT_ID
    return orig_proj, orig_proj or "(none)", False


def _match_workspace_pattern(norm_path: str, pattern: str) -> bool:
    pat = pattern.strip().replace("\\", "/").lower()
    if not pat:
        return False
    if any(ch in pat for ch in ("*", "?", "[")):
        # Patterns written before Linux and macOS paths kept their leading slash still have to match
        return fnmatch.fnmatch(norm_path, pat) or (
            norm_path.startswith("/") and fnmatch.fnmatch(norm_path[1:], pat)
        )
    return pat in norm_path


def evaluate_filters(
    *,
    filters_cfg: Dict[str, Any],
    steps: int,
    interaction_mode: Optional[int],
    uris: List[str],
    orig_proj: Optional[str],
    target_proj: Optional[str],
    project_names: Dict[str, str],
    title_candidates: Sequence[str],
    source_ts_sec: int = 0,
    now_sec: Optional[int] = None,
) -> Optional[str]:
    """Return None if conversation passes all filters, or a short reason string if excluded."""
    min_steps = int(filters_cfg.get("min_steps", 1))
    if steps < min_steps:
        return "min_steps"

    if filters_cfg.get("exclude_non_interactive") and interaction_mode == INTERACTION_MODE_NON_INTERACTIVE:
        return "non_interactive"

    allowed_modes = filters_cfg.get("interaction_modes") or []
    if allowed_modes:
        if interaction_mode is None or interaction_mode not in allowed_modes:
            return "interaction_mode"

    max_age_days = int(filters_cfg.get("max_age_days", 0) or 0)
    if max_age_days > 0 and source_ts_sec > 0:
        cur_now = int(time.time()) if now_sec is None else int(now_sec)
        if (cur_now - int(source_ts_sec)) > max_age_days * 86400:
            return "max_age"

    norm_paths = [p for p in (normalize_uri_to_path(u) for u in uris) if p]

    excl_ws = filters_cfg.get("exclude_workspace_patterns") or []
    if excl_ws and any(_match_workspace_pattern(p, pat) for p in norm_paths for pat in excl_ws):
        return "exclude_workspace"

    incl_ws = filters_cfg.get("include_workspace_patterns") or []
    if incl_ws:
        if not any(_match_workspace_pattern(p, pat) for p in norm_paths for pat in incl_ws):
            return "include_workspace"

    proj_tokens: Set[str] = set()
    for pid in (orig_proj, target_proj):
        if pid:
            proj_tokens.add(pid.lower())
            pname = project_names.get(pid)
            if pname:
                proj_tokens.add(pname.lower())

    excl_projs = {p.lower() for p in (filters_cfg.get("exclude_projects") or []) if p}
    if excl_projs and (proj_tokens & excl_projs):
        return "exclude_project"

    incl_projs = {p.lower() for p in (filters_cfg.get("include_projects") or []) if p}
    if incl_projs and not (proj_tokens & incl_projs):
        return "include_project"

    excl_regexes = filters_cfg.get("exclude_title_regex") or []
    if excl_regexes:
        non_empty_titles = [t for t in title_candidates if t]
        for pat in excl_regexes:
            try:
                rx = re.compile(pat, re.IGNORECASE)
            except re.error:
                continue
            if any(rx.search(t) for t in non_empty_titles):
                return "exclude_title"

    return None


def parse_metadata_blob(blob: bytes) -> Tuple[Optional[str], List[str], Optional[int]]:
    """Extract (project_id f18, workspace_uris f1.f1 & f7, interaction_mode f25)."""
    project_id = None
    uris: List[str] = []
    interaction_mode = None
    try:
        for fn, wt, val in parse_wire_fields(blob):
            if fn == 18 and wt == 2:
                project_id = val.decode("utf-8", errors="ignore")
            elif fn == 7 and wt == 2:
                u = val.decode("utf-8", errors="ignore")
                if u:
                    uris.append(u)
            elif fn == 1 and wt == 2:
                try:
                    for sfn, swt, sval in parse_wire_fields(val):
                        if sfn == 1 and swt == 2:
                            u = sval.decode("utf-8", errors="ignore")
                            if u:
                                uris.append(u)
                except ValueError:
                    pass
            elif fn == 25 and wt == 0:
                interaction_mode = val
    except ValueError:
        pass
    return project_id, list(dict.fromkeys(uris)), interaction_mode


_WIN32_KERNEL32: Any = None


def _get_win32_kernel32() -> Any:
    """Return kernel32 with explicit prototypes for the lock APIs (configured once).

    Without argtypes ctypes passes every Python int as a 32-bit C int, which silently truncates
    pointer-sized HANDLE values on 64-bit Windows.
    """
    global _WIN32_KERNEL32
    if _WIN32_KERNEL32 is not None:
        return _WIN32_KERNEL32
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.LockFileEx.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    k32.LockFileEx.restype = wintypes.BOOL
    k32.UnlockFileEx.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    k32.UnlockFileEx.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    _WIN32_KERNEL32 = k32
    return k32


def _is_lock_file_held(lock_path: Path) -> bool:
    """Non-blocking probe to check whether another process holds an OS lock on `.lock`."""
    if not lock_path.exists():
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        GENERIC_READ = 0x80000000
        GENERIC_WRITE = 0x40000000
        FILE_SHARE_READ = 0x00000001
        FILE_SHARE_WRITE = 0x00000002
        FILE_SHARE_DELETE = 0x00000004
        OPEN_EXISTING = 3
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
        LOCKFILE_FAIL_IMMEDIATELY = 0x00000001
        LOCKFILE_EXCLUSIVE_LOCK = 0x00000002

        class OVERLAPPED(ctypes.Structure):
            _fields_ = [
                ("Internal", ctypes.c_void_p),
                ("InternalHigh", ctypes.c_void_p),
                ("Offset", wintypes.DWORD),
                ("OffsetHigh", wintypes.DWORD),
                ("hEvent", wintypes.HANDLE),
            ]

        k32 = _get_win32_kernel32()
        handle = k32.CreateFileW(
            str(lock_path),
            GENERIC_READ | GENERIC_WRITE,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            None,
            OPEN_EXISTING,
            0,
            None,
        )
        if handle == INVALID_HANDLE_VALUE:
            return True
        try:
            ov = OVERLAPPED()
            ok = k32.LockFileEx(
                handle,
                LOCKFILE_EXCLUSIVE_LOCK | LOCKFILE_FAIL_IMMEDIATELY,
                0,
                1,
                0,
                ctypes.byref(ov),
            )
            if not ok:
                return True
            k32.UnlockFileEx(handle, 0, 1, 0, ctypes.byref(ov))
            return False
        finally:
            k32.CloseHandle(handle)
    else:
        import fcntl

        try:
            with open(lock_path, "rb") as fh:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    return False
                except BlockingIOError:
                    return True
        except OSError:
            return True


class SingleInstanceLock:
    """Exclusive, crash-safe OS file lock (released by the kernel when the holder dies).

    Guards the single `--watch` daemon; also usable as a context manager for short critical
    sections (waits up to 5 s, then raises TimeoutError).
    """

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._handle: Any = None

    def _try_acquire(self) -> bool:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            GENERIC_READ = 0x80000000
            GENERIC_WRITE = 0x40000000
            FILE_SHARE_READ = 0x00000001
            FILE_SHARE_WRITE = 0x00000002
            FILE_SHARE_DELETE = 0x00000004
            OPEN_ALWAYS = 4
            INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
            LOCKFILE_FAIL_IMMEDIATELY = 0x00000001
            LOCKFILE_EXCLUSIVE_LOCK = 0x00000002

            class OVERLAPPED(ctypes.Structure):
                _fields_ = [
                    ("Internal", ctypes.c_void_p),
                    ("InternalHigh", ctypes.c_void_p),
                    ("Offset", wintypes.DWORD),
                    ("OffsetHigh", wintypes.DWORD),
                    ("hEvent", wintypes.HANDLE),
                ]

            k32 = _get_win32_kernel32()
            h = k32.CreateFileW(
                str(self.lock_path),
                GENERIC_READ | GENERIC_WRITE,
                FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                None,
                OPEN_ALWAYS,
                0,
                None,
            )
            if h == INVALID_HANDLE_VALUE:
                return False
            ov = OVERLAPPED()
            ok = k32.LockFileEx(
                h,
                LOCKFILE_EXCLUSIVE_LOCK | LOCKFILE_FAIL_IMMEDIATELY,
                0,
                1,
                0,
                ctypes.byref(ov),
            )
            if not ok:
                k32.CloseHandle(h)
                return False
            self._handle = (k32, h, ov)
            return True
        else:
            import fcntl

            fh = open(self.lock_path, "a+b")
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                fh.close()
                return False
            self._handle = fh
            return True

    def acquire(
        self,
        wait_seconds: float = 0.0,
        poll_interval: float = 0.25,
        stop_check: Optional[Callable[[], bool]] = None,
    ) -> bool:
        """Acquire exclusive lock, optionally waiting up to `wait_seconds` for handoff."""
        if self._try_acquire():
            return True
        if wait_seconds <= 0:
            return False
        deadline = time.monotonic() + float(wait_seconds)
        sleep_step = max(0.02, float(poll_interval))
        while time.monotonic() < deadline:
            if stop_check is not None and stop_check():
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(sleep_step, remaining))
            if stop_check is not None and stop_check():
                return False
            if self._try_acquire():
                return True
        return False

    def release(self) -> None:
        if not self._handle:
            return
        if os.name == "nt":
            import ctypes

            k32, h, ov = self._handle
            try:
                k32.UnlockFileEx(h, 0, 1, 0, ctypes.byref(ov))
            except Exception:
                pass
            try:
                k32.CloseHandle(h)
            except Exception:
                pass
        else:
            import fcntl

            try:
                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            try:
                self._handle.close()
            except Exception:
                pass
        self._handle = None

    def __enter__(self) -> "SingleInstanceLock":
        if not self.acquire(wait_seconds=5.0, poll_interval=0.05):
            raise TimeoutError(f"Timed out acquiring lock: {self.lock_path}")
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self.release()


class SyncBusyError(RuntimeError):
    """Another process is changing the App store right now; nothing was changed."""


@contextlib.contextmanager
def _only_writer(app_dir: Path) -> Iterator[None]:
    """Hold the write lock for one pass or action.

    Each writer loads the import map, works, and saves it. Two at the same time (a manual run
    beside the daemon) import the same conversation twice, and one of them loses its entries.
    """
    lock = SingleInstanceLock(app_dir / WRITE_LOCK_FILENAME)
    if not lock.acquire(wait_seconds=WRITER_WAIT_SECONDS):
        raise SyncBusyError("Another sync is still running; nothing was changed. Please try again later.")
    try:
        yield
    finally:
        lock.release()


def is_conversation_locked(presence_dir: Path, conv_id: str) -> bool:
    return _is_lock_file_held(presence_dir / f"{conv_id}.lock")


def is_desktop_app_running() -> bool:
    if os.name != "nt":
        return False
    try:
        out = subprocess.check_output(
            ["tasklist", "/FI", "IMAGENAME eq Antigravity.exe", "/NH"],
            stderr=subprocess.DEVNULL,
        )
        return b"antigravity.exe" in out.lower()
    except Exception:
        return False


def load_cli_previews(cli_summary_db: Path) -> Dict[str, Tuple[str, str]]:
    """Return {conversation_id: (title, preview)} from a safe temporary snapshot."""
    res: Dict[str, Tuple[str, str]] = {}
    if not cli_summary_db.exists():
        return res
    try:
        rows = _query_sqlite(
            cli_summary_db,
            lambda con: con.execute(
                "SELECT conversation_id, SUBSTR(COALESCE(title, ''), 1, ?), "
                "SUBSTR(COALESCE(preview, ''), 1, ?) FROM conversation_summaries",
                (MAX_PREVIEW_CHARS, MAX_PREVIEW_CHARS),
            ).fetchall(),
            prefix="agy_sync_sum_",
            snapshot=sqlite_safe_backup,
        )
    except Exception:
        return res
    for cid, title, preview in rows:
        res[cid] = (title, preview)
    return res


def _is_permanent_sqlite_error(exc: BaseException) -> bool:
    """True for damage that only a changed file can cure (not for locks or busy files)."""
    if not isinstance(exc, sqlite3.DatabaseError):
        return False
    return not isinstance(exc, sqlite3.OperationalError) or "no such" in str(exc)


def escape_pbtxt_string(s: str) -> str:
    cleaned = " ".join(s.replace("\r", " ").replace("\n", " ").split())
    cleaned = cleaned.replace("\\", "\\\\").replace('"', '\\"')
    return cleaned


def _unescape_pbtxt_string(raw: str) -> str:
    """Unescape protobuf text-format string literals including octal UTF-8 sequences."""
    out: List[str] = []
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch == "\\" and i + 1 < n:
            nxt = raw[i + 1]
            if nxt == "n":
                out.append("\n")
                i += 2
            elif nxt == "r":
                out.append("\r")
                i += 2
            elif nxt == "t":
                out.append("\t")
                i += 2
            elif nxt in ('"', "'", "\\"):
                out.append(nxt)
                i += 2
            elif nxt in "01234567":
                byte_buf = bytearray()
                while i + 1 < n and raw[i] == "\\" and raw[i + 1] in "01234567":
                    m = re.match(r"[0-7]{1,3}", raw[i + 1 : i + 4])
                    if not m:
                        break
                    byte_buf.append(int(m.group(0), 8) & 0xFF)
                    i += 1 + len(m.group(0))
                out.append(byte_buf.decode("utf-8", errors="replace"))
            else:
                out.append(nxt)
                i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


_PBTXT_FIELD_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _scan_pbtxt_entries(txt: str) -> List[Tuple[str, str, str]]:
    """Tokenize top-level protobuf text-format fields (single-line or multi-line).

    Returns list of `(field_name, raw_value_slice, full_entry_text)` without being
    fooled by keywords embedded inside quoted string literals or nested messages.
    """
    entries: List[Tuple[str, str, str]] = []
    n = len(txt)
    pos = 0

    def _skip_ws_and_comments(idx: int) -> int:
        while idx < n:
            ch = txt[idx]
            if ch in " \t\r\n,;":
                idx += 1
            elif ch == "#":
                nl = txt.find("\n", idx)
                idx = n if nl == -1 else nl + 1
            else:
                break
        return idx

    def _scan_quoted(idx: int) -> int:
        quote = txt[idx]
        idx += 1
        while idx < n:
            ch = txt[idx]
            if ch == "\\" and idx + 1 < n:
                idx += 2
            elif ch == quote:
                return idx + 1
            else:
                idx += 1
        return n

    def _scan_block(idx: int) -> int:
        open_ch = txt[idx]
        close_ch = "}" if open_ch == "{" else ">"
        depth = 0
        while idx < n:
            ch = txt[idx]
            if ch in ('"', "'"):
                idx = _scan_quoted(idx)
                continue
            if ch == "#":
                nl = txt.find("\n", idx)
                idx = n if nl == -1 else nl + 1
                continue
            if ch == open_ch:
                depth += 1
            elif ch == close_ch:
                depth -= 1
                if depth == 0:
                    return idx + 1
            idx += 1
        return n

    while True:
        pos = _skip_ws_and_comments(pos)
        if pos >= n:
            break
        entry_start = pos
        if txt[pos] == "[":
            end_br = txt.find("]", pos)
            if end_br == -1:
                break
            field_name = txt[pos : end_br + 1]
            pos = end_br + 1
        else:
            m = _PBTXT_FIELD_NAME_RE.match(txt, pos)
            if not m:
                # Skip unrecognized token to guarantee progress
                pos += 1
                continue
            field_name = m.group(0)
            pos += len(field_name)

        pos = _skip_ws_and_comments(pos)
        if pos < n and txt[pos] == ":":
            pos += 1
            pos = _skip_ws_and_comments(pos)
        if pos >= n:
            break

        val_start = pos
        if txt[pos] in ('"', "'"):
            while pos < n and txt[pos] in ('"', "'"):
                pos = _scan_quoted(pos)
                nxt = _skip_ws_and_comments(pos)
                if nxt < n and txt[nxt] in ('"', "'"):
                    pos = nxt
                else:
                    break
            val_end = pos
        elif txt[pos] in ("{", "<"):
            pos = _scan_block(pos)
            val_end = pos
        elif txt[pos] == "[":
            # Repeated list literal [...]
            depth = 0
            while pos < n:
                ch = txt[pos]
                if ch in ('"', "'"):
                    pos = _scan_quoted(pos)
                    continue
                if ch == "[":
                    depth += 1
                elif ch == "]":
                    depth -= 1
                    if depth == 0:
                        pos += 1
                        break
                pos += 1
            val_end = pos
        else:
            while pos < n and txt[pos] not in " \t\r\n,;#":
                pos += 1
            val_end = pos

        raw_val = txt[val_start:val_end]
        full_entry = txt[entry_start:val_end].strip()
        entries.append((field_name, raw_val, full_entry))

    return entries


def _extract_pbtxt_quoted_str(raw_val: str) -> Optional[str]:
    """Decode one or more adjacent quoted prototext string literals."""
    parts: List[str] = []
    i = 0
    n = len(raw_val)
    while i < n:
        while i < n and raw_val[i] in " \t\r\n":
            i += 1
        if i >= n:
            break
        quote = raw_val[i]
        if quote not in ('"', "'"):
            return None
        i += 1
        start = i
        while i < n:
            if raw_val[i] == "\\" and i + 1 < n:
                i += 2
            elif raw_val[i] == quote:
                break
            else:
                i += 1
        if i >= n or raw_val[i] != quote:
            return None
        parts.append(_unescape_pbtxt_string(raw_val[start:i]))
        i += 1
    return "".join(parts) if parts else ""


def read_title_from_pbtxt(pbtxt_path: Path) -> Optional[str]:
    meta = read_pbtxt_metadata(pbtxt_path)
    title = meta.get("title")
    return title if isinstance(title, str) else None


def read_pbtxt_metadata(pbtxt_path: Path) -> Dict[str, Any]:
    """Parse known fields from single-line or multi-line `.pbtxt` without losing unknown ones."""
    if not pbtxt_path.exists():
        return {}
    try:
        return _parse_pbtxt_metadata(_read_text_prefix(pbtxt_path, max_bytes=MAX_PBTXT_BYTES))
    except Exception:
        return {}


def _parse_pbtxt_metadata(txt: str) -> Dict[str, Any]:
    info: Dict[str, Any] = {}
    tags: List[str] = []
    for field, raw_val, _full in _scan_pbtxt_entries(txt):
        if field == "title":
            s = _extract_pbtxt_quoted_str(raw_val)
            if s is not None:
                info["title"] = s
        elif field in ("archived", "pinned", "starred", "marked_as_unread"):
            low = raw_val.strip().lower()
            if low in ("true", "1"):
                info[field] = True
            elif low in ("false", "0"):
                info[field] = False
        elif field == "conversation_group_id":
            s = _extract_pbtxt_quoted_str(raw_val)
            if s is not None:
                info["conversationGroupId"] = s
        elif field == "tags":
            s = _extract_pbtxt_quoted_str(raw_val)
            if s:
                tags.append(s)
        elif field in ("last_user_view_time", "inbox_resolved_at"):
            sec_m = re.search(r"\bseconds\s*:\s*(\d+)", raw_val)
            if sec_m:
                key = "last_user_view_time_sec" if field == "last_user_view_time" else "inbox_resolved_at_sec"
                info[key] = int(sec_m.group(1))

    if tags:
        info["tags"] = list(dict.fromkeys(tags))
    return info


def patch_pbtxt_file(
    pbtxt_path: Path,
    *,
    title: Optional[str] = None,
    last_user_view_sec: Optional[int] = None,
    clear_marked_as_unread: bool = False,
    inbox_resolved_sec: Optional[int] = None,
    archived: Optional[bool] = None,
    add_tags: Optional[List[str]] = None,
    base_text: Optional[str] = None,
) -> None:
    """Update selected fields in a single-line or multi-line `.pbtxt` file while preserving all others.

    Raises (OSError / ValueError) and leaves the file untouched when an existing file cannot be
    read in full: rewriting from a partial or empty view would silently drop the App's own fields.
    A caller that already read the current content passes it as `base_text`.
    """
    txt = base_text or ""
    if base_text is None and pbtxt_path.exists():
        txt = _read_text_bounded(pbtxt_path, max_bytes=MAX_PBTXT_BYTES).replace("\r\n", "\n")

    entries = _scan_pbtxt_entries(txt)
    existing_tags: List[str] = []
    if add_tags:
        for field, raw_val, _full in entries:
            if field == "tags":
                s = _extract_pbtxt_quoted_str(raw_val)
                if s:
                    existing_tags.append(s)

    drop_fields: Set[str] = set()
    if title is not None:
        drop_fields.add("title")
    if last_user_view_sec is not None:
        drop_fields.add("last_user_view_time")
    if clear_marked_as_unread:
        drop_fields.add("marked_as_unread")
    if inbox_resolved_sec is not None:
        drop_fields.add("inbox_resolved_at")
    if archived is not None:
        drop_fields.add("archived")
    if add_tags:
        drop_fields.add("tags")

    kept_lines: List[str] = [full for field, _raw_val, full in entries if field not in drop_fields]

    if title is not None:
        kept_lines.insert(0, f'title:"{escape_pbtxt_string(title)}"')
    if archived is True:
        kept_lines.append("archived:true")
    if add_tags:
        merged_tags = list(dict.fromkeys(existing_tags + [t for t in add_tags if t]))
        for tag in merged_tags:
            kept_lines.append(f'tags:"{escape_pbtxt_string(tag)}"')
    if last_user_view_sec is not None:
        kept_lines.append(f"last_user_view_time:{{seconds:{int(last_user_view_sec)} nanos:0}}")
    if inbox_resolved_sec is not None:
        kept_lines.append(f"inbox_resolved_at:{{seconds:{int(inbox_resolved_sec)} nanos:0}}")

    content = ("\n".join(kept_lines) + "\n") if kept_lines else ""
    _atomic_write_text(pbtxt_path, content)


def _sqlite_ro_uri(db_path: Path, *, immutable: bool = False) -> str:
    """Build a percent-encoded read-only SQLite `file:` URI for `db_path`.

    A raw path breaks as soon as it contains `#`, `?` or `%` (fragment / query / escape). The
    path is made absolute without resolving links, so a mapped drive is not rewritten to UNC.
    """
    posix = Path(os.path.abspath(str(db_path))).as_posix()
    encoded = urllib.parse.quote(posix, safe="/:")
    if encoded.startswith("//"):
        encoded = "//" + encoded  # UNC: file:////server/share/... (empty authority)
    elif not encoded.startswith("/"):
        encoded = "/" + encoded  # drive letter: file:/C:/...
    return f"file:{encoded}?mode=ro" + ("&immutable=1" if immutable else "")


def _sqlite_source_signature(db_path: Path) -> Tuple[Optional[Tuple[int, int]], ...]:
    """(mtime_ns, size) of a database file and of its `-wal` / `-journal` siblings (None if absent)."""
    sig: List[Optional[Tuple[int, int]]] = []
    for suffix in ("", "-wal", "-journal"):
        try:
            st = os.stat(str(db_path) + suffix)
            sig.append((st.st_mtime_ns, st.st_size))
        except OSError:
            sig.append(None)
    return tuple(sig)


def _remove_sqlite_files(db_path: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        path = str(db_path) + suffix
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        except OSError:
            try:
                os.chmod(path, 0o600)  # Windows does not delete read-only files
                os.unlink(path)
            except OSError:
                pass


@contextlib.contextmanager
def _snapshot_dir(prefix: str) -> Iterator[Path]:
    """Private temp directory whose cleanup never raises.

    On Windows a virus scanner can still hold the snapshot when it is deleted; that must not
    discard a value that was already read correctly.
    """
    path = tempfile.mkdtemp(prefix=prefix)
    try:
        yield Path(path)
    finally:
        shutil.rmtree(path, ignore_errors=True)


def _copy_sqlite_stable(src_db: Path, dst_db: Path, *, attempts: int = 3) -> None:
    """Lock-free snapshot: copy `.db` (+ `-wal`) and retry until the source did not change meanwhile.

    The source is never opened through SQLite, so this takes no database locks and can never
    create `-wal` / `-shm` files next to it. Raises sqlite3.OperationalError (and leaves no
    partial copy) when the source keeps changing or a rollback journal is in flight.
    """
    src_wal = Path(str(src_db) + "-wal")
    for attempt in range(max(1, attempts)):
        before = _sqlite_source_signature(src_db)
        _remove_sqlite_files(dst_db)
        if before[2] is None:  # no hot rollback journal
            # Content only: the copy of a read-only source must stay writable and deletable
            shutil.copyfile(src_db, dst_db)
            if before[1] is not None and before[1][1] > 0:
                shutil.copyfile(src_wal, Path(str(dst_db) + "-wal"))
            if _sqlite_source_signature(src_db) == before:
                return
        time.sleep(0.02 * (attempt + 1))
    _remove_sqlite_files(dst_db)
    raise sqlite3.OperationalError(f"{src_db.name} kept changing while it was being copied")


_T = TypeVar("_T")


def _is_sqlite_idle(sig: Tuple[Optional[Tuple[int, int]], ...]) -> bool:
    """True when the main file alone is the whole database (no WAL content, no journal)."""
    return sig[0] is not None and sig[2] is None and (sig[1] is None or sig[1][1] == 0)


def _query_sqlite(
    db_path: Path,
    query: Callable[[sqlite3.Connection], _T],
    *,
    prefix: str,
    snapshot: Callable[[Path, Path], None] = _copy_sqlite_stable,
) -> _T:
    """Run read-only queries on a consistent view of `db_path` without touching its directory.

    An idle database is read in place with `immutable=1`: no locks, no `-wal` / `-shm`, and only
    the pages the query needs. The result counts only if the file did not change meanwhile.
    Anything else is read from a temporary `snapshot`.
    """
    before = _sqlite_source_signature(db_path)
    if _is_sqlite_idle(before):
        try:
            con = sqlite3.connect(_sqlite_ro_uri(db_path, immutable=True), uri=True)
            try:
                result = query(con)
            finally:
                con.close()
            if _sqlite_source_signature(db_path) == before:
                return result
        except sqlite3.Error:
            pass  # changed under the reader, or damaged: the snapshot decides
    with _snapshot_dir(prefix) as tmp:
        snap = tmp / "snapshot.db"
        snapshot(db_path, snap)
        con = sqlite3.connect(str(snap))
        try:
            con.execute("PRAGMA query_only = ON")
            return query(con)
        finally:
            con.close()


def sqlite_safe_backup(src_db: Path, dst_db: Path) -> None:
    """Write a consistent snapshot of `src_db` to `dst_db` without modifying the source directory.

    A verified plain copy of the file and its WAL comes first. Opening the source through SQLite
    has side effects even read-only: an idle WAL database gets `-wal` / `-shm` files that stay
    behind, and if the CLI closes its database while we are the last reader, its final steps
    remain in the WAL instead of being checkpointed.
    Only a source that keeps changing (or has a rollback journal) is read with the Online Backup
    API, in a single step so concurrent commits cannot restart it, and with a time limit.
    """
    try:
        _copy_sqlite_stable(src_db, dst_db)
        return
    except sqlite3.OperationalError:
        pass

    last_err: Optional[Exception] = None
    for attempt in range(2):
        _remove_sqlite_files(dst_db)
        deadline = time.monotonic() + SQLITE_BACKUP_SECONDS

        def check_deadline(status: int, _remaining: int, _total: int, _deadline: float = deadline) -> None:
            # Connection.backup() retries a locked source inside the call, forever
            if status in (_SQLITE_BUSY, _SQLITE_LOCKED) and time.monotonic() >= _deadline:
                raise sqlite3.OperationalError("database is locked")

        try:
            src = sqlite3.connect(_sqlite_ro_uri(src_db), uri=True, timeout=0.5)
            try:
                dst = sqlite3.connect(str(dst_db), timeout=5.0)
                try:
                    src.backup(dst, progress=check_deadline, sleep=0.05)
                    dst.commit()
                finally:
                    dst.close()
            finally:
                src.close()
            return
        except sqlite3.OperationalError as exc:
            last_err = exc
            time.sleep(0.05 * (attempt + 1))
    try:
        _copy_sqlite_stable(src_db, dst_db)
    except Exception:
        _remove_sqlite_files(dst_db)
        assert last_err is not None
        raise last_err


def inspect_conv_db(src_db: Path) -> Tuple[int, Optional[str], List[str], Optional[int], Optional[str]]:
    """Return (step_count, project_id, workspace_uris, interaction_mode, trajectory_id)."""

    def read(con: sqlite3.Connection) -> Tuple[int, Any, Any]:
        return (
            con.execute("SELECT COUNT(*) FROM steps").fetchone()[0],
            con.execute("SELECT trajectory_id FROM trajectory_meta LIMIT 1").fetchone(),
            con.execute("SELECT data FROM trajectory_metadata_blob LIMIT 1").fetchone(),
        )

    steps, meta_row, row = _query_sqlite(src_db, read, prefix="agy_inspect_", snapshot=sqlite_safe_backup)
    traj_id = meta_row[0] if meta_row else None
    if row and row[0]:
        proj, uris, mode = parse_metadata_blob(row[0])
        return steps, proj, uris, mode, traj_id
    return steps, None, [], None, traj_id


def count_steps_readonly(db_path: Path) -> Optional[int]:
    """Count steps in a (usually App-owned) conversation DB without taking any database lock.

    Returns None when no consistent view can be read.
    """
    if not db_path.exists():
        return None
    try:
        return int(
            _query_sqlite(
                db_path,
                lambda con: con.execute("SELECT COUNT(*) FROM steps").fetchone()[0],
                prefix="agy_cnt_",
            )
        )
    except Exception:
        return None


def read_db_max_timestamp(db_path: Path) -> int:
    """Safely read maximum protobuf timestamp (Unix seconds) across metadata & steps."""
    if not db_path.exists():
        return 0

    def read(con: sqlite3.Connection) -> int:
        max_sec = 0
        row = con.execute("SELECT data FROM trajectory_metadata_blob LIMIT 1").fetchone()
        if row and row[0]:
            _, max_sec = shift_nested_timestamp_fields(bytes(row[0]), {TRAJECTORY_CREATED_AT_FIELD}, 0)
        step_cols = {r[1] for r in con.execute("PRAGMA table_info(steps)").fetchall()}
        has_meta = "metadata" in step_cols
        has_payload = "step_payload" in step_cols
        if has_meta or has_payload:
            sel_meta = "metadata" if has_meta else "NULL"
            sel_payload = "step_payload" if has_payload else "NULL"
            for meta_blob, payload_blob in con.execute(f"SELECT {sel_meta}, {sel_payload} FROM steps"):
                if meta_blob:
                    _, m_sec = shift_nested_timestamp_fields(
                        bytes(meta_blob), STEP_METADATA_TIMESTAMP_FIELDS, 0
                    )
                    max_sec = max(max_sec, m_sec)
                if payload_blob:
                    _, p_sec = shift_step_payload_timestamps(
                        bytes(payload_blob),
                        STEP_METADATA_TIMESTAMP_FIELDS,
                        0,
                        metadata_field=STEP_PAYLOAD_METADATA_FIELD,
                    )
                    max_sec = max(max_sec, p_sec)
        return max_sec

    try:
        return _query_sqlite(db_path, read, prefix="agy_ts_")
    except Exception:
        return 0


def sync_brain_incremental(src_brain: Path, dst_brain: Path) -> int:
    """Copy missing files, and files that are not older than their copy, into an App brain dir.

    Returns how many files could not be copied.
    """
    if not src_brain.exists():
        return 0
    failed = 0
    for root, _dirs, files in os.walk(src_brain):
        rel = Path(root).relative_to(src_brain)
        dst_root = dst_brain / rel
        dst_root.mkdir(parents=True, exist_ok=True)
        for fname in files:
            sfile = Path(root) / fname
            dfile = dst_root / fname
            try:
                sst = sfile.stat()
                if dfile.exists():
                    dst = dfile.stat()
                    if dst.st_mtime_ns > sst.st_mtime_ns:
                        continue
                    if dst.st_mtime_ns == sst.st_mtime_ns and dst.st_size == sst.st_size:
                        continue
                shutil.copy2(sfile, dfile)
            except OSError:
                failed += 1
    return failed


def compose_title(
    src_ann: Path,
    title_hint: str,
    uris: List[str],
    auto_title: bool,
) -> Optional[str]:
    existing = read_title_from_pbtxt(src_ann)
    if existing and existing.strip():
        t = existing.strip()
        return t if t.startswith("[CLI") else f"[CLI] {t}"
    if not auto_title:
        return None
    cleaned = " ".join((title_hint or "").replace("\r", " ").replace("\n", " ").split())
    folder = extract_folder_tag(uris)
    if cleaned:
        prefix = f"[CLI · {folder}] " if folder else "[CLI] "
        budget = max(24, 84 - len(prefix))
        return prefix + cleaned[:budget]
    if folder:
        return f"[CLI · {folder}] Session"
    return "[CLI] Session"


def has_inherited_ls_env() -> bool:
    return bool(
        os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
        and (
            os.environ.get("ANTIGRAVITY_CSRF_TOKEN")
            or os.environ.get("ANTIGRAVITY_LS_CSRF_TOKEN")
            or ""
        ).strip()
    )


# The App listens on this computer. A system-wide or HTTP_PROXY proxy must not see its token.
_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def call_conversation_rpc(method: str, payload: Dict[str, Any]) -> Tuple[bool, Any, str]:
    """Call documented local product.v1.ConversationService RPC via inherited env only."""
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = (
        os.environ.get("ANTIGRAVITY_CSRF_TOKEN")
        or os.environ.get("ANTIGRAVITY_LS_CSRF_TOKEN")
        or ""
    ).strip()
    if not addr or not csrf:
        return False, None, "no_inherited_ls_env"

    url = f"http://{addr}/product.v1.ConversationService/{method}"
    raw_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=raw_body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf,
        },
    )
    try:
        with _DIRECT_OPENER.open(req, timeout=8.0) as resp:
            if not (200 <= resp.status < 300):
                return False, None, f"http_{resp.status}"
            raw_resp = resp.read(MAX_RPC_RESPONSE_BYTES + 1)
            if len(raw_resp) > MAX_RPC_RESPONSE_BYTES:
                # The server already accepted the call; only the (unneeded) oversized body is dropped.
                return True, {}, "ok_response_truncated"
            body = raw_resp.decode("utf-8", errors="replace")
            try:
                return True, json.loads(body) if body.strip() else {}, "ok"
            except json.JSONDecodeError:
                return True, {}, "ok"
    except urllib.error.HTTPError as e:
        return False, None, f"http_{e.code}"
    except Exception as e:
        return False, None, f"err:{type(e).__name__}"


def fetch_preserved_annotations(
    app_uuid: str, app_dir: Optional[Path] = None
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Read user-editable annotations from LS and on-disk `.pbtxt` before Hot-Replace.

    Returns `(rpc_annotations, disk_pbtxt_metadata)`.
    """
    disk_meta: Dict[str, Any] = {}
    if app_dir is not None:
        disk_meta = read_pbtxt_metadata(app_dir / "annotations" / f"{app_uuid}.pbtxt")

    keep: Dict[str, Any] = {}
    ok, data, _ = call_conversation_rpc("GetConversation", {"conversationId": app_uuid})
    if ok and isinstance(data, dict):
        ann = data.get("annotations")
        if isinstance(ann, dict):
            for key in ("title", "archived", "pinned", "starred", "tags", "conversationGroupId"):
                if key in ann and ann[key] not in (None, "", []):
                    keep[key] = ann[key]

    # Supplement from disk pbtxt for any missing user-editable keys
    for key in ("title", "archived", "pinned", "starred", "tags", "conversationGroupId"):
        if key not in keep and key in disk_meta and disk_meta[key] not in (None, "", []):
            keep[key] = disk_meta[key]

    return keep, disk_meta


def hot_reload_conversation(
    app_uuid: str,
    title: Optional[str] = None,
    extra_annotations: Optional[Dict[str, Any]] = None,
) -> Tuple[bool, str]:
    """Notify running App LS via UpdateConversation using inherited env vars only."""
    annotations: Dict[str, Any] = dict(extra_annotations or {})
    if title and "title" not in annotations:
        annotations["title"] = title
    ok, _, reason = call_conversation_rpc(
        "UpdateConversation",
        {"conversationId": app_uuid, "annotations": annotations},
    )
    return ok, reason


def delete_app_conversation(app_uuid: str) -> Tuple[bool, str]:
    ok, _, reason = call_conversation_rpc("DeleteConversation", {"conversationId": app_uuid})
    return ok, reason


def _build_rpc_annotations(
    *,
    title: Optional[str],
    preserved_ann: Optional[Dict[str, Any]],
    archive_on_import: bool,
    import_tags: Optional[List[str]],
    is_new: bool,
) -> Dict[str, Any]:
    """Build the annotations payload for UpdateConversation without clobbering user state."""
    ann: Dict[str, Any] = dict(preserved_ann or {})
    if title and "title" not in ann:
        ann["title"] = title
    if is_new and archive_on_import and "archived" not in ann:
        ann["archived"] = True
    if import_tags:
        existing_tags = ann.get("tags")
        merged: List[str] = []
        if isinstance(existing_tags, list):
            merged.extend(str(t) for t in existing_tags if t)
        for t in import_tags:
            if t and t not in merged:
                merged.append(t)
        if merged:
            ann["tags"] = merged
    return ann


def _replace_app_db(new_db: Path, final_db: Path) -> None:
    """Move a finished database into place, without the leftover WAL of the one it replaces.

    SQLite would apply that WAL to the new file. It is set aside first and put back if the
    swap fails, because until then it still belongs to the old database.
    """
    wal, aside = Path(f"{final_db}-wal"), Path(f"{new_db}-oldwal")
    had_wal = wal.exists()
    if had_wal:
        _replace_with_retry(wal, aside)
    try:
        _replace_with_retry(new_db, final_db)
    except BaseException:
        if had_wal:
            _replace_with_retry(aside, wal)
        raise
    for leftover in (aside, Path(f"{final_db}-shm")):
        try:
            leftover.unlink()
        except OSError:
            pass


def clone_or_update_conversation(
    old_uuid: str,
    src_db: Path,
    app_dir: Path,
    cli_dir: Path,
    target_project_id: Optional[str],
    *,
    existing_app_uuid: Optional[str] = None,
    existing_traj_id: Optional[str] = None,
    copy_brain: bool,
    auto_title: bool,
    title_hint: str,
    uris: List[str],
    sort_to_bottom: bool = False,
    sort_to_bottom_years: int = DEFAULT_SORT_TO_BOTTOM_YEARS,
    auto_mark_read: bool = False,
    inbox_auto_resolve: bool = False,
    archive_on_import: bool = False,
    import_tags: Optional[List[str]] = None,
    preserved_disk_meta: Optional[Dict[str, Any]] = None,
    force_title: Optional[str] = None,
    is_new_import: bool = True,
    extra_src_brain: Optional[Path] = None,
    prev_steps: Optional[int] = None,
) -> Tuple[str, str, Optional[str], int, int]:
    """Write or atomically update cloned conversation in App dir.

    A new clone becomes visible to the App only when its database appears, so that is the last
    step; any failure before it removes everything written for the new id. An in-place update
    reads all it needs first. Once its database is replaced the update counts as done, because
    raising then would leave the App copy ahead of the import map. `prev_steps` is the recorded
    step count of the copy being updated; AppCopyChangedError means it was left untouched.

    Returns `(app_uuid, trajectory_id, effective_title, app_db_mtime_ns, max_ts_sec)`.
    """
    is_new_clone = existing_app_uuid is None
    app_uuid = existing_app_uuid or str(uuid.uuid4())
    traj_id = existing_traj_id or str(uuid.uuid4())

    app_convs = app_dir / "conversations"
    app_convs.mkdir(parents=True, exist_ok=True)
    tmp_db = app_convs / f".{app_uuid}.{os.getpid()}.{uuid.uuid4().hex[:12]}.db.tmp"
    final_db = app_convs / f"{app_uuid}.db"

    src_ann = cli_dir / "annotations" / f"{old_uuid}.pbtxt"
    dst_ann = app_dir / "annotations" / f"{app_uuid}.pbtxt"
    dst_ann_existed = dst_ann.exists()
    # None: the App's own annotation is damaged and must be left as it is
    ann_text: Optional[str] = ""
    try:
        ann_text = _read_text_bounded(
            dst_ann if dst_ann_existed else src_ann, max_bytes=MAX_PBTXT_BYTES
        ).replace("\r\n", "\n")
    except FileNotFoundError:
        pass
    except ValueError:  # not UTF-8 or oversized: no reason to withhold the conversation
        ann_text = None if dst_ann_existed else ""

    shift_seconds = (max(MIN_SORT_YEARS, int(sort_to_bottom_years)) * SECONDS_PER_YEAR) if sort_to_bottom else 0
    max_ts_sec = 0

    replaced = False
    try:
        sqlite_safe_backup(src_db, tmp_db)

        con = sqlite3.connect(str(tmp_db))
        try:
            con.execute(
                "UPDATE trajectory_meta SET trajectory_id = ?, cascade_id = ?, source = 1",
                (traj_id, app_uuid),
            )
            row = con.execute("SELECT id, data FROM trajectory_metadata_blob LIMIT 1").fetchone()
            if row and row[1]:
                replacements: Dict[int, bytes] = {6: app_uuid.encode("utf-8")}
                if target_project_id:
                    replacements[18] = target_project_id.encode("utf-8")
                new_blob = rewrite_length_delimited_fields(
                    bytes(row[1]), replacements, insert_missing=bool(target_project_id)
                )
                new_blob, traj_ts = shift_nested_timestamp_fields(
                    new_blob,
                    {TRAJECTORY_CREATED_AT_FIELD},
                    shift_seconds,
                    min_epoch=MIN_TIMESTAMP_EPOCH,
                )
                if traj_ts > max_ts_sec:
                    max_ts_sec = traj_ts
                con.execute(
                    "UPDATE trajectory_metadata_blob SET data = ? WHERE id = ?",
                    (new_blob, row[0]),
                )

            # Inspect or shift step timestamps in both `steps.metadata` and `steps.step_payload` (field 5)
            step_cols = {r[1] for r in con.execute("PRAGMA table_info(steps)").fetchall()}
            has_meta = "metadata" in step_cols
            has_payload = "step_payload" in step_cols
            if has_meta or has_payload:
                sel_meta = "metadata" if has_meta else "NULL"
                sel_payload = "step_payload" if has_payload else "NULL"
                set_cols = ", ".join(
                    f"{col} = ?" for col, there in (("metadata", has_meta), ("step_payload", has_payload)) if there
                )
                # Rewritten in batches: the payloads of a long conversation do not fit in memory comfortably.
                last_rowid: Optional[int] = None
                while True:
                    pending_updates: List[Tuple[Any, ...]] = []
                    bytes_pending = 0
                    cur = con.execute(
                        f"SELECT rowid, {sel_meta}, {sel_payload} FROM steps "
                        f"{'' if last_rowid is None else 'WHERE rowid > ?'} ORDER BY rowid",
                        () if last_rowid is None else (last_rowid,),
                    )
                    for rowid, meta_blob, payload_blob in cur:
                        last_rowid = rowid
                        new_meta = meta_blob
                        new_payload = payload_blob
                        changed = False
                        if meta_blob:
                            m_bytes = bytes(meta_blob)
                            shifted_m, m_sec = shift_nested_timestamp_fields(
                                m_bytes,
                                STEP_METADATA_TIMESTAMP_FIELDS,
                                shift_seconds,
                                min_epoch=MIN_TIMESTAMP_EPOCH,
                            )
                            if m_sec > max_ts_sec:
                                max_ts_sec = m_sec
                            if shift_seconds > 0 and shifted_m != m_bytes:
                                new_meta = shifted_m
                                changed = True
                        if payload_blob:
                            p_bytes = bytes(payload_blob)
                            shifted_p, p_sec = shift_step_payload_timestamps(
                                p_bytes,
                                STEP_METADATA_TIMESTAMP_FIELDS,
                                shift_seconds,
                                metadata_field=STEP_PAYLOAD_METADATA_FIELD,
                                min_epoch=MIN_TIMESTAMP_EPOCH,
                            )
                            if p_sec > max_ts_sec:
                                max_ts_sec = p_sec
                            if shift_seconds > 0 and shifted_p != p_bytes:
                                new_payload = shifted_p
                                changed = True
                        if changed:
                            values = [v for v, there in ((new_meta, has_meta), (new_payload, has_payload)) if there]
                            pending_updates.append((*values, rowid))
                            bytes_pending += sum(len(v) for v in values if v)
                        if len(pending_updates) >= STEP_UPDATE_BATCH_ROWS or bytes_pending >= STEP_UPDATE_BATCH_BYTES:
                            break
                    else:
                        last_rowid = None  # reached the end of the table
                    cur.close()
                    if pending_updates:
                        con.executemany(f"UPDATE steps SET {set_cols} WHERE rowid = ?", pending_updates)
                    if last_rowid is None:
                        break

            con.commit()
            new_steps = int(con.execute("SELECT COUNT(*) FROM steps").fetchone()[0])
        finally:
            con.close()

        for suffix in ("-wal", "-shm"):
            aux = Path(str(tmp_db) + suffix)
            if aux.exists():
                aux.unlink()

        effective_title = compose_title(src_ann, title_hint, uris, auto_title)
        existing_app_title: Optional[str] = None
        if not is_new_import and dst_ann_existed:
            existing_app_title = (
                read_title_from_pbtxt(dst_ann)
                if ann_text is None
                else _parse_pbtxt_metadata(ann_text).get("title")
            )
        if force_title:
            effective_title = force_title
        elif existing_app_title:
            effective_title = existing_app_title

        now_sec = int(time.time())
        view_sec: Optional[int] = None
        clear_unread = False
        if auto_mark_read:
            view_sec = max(max_ts_sec + 60, now_sec)
            clear_unread = True
        elif preserved_disk_meta and preserved_disk_meta.get("last_user_view_time_sec"):
            view_sec = int(preserved_disk_meta["last_user_view_time_sec"])

        resolved_sec: Optional[int] = None
        if inbox_auto_resolve:
            resolved_sec = max(max_ts_sec + 60, now_sec)
        elif preserved_disk_meta and preserved_disk_meta.get("inbox_resolved_at_sec"):
            resolved_sec = int(preserved_disk_meta["inbox_resolved_at_sec"])

        want_archived: Optional[bool] = None
        if preserved_disk_meta and "archived" in preserved_disk_meta:
            want_archived = bool(preserved_disk_meta["archived"])
        elif is_new_import and archive_on_import:
            want_archived = True

        def refresh_annotation() -> None:
            """Building the clone took time: what the user changed meanwhile wins over the plan."""
            nonlocal ann_text, effective_title, want_archived, view_sec
            if ann_text is None:
                return
            before = _parse_pbtxt_metadata(ann_text)
            try:
                ann_text = _read_text_bounded(dst_ann, max_bytes=MAX_PBTXT_BYTES).replace("\r\n", "\n")
            except FileNotFoundError:
                return
            except ValueError:
                ann_text = None
                return
            now = _parse_pbtxt_metadata(ann_text)
            if now.get("title") != before.get("title"):
                effective_title = now.get("title") or effective_title
            if now.get("archived") != before.get("archived"):
                want_archived = None
            if now.get("last_user_view_time_sec") != before.get("last_user_view_time_sec"):
                view_sec = None

        def write_side_files() -> None:
            dst_brain = app_dir / "brain" / app_uuid
            if copy_brain:
                missing = sync_brain_incremental(cli_dir / "brain" / old_uuid, dst_brain)
                if missing:
                    print(f"[WARN] {missing} artifact file(s) of {old_uuid[:8]}.. could not be copied.", flush=True)
            if extra_src_brain and extra_src_brain.exists() and extra_src_brain != dst_brain:
                missing = sync_brain_incremental(extra_src_brain, dst_brain)
                if missing:  # the caller deletes the old copy next
                    raise OSError(f"{missing} artifact file(s) of the existing App copy could not be copied")
            has_changes = (
                any(x is not None for x in (effective_title, view_sec, resolved_sec, want_archived))
                or clear_unread
                or bool(import_tags)
            )
            if ann_text is not None and (has_changes or (ann_text and not dst_ann_existed)):
                patch_pbtxt_file(
                    dst_ann,
                    title=effective_title,
                    last_user_view_sec=view_sec,
                    clear_marked_as_unread=clear_unread,
                    inbox_resolved_sec=resolved_sec,
                    archived=want_archived,
                    add_tags=import_tags or None,
                    base_text=ann_text,
                )

        if is_new_clone:
            write_side_files()
        elif final_db.exists():
            known_steps = new_steps if prev_steps is None else prev_steps
            reason = _why_not_replace(app_dir, app_uuid, known_steps, new_steps=new_steps)
            if reason:
                raise AppCopyChangedError(reason)
        _replace_app_db(tmp_db, final_db)
        replaced = True
        if not is_new_clone:
            try:
                refresh_annotation()
                write_side_files()
            except Exception as exc:
                print(
                    f"[WARN] Updated {app_uuid[:8]}.. but not its annotations or artifacts: {exc}",
                    flush=True,
                )
        app_mtime_ns = final_db.stat().st_mtime_ns
    finally:
        if not replaced:
            _remove_sqlite_files(tmp_db)
            if is_new_clone:
                _remove_app_clone(app_dir, app_uuid, ls_available=False)

    return app_uuid, traj_id, effective_title, app_mtime_ns, max_ts_sec


class ImportMapError(RuntimeError):
    """The import map exists but cannot be used; callers must stop before changing anything."""


def _import_map_backup_path(map_path: Path) -> Path:
    return map_path.with_name(map_path.name + ".bak")


def _parse_import_map(path: Path) -> Dict[str, Any]:
    data = json.loads(_read_text_bounded(path, max_bytes=MAX_IMPORT_MAP_BYTES))
    if not isinstance(data, dict):
        raise ValueError("root is not a JSON object")
    return data


def load_import_map(map_path: Path, *, repair: bool = False) -> Dict[str, dict]:
    """Load the CLI -> App mapping, never mistaking an unusable file for an empty one.

    Only a missing file means "nothing imported yet". A file that cannot be read right now
    raises ImportMapError (retry later). A damaged file is replaced by the last good backup;
    without one ImportMapError is raised, because continuing would clone everything again and
    orphan every existing clone. With `repair=True` (writers only) a recovered map is written
    back and the damaged file is kept next to it as `<name>.damaged-<time>`.
    """
    try:
        return _parse_import_map(map_path)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise ImportMapError(f"Cannot read {map_path.name} ({exc}); nothing was changed.") from exc
    except (ValueError, RecursionError) as exc:
        damage = exc

    backup = _import_map_backup_path(map_path)
    try:
        data = _parse_import_map(backup)
    except (OSError, ValueError, RecursionError):
        raise ImportMapError(
            f"{map_path.name} is damaged ({damage}) and there is no usable backup; nothing was changed. "
            f"Restore the file, or delete it to start over (existing App copies will then be imported again)."
        ) from damage
    if repair:
        aside = map_path.with_name(f"{map_path.name}.damaged-{time.strftime('%Y%m%d-%H%M%S')}")
        try:
            # Copy, not rename: a crash in between must not leave "no map" behind.
            shutil.copy2(map_path, aside)
            _atomic_write_json(map_path, data)
        except OSError as exc:
            raise ImportMapError(f"Cannot restore {map_path.name} from its backup ({exc}).") from exc
        print(
            f"[WARN] {map_path.name} was damaged ({damage}); restored {len(data)} entries from "
            f"{backup.name}, damaged file kept as {aside.name}.",
            flush=True,
        )
    return data


def save_import_map(map_path: Path, import_map: Dict[str, dict]) -> None:
    """Atomically save the map, then refresh its rolling backup (best effort)."""
    text = json.dumps(import_map, indent=2, ensure_ascii=False) + "\n"
    _atomic_write_text(map_path, text)
    try:
        # The map itself is already on disk, so the copy does not need its own fsync.
        _atomic_write_text(_import_map_backup_path(map_path), text, durable=False)
    except OSError:
        pass


_SAFE_APP_UUID_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z_-]{0,127}\Z")


def _record_app_uuid(rec: Any) -> str:
    """Return the record's App conversation id, or "" when the record is unusable.

    The id becomes part of file paths that get replaced and deleted, so anything that is not a
    plain id (path separators, dots, drive letters) is rejected.
    """
    raw = rec.get("app_uuid") if isinstance(rec, dict) else None
    return raw if isinstance(raw, str) and _SAFE_APP_UUID_RE.match(raw) else ""


def _record_int(rec: Dict[str, Any], key: str) -> int:
    """Read an integer field of a map record; hand-edited garbage counts as 0."""
    try:
        return int(rec.get(key) or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def resolve_source_last_modified_sec(src_db: Path, fallback_mtime_ns: int = 0) -> int:
    """Read true unshifted source timestamp (Unix seconds) from a CLI conversation DB."""
    ts = read_db_max_timestamp(src_db) if src_db.exists() else 0
    if ts > 0:
        return int(ts)
    if fallback_mtime_ns > 0:
        return int(fallback_mtime_ns // 1_000_000_000)
    try:
        if src_db.exists():
            return int(src_db.stat().st_mtime)
    except OSError:
        pass
    return 0


def _app_clone_diverged(app_steps: Optional[int], prev_steps: int) -> bool:
    """True when the App copy may hold user content; an unknown step count counts as yes.

    Fewer steps than the sync wrote count, too: the user may have gone back and continued there.
    """
    return app_steps is None or app_steps != prev_steps


def _user_annotations(ann: Dict[str, Any]) -> Dict[str, Any]:
    """The part of an annotation that only the user changes in the App."""
    return {k: ann.get(k) for k in ("title", "archived", "pinned", "starred", "tags", "conversationGroupId")}


def _why_not_replace(
    app_dir: Path,
    app_uuid: str,
    known_steps: int,
    *,
    new_steps: Optional[int] = None,
    carried_ann: Optional[Dict[str, Any]] = None,
    count_steps: Callable[[Path], Optional[int]] = count_steps_readonly,
) -> Optional[str]:
    """Return why an App copy must not be deleted or overwritten right now, or None.

    Every path that deletes or replaces a copy asks this immediately before it does so: reading
    and cloning take time, and the user may open the conversation and type meanwhile.
    `known_steps` is what the sync itself wrote, `new_steps` what would take its place, and
    `carried_ann` the annotation that was carried over to the replacement.
    Fails closed: whatever cannot be verified is kept.
    """
    if is_conversation_locked(app_dir / "presence", app_uuid):
        return "locked"
    app_steps = count_steps(app_dir / "conversations" / f"{app_uuid}.db")
    if app_steps is None:
        return "unreadable"
    if _app_clone_diverged(app_steps, known_steps):
        return "diverged"
    if new_steps is not None and new_steps < app_steps:
        return "source_incomplete"
    if carried_ann is not None:
        ann = read_pbtxt_metadata(app_dir / "annotations" / f"{app_uuid}.pbtxt")
        if _user_annotations(ann) != _user_annotations(carried_ann):
            return "annotation_changed"
    return None


class AppCopyChangedError(RuntimeError):
    """The App copy must not be overwritten (see `_why_not_replace`); nothing was changed."""


def _count_steps_checked(db_path: Path) -> Optional[int]:
    """Count the steps of a database that also passes SQLite's structure check, else None."""
    try:
        steps, verdict = _query_sqlite(
            db_path,
            lambda con: (
                con.execute("SELECT COUNT(*) FROM steps").fetchone()[0],
                con.execute("PRAGMA quick_check(1)").fetchone()[0],
            ),
            prefix="agy_chk_",
        )
    except Exception:
        return None
    return int(steps) if verdict == "ok" else None


def _has_own_artifacts(app_brain: Path, cli_brain: Path) -> bool:
    """True when the App copy has an artifact that is newer than the CLI's or missing there.

    Hidden files and folders and the App's own `*.metadata.json` / `*.resolved*` side files do
    not count: the App may write those by itself.
    """
    unreadable: List[OSError] = []
    for root, dirs, files in os.walk(app_brain, onerror=unreadable.append):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for name in files:
            if name.startswith(".") or name.endswith(".metadata.json") or ".resolved" in name:
                continue
            path = Path(root) / name
            try:
                original = cli_brain / path.relative_to(app_brain)
                if path.stat().st_mtime_ns > original.stat().st_mtime_ns:
                    return True
            except OSError:
                return True
    return any(not isinstance(exc, FileNotFoundError) for exc in unreadable)


def _detect_protected_reason(
    app_dir: Path,
    app_uuid: str,
    rec: Dict[str, Any],
    *,
    src_db: Path,
    count_steps: Callable[[Path], Optional[int]] = count_steps_readonly,
    final: bool = False,
) -> Optional[str]:
    """Return why an App clone must not be removed, or None when removing it loses nothing.

    On top of `_why_not_replace`, the CLI source has to be able to take the copy's place: a
    clone whose source is gone, damaged or shorter is the last copy of that conversation, and
    artifacts edited in the App exist nowhere else. With
    `final=True` (right before the removal) the whole structure of the source is checked.
    """
    if not src_db.exists():
        return "source_missing"
    src_steps = _count_steps_checked(src_db) if final else count_steps(src_db)
    if src_steps is None:
        return "source_unreadable"
    reason = _why_not_replace(
        app_dir, app_uuid, _record_int(rec, "steps"), new_steps=src_steps, count_steps=count_steps
    )
    if reason is not None:
        return reason
    if _has_own_artifacts(app_dir / "brain" / app_uuid, src_db.parent.parent / "brain" / src_db.stem):
        return "artifacts_changed"
    ann_path = app_dir / "annotations" / f"{app_uuid}.pbtxt"
    try:
        _read_text_prefix(ann_path, max_bytes=1)
    except FileNotFoundError:
        return None
    except OSError:
        return "unreadable"
    ann = read_pbtxt_metadata(ann_path)
    if ann.get("pinned"):
        return "pinned"
    if ann.get("starred"):
        return "starred"
    return None


def _remove_app_clone(app_dir: Path, app_uuid: str, *, ls_available: bool) -> Tuple[bool, bool]:
    """Remove only the cloned App conversation files (never touches CLI source DBs).

    Returns `(removed_ok, hot_deleted)`.
    """
    hot_deleted = False
    if ls_available:
        ok, _ = delete_app_conversation(app_uuid)
        if ok:
            hot_deleted = True

    app_db = app_dir / "conversations" / f"{app_uuid}.db"
    for p in (
        app_db,
        Path(str(app_db) + "-wal"),
        Path(str(app_db) + "-shm"),
        app_dir / "annotations" / f"{app_uuid}.pbtxt",
    ):
        try:
            if p.exists():
                p.unlink()
        except OSError:
            if p == app_db:
                return False, hot_deleted
            # Without its database the copy is gone, whatever else is still in use

    brain_dir = app_dir / "brain" / app_uuid
    if brain_dir.exists():
        shutil.rmtree(brain_dir, ignore_errors=True)
    return (not app_db.exists()), hot_deleted


def _load_leftovers(app_dir: Path) -> Dict[str, Dict[str, Any]]:
    try:
        data = json.loads(_read_text_bounded(app_dir / LEFTOVERS_FILENAME, max_bytes=MAX_IMPORT_MAP_BYTES))
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if _SAFE_APP_UUID_RE.match(k) and isinstance(v, dict)}


def _save_leftovers(app_dir: Path, leftovers: Dict[str, Dict[str, Any]]) -> None:
    path = app_dir / LEFTOVERS_FILENAME
    try:
        if leftovers:
            _atomic_write_json(path, leftovers)
        else:
            path.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        print(f"[WARN] Could not update {path.name}: {exc}", flush=True)


def _discard_copy(app_dir: Path, app_uuid: str, steps: int, *, ls_available: bool, staged_for: str = "") -> None:
    """Delete a copy that no import map entry points to; if that fails, remember it for later.

    `steps` is what the sync wrote into it. `staged_for` names the CLI conversation when the
    copy is a rolled back new one, so that no further one is made while it is still there.
    """
    _remove_app_clone(app_dir, app_uuid, ls_available=ls_available)
    if (app_dir / "conversations" / f"{app_uuid}.db").exists():
        leftovers = _load_leftovers(app_dir)
        leftovers[app_uuid] = {"steps": steps, "staged_for": staged_for}
        _save_leftovers(app_dir, leftovers)


def _discard_replaced_copy(app_dir: Path, app_uuid: str, steps: int, carried_ann: Dict[str, Any]) -> str:
    """Delete the old copy after a hot-replace, unless the user changed it at the last moment."""
    if (app_dir / "conversations" / f"{app_uuid}.db").exists():
        reason = _why_not_replace(app_dir, app_uuid, steps, carried_ann=carried_ann)
        if reason:
            print(f"[WARN] Kept the replaced App copy {app_uuid[:8]}.. too ({reason}).", flush=True)
            return f" (old copy kept: {reason})"
    _discard_copy(app_dir, app_uuid, steps, ls_available=True)
    return ""


def _retry_leftovers(app_dir: Path, import_map: Dict[str, dict], *, ls_available: bool) -> Set[str]:
    """Delete remembered copies now; return the CLI ids that still have a rolled back one."""
    leftovers = _load_leftovers(app_dir)
    if not leftovers:
        return set()
    tracked = {_record_app_uuid(rec) for rec in import_map.values()}
    remaining = dict(leftovers)
    for app_uuid, info in leftovers.items():
        app_db = app_dir / "conversations" / f"{app_uuid}.db"
        if app_uuid not in tracked and app_db.exists():
            reason = _why_not_replace(app_dir, app_uuid, _record_int(info, "steps"))
            if reason in ("locked", "unreadable"):
                continue
            if reason is None:
                _remove_app_clone(app_dir, app_uuid, ls_available=ls_available)
                if app_db.exists():
                    continue
        del remaining[app_uuid]  # deleted, tracked, or the user continued it: no longer ours to delete
    if len(remaining) != len(leftovers):
        _save_leftovers(app_dir, remaining)
    return {str(info["staged_for"]) for info in remaining.values() if info.get("staged_for")}


def evaluate_prune_candidates(
    *,
    gemini_dir: Path,
    cfg: Dict[str, Any],
    wanted_ids: Optional[Set[str]] = None,
    include_protected: bool = False,
    remove_all: bool = False,
    now_sec: Optional[int] = None,
) -> Dict[str, Any]:
    """Read-only evaluation of which imported App clones would be pruned or protected."""
    app_dir = gemini_dir / "antigravity"
    cli_dir = gemini_dir / "antigravity-cli"
    map_path = app_dir / IMPORT_MAP_FILENAME
    import_map = load_import_map(map_path)
    filters_cfg = cfg.get("filters") or default_config()["filters"]
    cur_now = int(time.time()) if now_sec is None else int(now_sec)

    project_names = load_project_name_map(gemini_dir / "config" / "projects")
    previews = load_cli_previews(cli_dir / "conversation_summaries.db")

    unreadable_ids: Set[str] = set()
    alive_entries: List[Tuple[str, Dict[str, Any], int, Optional[str]]] = []
    # (cli_uuid, rec, source_ts_sec, filter_reason_or_None)
    for old_uuid, rec in import_map.items():
        if wanted_ids is not None and old_uuid not in wanted_ids:
            continue
        app_uuid = _record_app_uuid(rec)
        if not app_uuid:
            continue
        app_db = app_dir / "conversations" / f"{app_uuid}.db"
        if not app_db.exists():
            continue

        src_db = cli_dir / "conversations" / f"{old_uuid}.db"
        steps = _record_int(rec, "steps")
        mode = rec.get("interaction_mode")
        uris: List[str] = []
        orig_proj = rec.get("orig_project_id")
        target_proj = rec.get("target_project_id")
        inspected = False
        if src_db.exists():
            try:
                s_steps, s_proj, s_uris, s_mode, _ = inspect_conv_db(src_db)
                steps = max(steps, s_steps)
                orig_proj = s_proj
                uris = s_uris
                if mode is None:
                    mode = s_mode
                inspected = True
            except Exception:
                pass

        src_ts = _record_int(rec, "source_last_modified_sec")
        if src_ts <= 0:
            src_ts = resolve_source_last_modified_sec(src_db, _record_int(rec, "source_mtime_ns"))
            if src_ts <= 0 and not rec.get("sort_to_bottom"):
                src_ts = resolve_source_last_modified_sec(app_db, _record_int(rec, "app_mtime_ns"))

        reason: Optional[str] = "remove_all" if remove_all else None
        if not remove_all:
            p_title, p_prev = previews.get(old_uuid, ("", ""))
            app_title = read_title_from_pbtxt(app_dir / "annotations" / f"{app_uuid}.pbtxt") or ""
            rec_title = str(rec.get("title") or "")
            reason = evaluate_filters(
                filters_cfg=filters_cfg,
                steps=steps,
                interaction_mode=mode,
                uris=uris,
                orig_proj=orig_proj,
                target_proj=target_proj,
                project_names=project_names,
                title_candidates=(p_title, p_prev, app_title, rec_title),
                source_ts_sec=src_ts,
                now_sec=cur_now,
            )
            if reason is not None and not inspected and src_db.exists():
                # Judged without its workspace list, so the verdict proves nothing.
                unreadable_ids.add(old_uuid)

        alive_entries.append((old_uuid, rec, src_ts, reason))

    # Apply max_imported_total across items that passed all other filters (newest kept)
    max_total = int(filters_cfg.get("max_imported_total", 0) or 0)
    passing = [item for item in alive_entries if item[3] is None]
    overflow_ids: Set[str] = set()
    if not remove_all and max_total > 0 and len(passing) > max_total:
        passing_sorted = sorted(passing, key=lambda x: (x[2], x[0]), reverse=True)
        for item in passing_sorted[max_total:]:
            overflow_ids.add(item[0])

    prune_ids: List[str] = []
    protected_ids: List[str] = []
    protected_reasons: Dict[str, int] = {}
    reasons_count: Dict[str, int] = {}
    kept_count = 0

    for old_uuid, rec, _src_ts, reason in alive_entries:
        eff_reason = reason
        if eff_reason is None and old_uuid in overflow_ids:
            eff_reason = "max_imported_total"
        if eff_reason is None:
            kept_count += 1
            continue

        app_uuid = str(rec.get("app_uuid") or "")
        if old_uuid in unreadable_ids:
            prot: Optional[str] = "unreadable"
        else:
            prot = _detect_protected_reason(
                app_dir, app_uuid, rec, src_db=cli_dir / "conversations" / f"{old_uuid}.db"
            )
        if prot and not include_protected:
            protected_ids.append(old_uuid)
            protected_reasons[prot] = protected_reasons.get(prot, 0) + 1
            kept_count += 1
            continue

        prune_ids.append(old_uuid)
        reasons_count[eff_reason] = reasons_count.get(eff_reason, 0) + 1

    return {
        "total_alive": len(alive_entries),
        "would_prune": len(prune_ids),
        "would_keep": kept_count,
        "protected": len(protected_ids),
        "reasons": reasons_count,
        "protected_reasons": protected_reasons,
        "prune_ids": prune_ids,
        "protected_ids": protected_ids,
    }


def run_batch_action(
    *,
    action: str,
    gemini_dir: Path,
    cfg: Dict[str, Any],
    params: Optional[Dict[str, Any]] = None,
    hot_reload: Optional[bool] = None,
) -> Dict[str, Any]:
    """Run a batch action; an unusable import map becomes an error result with nothing changed."""
    app_dir = gemini_dir / "antigravity"
    dry_run = action in ("prune_filtered", "remove_imported") and bool((params or {}).get("dry_run"))
    read_only = action == "preview_prune" or dry_run or not app_dir.exists()
    try:
        with contextlib.nullcontext() if read_only else _only_writer(app_dir):
            return _run_batch_action(
                action=action, gemini_dir=gemini_dir, cfg=cfg, params=params, hot_reload=hot_reload
            )
    except (ImportMapError, SyncBusyError) as exc:
        print(f"[ERROR] Action '{action}' not run: {exc}", flush=True)
        return {"status": "error", "message": str(exc), "stats": {}}


def _run_batch_action(
    *,
    action: str,
    gemini_dir: Path,
    cfg: Dict[str, Any],
    params: Optional[Dict[str, Any]] = None,
    hot_reload: Optional[bool] = None,
) -> Dict[str, Any]:
    """Execute a one-click batch management action over previously imported conversations.

    Supported actions:
    - `hide_imported`: set `archived=True` for all non-deleted imported conversations.
    - `show_imported`: set `archived=False` for all non-deleted imported conversations.
    - `mark_imported_read`: mark all non-deleted imported conversations as read in place.
    - `apply_sort_to_bottom`: Hot-Replace imported conversations to apply `sort_to_bottom`
      (or restore original timestamps when `sort_to_bottom=False`).
    - `restore_timestamps`: alias for `apply_sort_to_bottom` with `sort_to_bottom=False`.
    - `apply_existing`: reconcile existing imported conversations with current settings
      (sort_to_bottom, project_routing, auto_mark_read, inbox_auto_resolve, archive_on_import).
    - `preview_prune`: read-only count of App clones that `prune_filtered` would remove/keep/protect.
    - `prune_filtered`: safely remove App clones that no longer match current filters (never touches CLI DBs).
    - `remove_imported`: safely remove all (or specified) App clones while protecting diverged/pinned/starred.
    """
    params = dict(params or {})
    app_dir = gemini_dir / "antigravity"
    cli_dir = gemini_dir / "antigravity-cli"
    map_path = app_dir / IMPORT_MAP_FILENAME
    use_hot_reload = cfg["hot_reload"] if hot_reload is None else bool(hot_reload)
    ls_available = use_hot_reload and has_inherited_ls_env()

    raw_ids = params.get("ids")
    wanted_ids: Optional[Set[str]] = (
        {str(x) for x in raw_ids if x} if isinstance(raw_ids, list) and raw_ids else None
    )
    include_protected = bool(params.get("include_protected", False))

    if action == "preview_prune":
        preview = evaluate_prune_candidates(
            gemini_dir=gemini_dir,
            cfg=cfg,
            wanted_ids=wanted_ids,
            include_protected=include_protected,
            remove_all=bool(params.get("remove_all", False)),
        )
        msg = (
            f"Preview: {preview['would_prune']} would be removed, "
            f"{preview['would_keep']} kept ({preview['protected']} protected) "
            f"out of {preview['total_alive']} imported."
        )
        return {
            "status": "ok",
            "message": msg,
            "stats": {
                "total_alive": preview["total_alive"],
                "would_prune": preview["would_prune"],
                "would_keep": preview["would_keep"],
                "protected": preview["protected"],
                "reasons": preview["reasons"],
                "protected_reasons": preview["protected_reasons"],
            },
            "prune_ids": preview["prune_ids"],
        }

    if action in ("prune_filtered", "remove_imported"):
        remove_all = action == "remove_imported"
        plan = evaluate_prune_candidates(
            gemini_dir=gemini_dir,
            cfg=cfg,
            wanted_ids=wanted_ids,
            include_protected=include_protected,
            remove_all=remove_all,
        )
        dry_only = bool(params.get("dry_run", False))
        p_stats: Dict[str, Any] = {
            "total_alive": plan["total_alive"],
            "removed": 0,
            "hot_deleted": 0,
            "kept": plan["would_keep"],
            "protected": plan["protected"],
            "errors": 0,
            "reasons": plan["reasons"],
        }
        if dry_only:
            msg = (
                f"Dry-run '{action}': would remove {plan['would_prune']}, "
                f"keep {plan['would_keep']} (protected={plan['protected']})."
            )
            print(f"[ACTION] {msg}", flush=True)
            return {"status": "ok", "message": msg, "stats": p_stats, "prune_ids": plan["prune_ids"]}

        import_map = load_import_map(map_path, repair=True)
        for old_uuid in plan["prune_ids"]:
            rec = import_map.get(old_uuid)
            app_uuid = _record_app_uuid(rec)
            if not app_uuid or not isinstance(rec, dict):
                continue
            if not include_protected and _detect_protected_reason(
                app_dir,
                app_uuid,
                rec,
                src_db=cli_dir / "conversations" / f"{old_uuid}.db",
                final=True,
            ):
                p_stats["protected"] += 1
                p_stats["kept"] += 1
                continue
            ok, hot_del = _remove_app_clone(app_dir, app_uuid, ls_available=ls_available)
            if ok:
                p_stats["removed"] += 1
                if hot_del:
                    p_stats["hot_deleted"] += 1
                if action == "prune_filtered":
                    import_map.pop(old_uuid, None)
                else:
                    # Keep tombstone entry so watch daemon respects manual removal unless reimport_deleted=true
                    rec["removed_at"] = _now_utc_iso()
                    rec["updated_at"] = rec["removed_at"]
                save_import_map(map_path, import_map)
            else:
                p_stats["errors"] += 1

        msg = (
            f"Action '{action}' done: removed={p_stats['removed']}, "
            f"hot_deleted={p_stats['hot_deleted']}, kept={p_stats['kept']}, "
            f"protected={p_stats['protected']}, errors={p_stats['errors']}"
        )
        print(f"[ACTION] {msg}", flush=True)
        return {
            "status": "ok" if p_stats["errors"] == 0 else "error",
            "message": msg,
            "stats": p_stats,
        }

    stats: Dict[str, int] = {
        "processed": 0,
        "updated": 0,
        "hot_reloaded": 0,
        "hot_replaced": 0,
        "skipped_unchanged": 0,
        "skipped_deleted": 0,
        "skipped_diverged": 0,
        "skipped_missing_source": 0,
        "errors": 0,
    }

    import_map = load_import_map(map_path, repair=True)
    if not import_map:
        return {
            "status": "ok",
            "message": f"Action '{action}' completed: no imported conversations found.",
            "stats": stats,
        }

    proj_list: Optional[List[Tuple[str, str, str]]] = None
    previews: Optional[Dict[str, Tuple[str, str]]] = None

    def ensure_lookups() -> Tuple[List[Tuple[str, str, str]], Dict[str, Tuple[str, str]]]:
        nonlocal proj_list, previews
        if proj_list is None:
            proj_list = load_app_projects(gemini_dir / "config" / "projects")
        if previews is None:
            previews = load_cli_previews(cli_dir / "conversation_summaries.db")
        return proj_list, previews

    if action == "restore_timestamps":
        action_norm = "apply_sort_to_bottom"
        params["sort_to_bottom"] = False
    else:
        action_norm = action

    if action_norm not in (
        "hide_imported",
        "show_imported",
        "mark_imported_read",
        "apply_sort_to_bottom",
        "apply_existing",
    ):
        return {
            "status": "error",
            "message": f"Unsupported action: {action}",
            "stats": stats,
        }

    waiting_for_cleanup = _retry_leftovers(app_dir, import_map, ls_available=ls_available)
    for old_uuid, rec in list(import_map.items()):
        staged_uuid: Optional[str] = None  # new copy that the import map does not know yet
        if wanted_ids is not None and old_uuid not in wanted_ids:
            continue
        app_uuid = _record_app_uuid(rec)
        if not app_uuid:
            continue
        app_db = app_dir / "conversations" / f"{app_uuid}.db"
        if not app_db.exists():
            stats["skipped_deleted"] += 1
            continue

        stats["processed"] += 1
        dst_ann = app_dir / "annotations" / f"{app_uuid}.pbtxt"

        try:
            if action_norm in ("hide_imported", "show_imported"):
                target_archived = action_norm == "hide_imported"
                patch_pbtxt_file(dst_ann, archived=target_archived)
                if ls_available:
                    ok, _, _ = call_conversation_rpc(
                        "UpdateConversation",
                        {"conversationId": app_uuid, "annotations": {"archived": target_archived}},
                    )
                    if ok:
                        stats["hot_reloaded"] += 1
                rec["archived"] = target_archived
                rec["updated_at"] = _now_utc_iso()
                save_import_map(map_path, import_map)
                stats["updated"] += 1

            elif action_norm == "mark_imported_read":
                max_ts = read_db_max_timestamp(app_db)
                view_sec = max(max_ts + 60, int(time.time()))
                want_inbox_resolve = bool(params.get("inbox_auto_resolve", cfg["inbox_auto_resolve"]))
                patch_pbtxt_file(
                    dst_ann,
                    last_user_view_sec=view_sec,
                    clear_marked_as_unread=True,
                    inbox_resolved_sec=view_sec if want_inbox_resolve else None,
                )
                if ls_available:
                    ok, _, _ = call_conversation_rpc(
                        "UpdateConversation",
                        {"conversationId": app_uuid, "annotations": {}},
                    )
                    if ok:
                        stats["hot_reloaded"] += 1
                rec["auto_marked_read"] = True
                if want_inbox_resolve:
                    rec["inbox_resolved"] = True
                rec["updated_at"] = _now_utc_iso()
                save_import_map(map_path, import_map)
                stats["updated"] += 1

            elif action_norm in ("apply_sort_to_bottom", "apply_existing"):
                want_bottom = bool(params.get("sort_to_bottom", cfg["sort_to_bottom"]))
                want_years = max(
                    MIN_SORT_YEARS,
                    min(MAX_SORT_YEARS, int(params.get("sort_to_bottom_years", cfg["sort_to_bottom_years"]))),
                )
                cur_bottom = bool(rec.get("sort_to_bottom", False))
                cur_years = int(rec.get("sort_to_bottom_years", DEFAULT_SORT_TO_BOTTOM_YEARS))
                need_ts_change = (cur_bottom != want_bottom) or (want_bottom and cur_years != want_years)

                src_db = cli_dir / "conversations" / f"{old_uuid}.db"
                need_proj_change = False
                new_target_proj = rec.get("target_project_id")
                uris: List[str] = []
                orig_proj = rec.get("orig_project_id")
                steps = int(rec.get("steps") or 0)

                if action_norm == "apply_existing" and src_db.exists():
                    plist, _ = ensure_lookups()
                    try:
                        steps_now, orig_proj_now, uris, _mode, _tid = inspect_conv_db(src_db)
                        orig_proj = orig_proj_now
                        steps = max(steps, steps_now)
                    except Exception:
                        pass
                    resolved_proj, _, _ = resolve_target_project(
                        orig_proj=orig_proj,
                        uris=uris,
                        proj_list=plist,
                        project_routing=cfg["project_routing"],
                        dedicated_project_id=cfg["dedicated_project_id"],
                        fallback_unmatched_to_standalone=cfg["fallback_unmatched_to_standalone"],
                        prefer_existing=False,
                    )
                    if resolved_proj != rec.get("target_project_id"):
                        need_proj_change = True
                        new_target_proj = resolved_proj

                need_db_rewrite = need_ts_change or need_proj_change

                if need_db_rewrite:
                    if old_uuid in waiting_for_cleanup:
                        raise RuntimeError("an unfinished App copy could not be deleted yet")
                    if not src_db.exists():
                        stats["skipped_missing_source"] += 1
                        continue

                    # App-side divergence guard: never replace if user extended or opened in App
                    if is_conversation_locked(app_dir / "presence", app_uuid):
                        stats["skipped_diverged"] += 1
                        continue
                    if _app_clone_diverged(count_steps_readonly(app_db), _record_int(rec, "steps")):
                        stats["skipped_diverged"] += 1
                        continue

                    # Refresh CLI metadata & source stats
                    plist, preview_map = ensure_lookups()
                    src_stat = src_db.stat()
                    steps_now, orig_proj_now, uris_now, _mode, _tid = inspect_conv_db(src_db)
                    if not uris:
                        uris = uris_now
                    title_raw, preview_raw = preview_map.get(old_uuid, ("", ""))
                    title_hint = title_raw or preview_raw

                    preserved_rpc, preserved_disk = fetch_preserved_annotations(app_uuid, app_dir)
                    # Hot-Replace with a fresh UUID when LS is running so frontend merges do not keep older higher timestamps
                    use_hot_replace = ls_available
                    old_brain_dir = app_dir / "brain" / app_uuid
                    wanted_meta = dict(preserved_disk)
                    if action_norm == "apply_existing" and params.get("sync_archive"):
                        wanted_meta["archived"] = preserved_rpc["archived"] = bool(cfg["archive_on_import"])

                    new_app_uuid, new_traj_id, eff_title, app_mtime_ns, _max_ts = clone_or_update_conversation(
                        old_uuid,
                        src_db,
                        app_dir,
                        cli_dir,
                        new_target_proj if new_target_proj != orig_proj_now else None,
                        existing_app_uuid=None if use_hot_replace else app_uuid,
                        existing_traj_id=None if use_hot_replace else rec.get("trajectory_id"),
                        copy_brain=cfg["copy_brain"],
                        auto_title=cfg["auto_title"],
                        title_hint=title_hint,
                        uris=uris,
                        sort_to_bottom=want_bottom,
                        sort_to_bottom_years=want_years,
                        auto_mark_read=bool(
                            cfg["auto_mark_read"] if action_norm == "apply_existing" else False
                        ),
                        inbox_auto_resolve=bool(
                            cfg["inbox_auto_resolve"] if action_norm == "apply_existing" else False
                        ),
                        archive_on_import=False,
                        import_tags=cfg["import_tags"] or None,
                        preserved_disk_meta=wanted_meta,
                        force_title=preserved_rpc.get("title") or rec.get("title") or None,
                        is_new_import=False,
                        extra_src_brain=old_brain_dir if use_hot_replace else None,
                        prev_steps=_record_int(rec, "steps"),
                    )

                    if new_app_uuid != app_uuid:
                        staged_uuid = new_app_uuid
                    copied_steps = count_steps_readonly(app_dir / "conversations" / f"{new_app_uuid}.db")
                    if copied_steps is not None:
                        steps_now = copied_steps  # the CLI may have added steps since they were counted

                    rpc_ann = _build_rpc_annotations(
                        title=eff_title,
                        preserved_ann=preserved_rpc,
                        archive_on_import=False,
                        import_tags=cfg["import_tags"] or None,
                        is_new=False,
                    )

                    hot_replace_ok = False
                    if ls_available:
                        ok, _ = hot_reload_conversation(new_app_uuid, eff_title, rpc_ann)
                        if ok:
                            stats["hot_reloaded"] += 1
                            hot_replace_ok = use_hot_replace
                    if use_hot_replace and not hot_replace_ok:
                        # Clean up newly staged orphan if LS hot reload failed, keep old intact
                        _discard_copy(app_dir, new_app_uuid, steps_now, ls_available=False, staged_for=old_uuid)
                        stats["errors"] += 1
                        continue
                    if use_hot_replace and _why_not_replace(
                        app_dir,
                        app_uuid,
                        _record_int(rec, "steps"),
                        new_steps=copied_steps or 0,
                        carried_ann=preserved_disk,
                    ):
                        _discard_copy(app_dir, new_app_uuid, steps_now, ls_available=True, staged_for=old_uuid)
                        stats["skipped_diverged"] += 1
                        continue

                    prev_rec = dict(rec)
                    rec["app_uuid"] = new_app_uuid
                    rec["trajectory_id"] = new_traj_id
                    rec["steps"] = steps_now
                    rec["source_mtime_ns"] = src_stat.st_mtime_ns
                    rec["source_size"] = src_stat.st_size
                    rec["source_last_modified_sec"] = resolve_source_last_modified_sec(src_db, src_stat.st_mtime_ns)
                    rec["app_mtime_ns"] = app_mtime_ns
                    rec["orig_project_id"] = orig_proj_now
                    rec["target_project_id"] = new_target_proj
                    rec["title"] = eff_title or rec.get("title", "")
                    rec["sort_to_bottom"] = want_bottom
                    rec["sort_to_bottom_years"] = want_years if want_bottom else 0
                    if action_norm == "apply_existing" and cfg["auto_mark_read"]:
                        rec["auto_marked_read"] = True
                    if action_norm == "apply_existing" and cfg["inbox_auto_resolve"]:
                        rec["inbox_resolved"] = True
                    if "archived" in preserved_rpc:
                        rec["archived"] = bool(preserved_rpc["archived"])
                    rec["updated_at"] = _now_utc_iso()
                    try:
                        save_import_map(map_path, import_map)
                    except Exception:
                        rec.clear()
                        rec.update(prev_rec)
                        raise
                    staged_uuid = None
                    stats["updated"] += 1
                    if use_hot_replace:
                        # The map points at the new copy: only now may the old one go
                        _discard_replaced_copy(app_dir, app_uuid, _record_int(prev_rec, "steps"), preserved_disk)
                        stats["hot_replaced"] += 1
                elif action_norm == "apply_existing":
                    # Only annotation-level updates needed (auto_mark_read / inbox_auto_resolve / archive)
                    ann_changed = False
                    rpc_patch: Dict[str, Any] = {}
                    disk_meta = read_pbtxt_metadata(dst_ann)
                    max_ts = read_db_max_timestamp(app_db)
                    now_sec = int(time.time())
                    view_sec: Optional[int] = None
                    clear_unread = False
                    resolved_sec: Optional[int] = None
                    want_arch: Optional[bool] = None

                    if cfg["auto_mark_read"]:
                        cur_view = int(disk_meta.get("last_user_view_time_sec") or 0)
                        if disk_meta.get("marked_as_unread") or cur_view < max_ts:
                            view_sec = max(max_ts + 60, now_sec)
                            clear_unread = True
                            ann_changed = True
                    if cfg["inbox_auto_resolve"]:
                        cur_res = int(disk_meta.get("inbox_resolved_at_sec") or 0)
                        if cur_res < max_ts:
                            resolved_sec = max(max_ts + 60, now_sec)
                            ann_changed = True
                    if params.get("sync_archive"):
                        desired_arch = bool(cfg["archive_on_import"])
                        if bool(disk_meta.get("archived", False)) != desired_arch:
                            want_arch = desired_arch
                            rpc_patch["archived"] = desired_arch
                            ann_changed = True

                    if not ann_changed:
                        stats["skipped_unchanged"] += 1
                        continue

                    patch_pbtxt_file(
                        dst_ann,
                        last_user_view_sec=view_sec,
                        clear_marked_as_unread=clear_unread,
                        inbox_resolved_sec=resolved_sec,
                        archived=want_arch,
                    )
                    if ls_available:
                        ok, _, _ = call_conversation_rpc(
                            "UpdateConversation",
                            {"conversationId": app_uuid, "annotations": rpc_patch},
                        )
                        if ok:
                            stats["hot_reloaded"] += 1
                    if view_sec is not None:
                        rec["auto_marked_read"] = True
                    if resolved_sec is not None:
                        rec["inbox_resolved"] = True
                    if want_arch is not None:
                        rec["archived"] = want_arch
                    rec["updated_at"] = _now_utc_iso()
                    save_import_map(map_path, import_map)
                    stats["updated"] += 1
                else:
                    stats["skipped_unchanged"] += 1
        except AppCopyChangedError as e:
            stats["skipped_diverged"] += 1
            print(f"[WARN] Kept App copy {app_uuid[:8]}.. as it is ({e}).", flush=True)
        except Exception as e:
            stats["errors"] += 1
            print(f"[WARN] Batch action '{action}' failed for {old_uuid[:8]}..: {e}", flush=True)
            if staged_uuid:
                staged_steps = count_steps_readonly(app_dir / "conversations" / f"{staged_uuid}.db") or 0
                _discard_copy(app_dir, staged_uuid, staged_steps, ls_available=ls_available, staged_for=old_uuid)

    msg = (
        f"Action '{action}' done: updated={stats['updated']}, "
        f"hot_reloaded={stats['hot_reloaded']}, hot_replaced={stats['hot_replaced']}, "
        f"unchanged={stats['skipped_unchanged']}, deleted={stats['skipped_deleted']}, "
        f"diverged={stats['skipped_diverged']}, errors={stats['errors']}"
    )
    print(f"[ACTION] {msg}", flush=True)
    return {
        "status": "ok" if stats["errors"] == 0 else "error",
        "message": msg,
        "stats": stats,
    }


class SyncCache:
    """What the watch daemon learned from files that have not changed since.

    Holds facts, never verdicts: filters, project routing and the clock are applied again on
    every pass, so a config edit takes effect at once without re-reading any database. Each
    entry is valid only for the exact file state it was read from.
    """

    def __init__(self) -> None:
        self._entries: Dict[Tuple[str, str], Tuple[Any, Any]] = {}
        self._used: Set[Tuple[str, str]] = set()

    def get(self, kind: str, path: Path, state: Any, read: Callable[[], _T]) -> _T:
        key = (kind, str(path))
        self._used.add(key)
        hit = self._entries.get(key)
        if hit is not None and hit[0] == state:
            return hit[1]
        value = read()
        self._entries[key] = (state, value)
        return value

    def forget(self, kind: str, path: Path) -> None:
        """Drop a value that turned out to be incomplete; it is read again next time."""
        self._entries.pop((kind, str(path)), None)

    def count_steps(self, db_path: Path) -> Optional[int]:
        """`count_steps_readonly` that remembers successful counts."""
        state = _sqlite_source_signature(db_path)
        steps = self.get("steps", db_path, state, lambda: count_steps_readonly(db_path))
        if steps is None:
            self.forget("steps", db_path)
        return steps

    def end_pass(self) -> None:
        """Forget files that no longer matter, so a long-running daemon does not grow."""
        self._entries = {k: v for k, v in self._entries.items() if k in self._used}
        self._used = set()


class _ImportCap:
    """Keeps at most `limit` imported App copies: the newest ones (`filters.max_imported_total`).

    A newer conversation takes the place of the oldest copy that may be removed. Copies that
    `_detect_protected_reason` protects (continued in the App, pinned, starred, in use,
    unreadable, or without a CLI source) are never evicted, but they do occupy a place.
    """

    def __init__(
        self,
        *,
        limit: int,
        app_dir: Path,
        cli_convs: Path,
        import_map: Dict[str, dict],
        source_mtimes: Dict[str, int],
        cache: SyncCache,
    ) -> None:
        self.limit = limit
        self._app_dir = app_dir
        self._cli_convs = cli_convs
        self._cache = cache
        self._map = import_map
        self._protected: Set[str] = set()
        self._waiting = 0
        self._ages: Dict[str, Tuple[int, str]] = {}  # cli_uuid -> sort key, copies on disk only
        if limit <= 0:
            return
        for old_uuid, rec in import_map.items():
            app_uuid = _record_app_uuid(rec)
            if not app_uuid or not (app_dir / "conversations" / f"{app_uuid}.db").exists():
                continue
            mtime_ns = source_mtimes.get(old_uuid, 0)
            ts = _record_int(rec, "source_last_modified_sec") or _record_int(rec, "source_mtime_ns") // 10**9
            if mtime_ns and mtime_ns != _record_int(rec, "source_mtime_ns"):
                # Continued in the CLI since the last import (perhaps right now)
                ts = max(ts, mtime_ns // 10**9)
            self._ages[old_uuid] = (ts, old_uuid)

    @property
    def is_full(self) -> bool:
        return self.limit > 0 and len(self._ages) >= self.limit

    def is_older_than_all(self, ts_sec: int) -> bool:
        """True when a conversation of that age could not replace any copy, protected or not."""
        return bool(self._ages) and ts_sec < min(self._ages.values())[0]

    def pick_victims(self, old_uuid: str, ts_sec: int) -> Optional[List[str]]:
        """Return the copies to remove so that `old_uuid` can come in, or None if it has to wait.

        One copy makes room. If an earlier removal failed (or the limit was lowered) a second one
        goes too, so the count moves back towards the limit.
        """
        need = min(2, len(self._ages) - self.limit + 1)
        victims: List[str] = []
        for ts, cand in sorted(self._ages.values()):
            if (ts, cand) >= (ts_sec, old_uuid):
                break
            rec = self._map.get(cand)
            if rec is None or cand in self._protected:  # None: only "imported" by a dry run
                continue
            if _detect_protected_reason(
                self._app_dir,
                _record_app_uuid(rec),
                rec,
                src_db=self._cli_convs / f"{cand}.db",
                count_steps=self._cache.count_steps,
            ):
                self._protected.add(cand)
                continue
            victims.append(cand)
            if len(victims) == need:
                return victims
        return None

    def is_blocked(self, ts_sec: int) -> bool:
        """After `pick_victims` returned None: is a protected copy holding this one's place?

        Without protected copies it would simply not be one of the newest N. Every protected
        older copy holds exactly one place, so at most that many conversations are waiting.
        """
        holding = sum(1 for cand in self._protected if self._ages[cand][0] <= ts_sec)
        if self._waiting >= holding:
            return False
        self._waiting += 1
        return True

    def is_still_removable(self, old_uuid: str) -> bool:
        """Check again right before deleting: importing takes time and the user may have typed."""
        rec = self._map.get(old_uuid)
        return rec is not None and not _detect_protected_reason(
            self._app_dir, _record_app_uuid(rec), rec, src_db=self._cli_convs / f"{old_uuid}.db", final=True
        )

    def add(self, old_uuid: str, ts_sec: int) -> None:
        if self.limit > 0:
            self._ages[old_uuid] = (ts_sec, old_uuid)

    def discard(self, old_uuid: str) -> None:
        self._ages.pop(old_uuid, None)


def _dir_signature(directory: Path) -> Tuple[Tuple[str, int, int], ...]:
    """Names, mtimes and sizes of the JSON files in `directory`."""
    try:
        with os.scandir(directory) as it:
            return tuple(
                sorted(
                    (e.name, e.stat().st_mtime_ns, e.stat().st_size) for e in it if e.name.endswith(".json")
                )
            )
    except OSError:
        return ()


def run_sync_pass(*, gemini_dir: Path, do_apply: bool, **options: Any) -> Dict[str, int]:
    """Run one pass (options: see `_run_sync_pass`); only one process may apply changes at a time."""
    if not do_apply or not (gemini_dir / "antigravity-cli" / "conversations").exists():
        return _run_sync_pass(gemini_dir=gemini_dir, do_apply=do_apply, **options)
    with _only_writer(gemini_dir / "antigravity"):
        return _run_sync_pass(gemini_dir=gemini_dir, do_apply=do_apply, **options)


def _run_sync_pass(
    *,
    gemini_dir: Path,
    do_apply: bool,
    wanted_ids: Optional[Set[str]],
    min_steps: int = 1,
    limit: int = 0,
    keep_project: bool = False,
    copy_brain: bool = True,
    auto_title: bool = True,
    include_active: bool = False,
    reimport_deleted: bool = False,
    hot_reload: bool = False,
    quiet_noop: bool = False,
    pending_hot_reload: Optional[Dict[str, Any]] = None,
    config: Optional[Dict[str, Any]] = None,
    ignore_disabled: bool = False,
    cache: Optional[SyncCache] = None,
) -> Dict[str, int]:
    cache = cache if cache is not None else SyncCache()
    app_dir = gemini_dir / "antigravity"
    cli_dir = gemini_dir / "antigravity-cli"
    cli_convs = cli_dir / "conversations"
    map_path = app_dir / IMPORT_MAP_FILENAME

    # Build effective configuration (supports both new `config` dict and legacy kwargs)
    if config is not None:
        cfg = copy.deepcopy(config)
    else:
        cfg = default_config()
        cfg["copy_brain"] = copy_brain
        cfg["auto_title"] = auto_title
        cfg["include_active"] = include_active
        cfg["reimport_deleted"] = reimport_deleted
        cfg["hot_reload"] = hot_reload
        cfg["project_routing"] = "keep" if keep_project else "match"
        cfg["filters"]["min_steps"] = min_steps

    eff_copy_brain = bool(cfg["copy_brain"])
    eff_auto_title = bool(cfg["auto_title"])
    eff_include_active = bool(cfg["include_active"])
    eff_reimport_deleted = bool(cfg["reimport_deleted"])
    eff_hot_reload = bool(cfg["hot_reload"])
    eff_auto_mark_read = bool(cfg["auto_mark_read"])
    eff_inbox_auto_resolve = bool(cfg["inbox_auto_resolve"])
    eff_sort_to_bottom = bool(cfg["sort_to_bottom"])
    eff_sort_years = int(cfg["sort_to_bottom_years"])
    eff_archive_on_import = bool(cfg["archive_on_import"])
    eff_import_tags = list(cfg.get("import_tags") or [])
    eff_routing = str(cfg.get("project_routing") or "match")
    eff_dedicated_proj = str(cfg.get("dedicated_project_id") or "")
    eff_fallback_standalone = bool(cfg.get("fallback_unmatched_to_standalone", True))
    filters_cfg = cfg["filters"]

    stats = {
        "created": 0,
        "updated": 0,
        "remapped": 0,
        "hot_reloaded": 0,
        "skipped_unchanged": 0,
        "skipped_deleted": 0,
        "skipped_diverged": 0,
        "skipped_active": 0,
        "skipped_min_steps": 0,
        "skipped_filtered": 0,
        "skipped_cap": 0,
        "evicted": 0,
        "skipped_invalid_record": 0,
        "skipped_unreadable": 0,
        "errors": 0,
    }

    if not cfg.get("enabled", True) and not ignore_disabled:
        if not quiet_noop:
            print("[PAUSED] Sync is disabled in configuration (enabled=false).", flush=True)
        return stats

    if not cli_convs.exists():
        return stats

    # Raises ImportMapError before anything is cloned, deleted or saved.
    import_map = load_import_map(map_path, repair=do_apply)
    map_dirty = False

    waiting_for_cleanup = (
        _retry_leftovers(app_dir, import_map, ls_available=eff_hot_reload and has_inherited_ls_env())
        if do_apply
        else set()
    )

    unanswered: Set[str] = set()  # App copies that got no answer since the App last answered

    def app_is_silent() -> bool:
        """One conversation the App chokes on proves nothing; without a second one the others go on."""
        return len(unanswered) >= 2

    def note_answer(copy_id: str, reason: str) -> None:
        if not reason.startswith("err:"):
            unanswered.clear()
        elif reason in ("err:TimeoutError", "err:timeout", "err:URLError"):  # not a dropped connection
            unanswered.add(copy_id)

    # Retry any pending hot-reloads from previous ticks (e.g. App LS still warming up)
    if do_apply and eff_hot_reload and pending_hot_reload:
        for aid in list(pending_hot_reload.keys()):
            if not (app_dir / "conversations" / f"{aid}.db").exists():
                del pending_hot_reload[aid]  # removed meanwhile
                continue
            val = pending_hot_reload[aid]
            if isinstance(val, dict):
                ok, reason = hot_reload_conversation(aid, None, val)
            else:
                ok, reason = hot_reload_conversation(aid, val)
            note_answer(aid, reason)
            if ok:
                stats["hot_reloaded"] += 1
                del pending_hot_reload[aid]
            elif reason.startswith("err:"):
                # To the end, so that it cannot keep the others from being tried next time
                pending_hot_reload[aid] = pending_hot_reload.pop(aid)
                if app_is_silent():
                    break  # do not wait for the timeout of every other one, too

    # Fast scandir pass (stat-only) to find candidates without touching SQLite for unchanged rows
    db_entries: List[Tuple[Path, int, int]] = []
    wal_stats: Dict[str, Tuple[int, int]] = {}  # only `-wal` files with content
    with os.scandir(cli_convs) as it:
        for ent in it:
            if ent.name.endswith((".db", ".db-wal")) and ent.is_file():
                try:
                    # Not ent.stat(): NTFS updates the directory entry of an open file lazily
                    st = os.stat(ent.path)
                except OSError:
                    continue
                if ent.name.endswith(".db"):
                    db_entries.append((Path(ent.path), st.st_mtime_ns, st.st_size))
                elif st.st_size > 0:
                    wal_stats[ent.name[: -len("-wal")]] = (st.st_mtime_ns, st.st_size)
    # Steps that still live in the WAL do not change the main file: count both as one source
    db_entries = [
        (path, max(mtime, wal_stats[path.name][0]), size + wal_stats[path.name][1])
        if path.name in wal_stats
        else (path, mtime, size)
        for path, mtime, size in db_entries
    ]
    db_entries.sort(key=lambda x: x[1], reverse=True)

    projects: Optional[List[Tuple[str, str, str]]] = None
    project_names: Optional[Dict[str, str]] = None
    previews: Optional[Dict[str, Tuple[str, str]]] = None

    def ensure_lookups() -> Tuple[
        List[Tuple[str, str, str]], Dict[str, str], Dict[str, Tuple[str, str]]
    ]:
        nonlocal projects, project_names, previews
        if projects is None or project_names is None or previews is None:
            proj_dir = gemini_dir / "config" / "projects"
            proj_state = _dir_signature(proj_dir)
            projects = (
                []
                if eff_routing == "keep"
                else cache.get("projects", proj_dir, proj_state, lambda: load_app_projects(proj_dir))
            )
            project_names = cache.get(
                "project_names", proj_dir, proj_state, lambda: load_project_name_map(proj_dir)
            )
            sum_db = cli_dir / "conversation_summaries.db"
            previews = cache.get(
                "previews", sum_db, _sqlite_source_signature(sum_db), lambda: load_cli_previews(sum_db)
            )
            # The loaders skip what they cannot read; only complete results may be kept
            if len(project_names) < len(proj_state) + 2:  # + the two built-in names
                cache.forget("projects", proj_dir)
                cache.forget("project_names", proj_dir)
            if not previews:
                cache.forget("previews", sum_db)
        return projects, project_names, previews

    max_age_days = int(filters_cfg.get("max_age_days", 0) or 0)
    now_sec = int(time.time())
    oldest_allowed_sec = now_sec - max_age_days * 86400 if max_age_days > 0 else 0
    cap = _ImportCap(
        limit=int(filters_cfg.get("max_imported_total", 0) or 0),
        app_dir=app_dir,
        cli_convs=cli_convs,
        import_map=import_map,
        source_mtimes={path.stem: mtime for path, mtime, _size in db_entries},
        cache=cache,
    )

    def evict(victim: str) -> bool:
        """Remove one App copy to make room; the CLI source and its database stay untouched."""
        app_uuid = _record_app_uuid(import_map.get(victim))
        title = str((import_map.get(victim) or {}).get("title") or "")
        if do_apply:
            if not cap.is_still_removable(victim):
                return False
            removed, _hot = _remove_app_clone(
                app_dir,
                app_uuid,
                ls_available=eff_hot_reload and has_inherited_ls_env() and not app_is_silent(),
            )
            if not removed:
                stats["errors"] += 1
                print(f"[WARN] Could not remove App copy {app_uuid[:8]}.. to make room.", flush=True)
                return False
            del import_map[victim]
            save_import_map(map_path, import_map)
        cap.discard(victim)
        stats["evicted"] += 1
        print(
            f"[{'EVICTED' if do_apply else 'WOULD EVICT'}] {victim[:8]}.. (App copy {app_uuid[:8]}..) | "
            f"limit={cap.limit} | {title[:60]}",
            flush=True,
        )
        return True

    processed = 0
    fresh_read = False
    for db_path, src_mtime_ns, src_size in db_entries:
        old_uuid = db_path.stem
        if wanted_ids is not None and old_uuid not in wanted_ids:
            continue

        existing = import_map.get(old_uuid)
        is_update = False

        if old_uuid in import_map and not _record_app_uuid(existing):
            # Importing would overwrite the entry and lose whatever it was meant to say.
            stats["skipped_invalid_record"] += 1
            if not quiet_noop:
                print(f"[WARN] Import map entry for {old_uuid[:8]}.. is malformed; conversation skipped.", flush=True)
            continue

        if existing:
            app_uuid = existing.get("app_uuid", "")
            app_db = app_dir / "conversations" / f"{app_uuid}.db"

            # Respect user deleting the synced clone inside the App
            if app_uuid and not app_db.exists():
                if not eff_reimport_deleted:
                    stats["skipped_deleted"] += 1
                    continue
                existing = None
            else:
                prev_mtime = existing.get("source_mtime_ns")
                prev_size = existing.get("source_size")
                if prev_mtime == src_mtime_ns and prev_size == src_size:
                    stats["skipped_unchanged"] += 1
                    continue
                is_update = True

        # A file is never older than the newest step inside it: too old by mtime needs no reading
        src_mtime_sec = src_mtime_ns // 1_000_000_000
        if not is_update and (
            src_mtime_sec < oldest_allowed_sec or (cap.is_full and cap.is_older_than_all(src_mtime_sec))
        ):
            stats["skipped_filtered"] += 1
            continue

        # Check CLI active lock / WAL before touching SQLite
        # (an empty `-wal` is what a read-only visitor leaves behind, not an active session)
        has_wal = db_path.name in wal_stats
        if not eff_include_active and (has_wal or is_conversation_locked(cli_dir / "presence", old_uuid)):
            stats["skipped_active"] += 1
            continue

        def read_facts(path: Path = db_path) -> Any:
            nonlocal fresh_read
            fresh_read = True
            try:
                return inspect_conv_db(path)
            except sqlite3.Error as exc:
                if _is_permanent_sqlite_error(exc):
                    return exc
                raise

        fresh_read = False
        try:
            facts = cache.get("facts", db_path, _sqlite_source_signature(db_path), read_facts)
            if isinstance(facts, Exception):
                if not fresh_read:  # reported when it was read
                    stats["skipped_unreadable"] += 1
                    continue
                raise facts
            steps, orig_proj, uris, mode, _ = facts
        except Exception as e:
            stats["errors"] += 1
            print(f"[WARN] Failed reading {old_uuid[:8]}..: {e}", flush=True)
            continue

        min_steps_val = int(filters_cfg.get("min_steps", 1))
        if steps < min_steps_val:
            stats["skipped_min_steps"] += 1
            continue

        # Fast-path mode filter before loading summary DB / project lookups
        if filters_cfg.get("exclude_non_interactive") and mode == INTERACTION_MODE_NON_INTERACTIVE:
            stats["skipped_filtered"] += 1
            continue
        allowed_modes = filters_cfg.get("interaction_modes") or []
        if allowed_modes and (mode is None or mode not in allowed_modes):
            stats["skipped_filtered"] += 1
            continue

        if is_update and existing:
            prev_steps = _record_int(existing, "steps")
            if steps <= prev_steps:
                if do_apply and (
                    existing.get("source_mtime_ns") != src_mtime_ns
                    or existing.get("source_size") != src_size
                ):
                    existing["source_mtime_ns"] = src_mtime_ns
                    existing["source_size"] = src_size
                    map_dirty = True
                stats["skipped_unchanged"] += 1
                continue

            # App-side divergence guard: never overwrite if user opened or extended conversation in App
            app_uuid = existing["app_uuid"]
            app_db = app_dir / "conversations" / f"{app_uuid}.db"
            if is_conversation_locked(app_dir / "presence", app_uuid):
                stats["skipped_diverged"] += 1
                continue
            if _app_clone_diverged(cache.count_steps(app_db), prev_steps):
                stats["skipped_diverged"] += 1
                continue

        proj_list, proj_name_map, preview_map = ensure_lookups()

        target_proj, matched_label, was_remapped = resolve_target_project(
            orig_proj=orig_proj,
            uris=uris,
            proj_list=proj_list,
            project_routing=eff_routing,
            dedicated_project_id=eff_dedicated_proj,
            fallback_unmatched_to_standalone=eff_fallback_standalone,
            existing_target_project_id=(existing.get("target_project_id") if (is_update and existing) else None),
            prefer_existing=bool(is_update and existing),
        )

        title, preview = preview_map.get(old_uuid, ("", ""))
        title_hint = title or preview
        src_ann = cli_dir / "annotations" / f"{old_uuid}.pbtxt"
        src_last_mod_sec = 0
        if max_age_days > 0 or cap.is_full:
            src_last_mod_sec = cache.get(
                "last_modified",
                db_path,
                _sqlite_source_signature(db_path),
                lambda: resolve_source_last_modified_sec(db_path, src_mtime_ns),
            )
        filter_reason: Optional[str] = None
        # Titles come last: they need another file per conversation, most are already filtered out
        for with_titles in (False, True) if filters_cfg.get("exclude_title_regex") else (False,):
            filter_reason = filter_reason or evaluate_filters(
                filters_cfg=filters_cfg,
                steps=steps,
                interaction_mode=mode,
                uris=uris,
                orig_proj=orig_proj,
                target_proj=target_proj,
                project_names=proj_name_map,
                title_candidates=(
                    (title, preview, compose_title(src_ann, title_hint, uris, eff_auto_title) or "")
                    if with_titles
                    else ()
                ),
                source_ts_sec=src_last_mod_sec,
                now_sec=now_sec,
            )
        if filter_reason is not None:
            if filter_reason == "min_steps":
                stats["skipped_min_steps"] += 1
            else:
                stats["skipped_filtered"] += 1
            continue

        victims: List[str] = []
        if not is_update and cap.is_full:
            picked = cap.pick_victims(old_uuid, src_last_mod_sec)
            if picked is None:
                stats["skipped_cap" if cap.is_blocked(src_last_mod_sec) else "skipped_filtered"] += 1
                continue
            victims = picked
            # Surplus copies go first; if that fails the count must not grow any further
            if len(victims) > 1 and not evict(victims.pop(0)):
                stats["skipped_cap"] += 1
                continue

        if old_uuid in waiting_for_cleanup:
            stats["errors"] += 1
            print(f"[WARN] {old_uuid[:8]}.. waits: an unfinished App copy could not be deleted yet.", flush=True)
            continue

        if was_remapped:
            stats["remapped"] += 1

        if do_apply:
            use_hot_replace = bool(is_update and existing and eff_hot_reload and has_inherited_ls_env())
            if use_hot_replace and app_is_silent():
                stats["errors"] += 1  # it could only be rolled back again
                continue
            old_app_uuid = existing["app_uuid"] if (is_update and existing) else None
            preserved_rpc: Dict[str, Any] = {}
            preserved_disk: Dict[str, Any] = {}
            if use_hot_replace and old_app_uuid:
                preserved_rpc, preserved_disk = fetch_preserved_annotations(old_app_uuid, app_dir)
            elif is_update and old_app_uuid:
                preserved_disk = read_pbtxt_metadata(app_dir / "annotations" / f"{old_app_uuid}.pbtxt")

            old_brain_dir = (app_dir / "brain" / old_app_uuid) if (use_hot_replace and old_app_uuid) else None

            try:
                app_uuid, traj_id, eff_title, app_mtime_ns, _max_ts = clone_or_update_conversation(
                    old_uuid,
                    db_path,
                    app_dir,
                    cli_dir,
                    target_proj if target_proj != orig_proj else None,
                    existing_app_uuid=None if use_hot_replace else old_app_uuid,
                    existing_traj_id=None
                    if use_hot_replace
                    else (existing.get("trajectory_id") if (is_update and existing) else None),
                    copy_brain=eff_copy_brain,
                    auto_title=eff_auto_title,
                    title_hint=title_hint,
                    uris=uris,
                    sort_to_bottom=eff_sort_to_bottom,
                    sort_to_bottom_years=eff_sort_years,
                    auto_mark_read=eff_auto_mark_read,
                    inbox_auto_resolve=eff_inbox_auto_resolve,
                    archive_on_import=eff_archive_on_import,
                    import_tags=eff_import_tags or None,
                    preserved_disk_meta=preserved_disk or None,
                    force_title=preserved_rpc.get("title") or None,
                    is_new_import=not is_update,
                    extra_src_brain=old_brain_dir,
                    prev_steps=_record_int(existing, "steps") if existing else None,
                )
            except AppCopyChangedError as e:
                stats["skipped_diverged"] += 1
                print(f"[WARN] Kept App copy {old_app_uuid[:8]}.. as it is ({e}).", flush=True)
                continue
            except Exception as e:
                stats["errors"] += 1
                print(f"[WARN] Failed syncing {old_uuid[:8]}..: {e}", flush=True)
                continue
            # The CLI may have added steps since they were counted. Recording too few would make this
            # copy look continued in the App, and it would never be updated again.
            copied_steps = count_steps_readonly(app_dir / "conversations" / f"{app_uuid}.db")
            if copied_steps is not None:
                steps = copied_steps

            rpc_ann = _build_rpc_annotations(
                title=eff_title,
                preserved_ann=preserved_rpc or None,
                archive_on_import=eff_archive_on_import,
                import_tags=eff_import_tags or None,
                is_new=not is_update,
            )

            hr_note = ""
            hot_replace_ok = False
            if eff_hot_reload:
                if app_is_silent():
                    ok, reason = False, "postponed"
                else:
                    ok, reason = hot_reload_conversation(app_uuid, eff_title, rpc_ann)
                    note_answer(old_app_uuid or app_uuid, reason)
                if ok:
                    stats["hot_reloaded"] += 1
                    hot_replace_ok = use_hot_replace
                    hr_note = " | hot_replace=ok" if use_hot_replace else " | hot_reload=ok"
                else:
                    hr_note = f" | hot_reload={reason}"
                    if pending_hot_reload is not None and reason != "no_inherited_ls_env":
                        pending_hot_reload[app_uuid] = rpc_ann

            if use_hot_replace and existing and old_app_uuid:
                changed_in_app = hot_replace_ok and _why_not_replace(
                    app_dir,
                    old_app_uuid,
                    _record_int(existing, "steps"),
                    new_steps=copied_steps or 0,
                    carried_ann=preserved_disk,
                )
                if not hot_replace_ok or changed_in_app:
                    # Roll back the staged clone so the existing App UUID stays, without duplicates
                    _discard_copy(app_dir, app_uuid, steps, ls_available=hot_replace_ok, staged_for=old_uuid)
                    if pending_hot_reload is not None:
                        pending_hot_reload.pop(app_uuid, None)
                    stats["skipped_diverged" if changed_in_app else "errors"] += 1
                    why = f"App copy is {changed_in_app}" if changed_in_app else hr_note.strip()
                    print(
                        f"[WARN] Hot-replace aborted for {old_uuid[:8]}.. ({why}); keeping existing copy.",
                        flush=True,
                    )
                    continue

            if src_last_mod_sec <= 0:
                src_last_mod_sec = resolve_source_last_modified_sec(db_path, src_mtime_ns)

            now_iso = _now_utc_iso()
            import_map[old_uuid] = {
                "app_uuid": app_uuid,
                "trajectory_id": traj_id,
                "steps": steps,
                "source_mtime_ns": src_mtime_ns,
                "source_size": src_size,
                "source_last_modified_sec": src_last_mod_sec,
                "app_mtime_ns": app_mtime_ns,
                "orig_project_id": orig_proj,
                "target_project_id": target_proj,
                "title": eff_title or "",
                "interaction_mode": mode,
                "archived": bool(rpc_ann.get("archived", False)),
                "auto_marked_read": eff_auto_mark_read,
                "inbox_resolved": eff_inbox_auto_resolve,
                "sort_to_bottom": eff_sort_to_bottom,
                "sort_to_bottom_years": eff_sort_years if eff_sort_to_bottom else 0,
                "imported_at": (existing or {}).get("imported_at", now_iso),
                "updated_at": now_iso,
            }
            try:
                save_import_map(map_path, import_map)
            except Exception as e:
                # Not recorded means not imported: a copy nobody tracks would come back every pass
                if app_uuid != old_app_uuid:
                    _discard_copy(
                        app_dir,
                        app_uuid,
                        steps,
                        ls_available=eff_hot_reload and has_inherited_ls_env(),
                        staged_for=old_uuid,
                    )
                    if pending_hot_reload is not None:
                        pending_hot_reload.pop(app_uuid, None)
                if existing is not None:
                    import_map[old_uuid] = existing
                else:
                    import_map.pop(old_uuid, None)
                stats["errors"] += 1
                print(f"[WARN] Failed recording {old_uuid[:8]}..: {e}", flush=True)
                continue
            map_dirty = False

            # The map points at the new copy: only now may the old one go
            if hot_replace_ok and old_app_uuid and old_app_uuid != app_uuid:
                hr_note += _discard_replaced_copy(
                    app_dir, old_app_uuid, _record_int(existing or {}, "steps"), preserved_disk
                )

            verb = "HOT-REPLACED" if hot_replace_ok else ("UPDATED" if is_update else "CLONED")
            stats["updated" if is_update else "created"] += 1
            cap.add(old_uuid, src_last_mod_sec)
            flags_note = ""
            if eff_auto_mark_read:
                flags_note += " | read"
            if eff_sort_to_bottom:
                flags_note += f" | bottom(-{eff_sort_years}y)"
            if rpc_ann.get("archived"):
                flags_note += " | archived"
            print(
                f"[{verb}] {old_uuid[:8]}.. -> {app_uuid[:8]}.. | steps={steps} | "
                f"proj={matched_label}{flags_note}{hr_note}",
                flush=True,
            )
        else:
            verb = "WOULD UPDATE" if is_update else "WOULD CLONE"
            stats["updated" if is_update else "created"] += 1
            cap.add(old_uuid, src_last_mod_sec or src_mtime_sec)
            print(
                f"[{verb}] {old_uuid[:8]}.. | steps={steps} | mode={mode} | "
                f"proj={matched_label} | bottom={eff_sort_to_bottom} | "
                f"auto_read={eff_auto_mark_read} | archive={eff_archive_on_import}",
                flush=True,
            )

        # Only now that the newer conversation is safely in place may an old copy go
        for victim in victims:
            evict(victim)

        processed += 1
        if limit and processed >= limit:
            break

    if do_apply and map_dirty:
        save_import_map(map_path, import_map)
    if wanted_ids is None and not limit:
        cache.end_pass()

    if stats["skipped_cap"] and not quiet_noop:
        print(
            f"[LIMIT] {stats['skipped_cap']} newer conversation(s) are waiting: the limit of {cap.limit} is "
            "reached and their places are held by older App copies that are protected. Raise max_imported_total or remove copies in the App.",
            flush=True,
        )

    if not quiet_noop or stats["created"] or stats["updated"] or stats["hot_reloaded"] or stats["errors"]:
        mode_label = "APPLY" if do_apply else "DRY-RUN"
        print(
            f"Summary ({mode_label}): created={stats['created']}, updated={stats['updated']}, "
            f"remapped={stats['remapped']}, hot_reloaded={stats['hot_reloaded']}, "
            f"unchanged={stats['skipped_unchanged']}, active={stats['skipped_active']}, "
            f"min_steps={stats['skipped_min_steps']}, filtered={stats['skipped_filtered']}, "
            f"deleted={stats['skipped_deleted']}, diverged={stats['skipped_diverged']}, "
            f"evicted={stats['evicted']}, waiting={stats['skipped_cap']}, errors={stats['errors']}",
            flush=True,
        )
    return stats


class StatusReporter:
    """Writes `cli_sync_status.json` only when meaningful state changes (SSD-friendly)."""

    def __init__(self, status_path: Path) -> None:
        self.status_path = status_path
        self._last_fingerprint: Optional[str] = None

    def write(self, payload: Dict[str, Any], *, force: bool = False) -> None:
        comparable = {k: v for k, v in payload.items() if k != "updated_at"}
        fp = json.dumps(comparable, sort_keys=True, ensure_ascii=False)
        if not force and fp == self._last_fingerprint:
            return
        full = dict(payload)
        full["updated_at"] = _now_utc_iso()
        try:
            # Heartbeat only: regenerated on the next change, so skip the fsync.
            try:
                _atomic_write_json(self.status_path, full, durable=False)
            except UnicodeEncodeError:  # half of an emoji in the config or a request, valid in JSON
                text = json.dumps(full, indent=2, ensure_ascii=True) + "\n"
                _atomic_write_text(self.status_path, text, durable=False)
            self._last_fingerprint = fp
        except OSError:
            pass


def _pending_action_requests(req_path: Path) -> List[Path]:
    """Return the waiting request files, oldest first. Queue names start with a fixed-width time."""
    queue_dir = req_path.parent / ACTION_QUEUE_DIRNAME
    try:
        queued = sorted(n for n in os.listdir(queue_dir) if n.endswith(".json") and not n.startswith("."))
    except OSError:
        queued = []
    first = [req_path] if req_path.exists() else []
    return first + [queue_dir / name for name in queued]


def consume_action_request(req_path: Path) -> Optional[Tuple[Optional[Dict[str, Any]], Optional[str]]]:
    """Take the oldest pending action request, if any, and return `(request, error)`."""
    for path in _pending_action_requests(req_path):
        taken = _take_action_request(path)
        if taken is not None:
            return taken
    return None


def _take_action_request(req_path: Path) -> Optional[Tuple[Optional[Dict[str, Any]], Optional[str]]]:
    """Read and remove one request file; None if it is gone or cannot be claimed right now.

    The file is claimed by renaming it, so it runs at most once and a request written meanwhile
    is not deleted unread. Whatever is wrong with it becomes an error, never an exception: it
    would otherwise be there again after every restart.
    """
    claimed = req_path.with_name(f".{req_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.claimed")
    try:
        os.replace(req_path, claimed)
    except OSError:
        return None  # none there, or still being written: look again on the next tick
    try:
        parsed = json.loads(_read_text_bounded(claimed, max_bytes=MAX_ACTION_REQUEST_BYTES))
    except (OSError, ValueError, RecursionError) as e:
        return None, f"Invalid action request JSON: {e}"
    finally:
        try:
            claimed.unlink()
        except OSError:
            pass
    if not isinstance(parsed, dict) or not parsed.get("action"):
        return None, "Action request must be a JSON object with an 'action' field"
    return parsed, None


# What the sync reads from a CLI database. If an `agy` update changes this, --self-check says so.
_REQUIRED_COLUMNS = {
    "steps": {"metadata", "step_payload"},
    "trajectory_meta": {"trajectory_id", "cascade_id", "source"},
    "trajectory_metadata_blob": {"id", "data"},
}


def run_self_check(gemini_dir: Path, cfg: Dict[str, Any], cfg_err: Optional[str]) -> int:
    """Print a read-only health report. Returns 1 if something needs attention.

    It names no conversation, title or folder, so it can be pasted into a bug report.
    """
    app_dir = gemini_dir / "antigravity"
    problems = 0

    def line(ok: bool, name: str, text: str) -> None:
        nonlocal problems
        problems += not ok
        print(f"[{'OK' if ok else 'PROBLEM'}] {name}: {text}", flush=True)

    line(sys.version_info >= (3, 9), "python", f"{sys.version.split()[0]} on {sys.platform}, SQLite {sqlite3.sqlite_version}")
    state = "sync enabled" if cfg["enabled"] else "sync paused"
    line(not cfg_err, "config", state if not cfg_err else "cannot be used; fix the JSON or reset it in the settings")

    aged = []
    try:
        with os.scandir(gemini_dir / "antigravity-cli" / "conversations") as it:
            for ent in it:
                if ent.name.endswith(".db") and ent.is_file():
                    aged.append((ent.stat().st_mtime_ns, Path(ent.path)))
    except OSError:
        pass
    aged.sort(reverse=True)
    line(bool(aged), "cli store", f"{len(aged)} conversation(s)")

    unknown = unreadable = 0
    newest = [path for _mtime, path in aged[:5]]
    for db in newest:
        try:
            columns = _query_sqlite(
                db,
                lambda con: {t: {r[1] for r in con.execute(f"PRAGMA table_info({t})")} for t in _REQUIRED_COLUMNS},
                prefix="agy_check_",
                snapshot=sqlite_safe_backup,
            )
            unknown += any(not need <= columns[table] for table, need in _REQUIRED_COLUMNS.items())
        except (OSError, sqlite3.Error):
            unreadable += 1
    if newest:
        line(
            not unknown,
            "cli format",
            f"newest {len(newest)}: {len(newest) - unknown - unreadable} known, {unknown} unknown, {unreadable} unreadable now",
        )

    try:
        records = load_import_map(app_dir / IMPORT_MAP_FILENAME)
    except ImportMapError:
        line(False, "import map", "damaged or unreadable; nothing is synced until it is restored")
        records = {}
    else:
        alive = no_source = 0
        for cli_uuid, rec in records.items():
            app_uuid = _record_app_uuid(rec)
            if app_uuid and (app_dir / "conversations" / f"{app_uuid}.db").exists():
                alive += 1
                no_source += not (gemini_dir / "antigravity-cli" / "conversations" / f"{cli_uuid}.db").exists()
        limit = int(cfg["filters"]["max_imported_total"])
        line(
            True,
            "imports",
            f"{alive} App copies (limit {limit or 'none'}), {no_source} of them without a CLI original, "
            f"{len(records) - alive} removed",
        )

    try:
        status = json.loads(_read_text_bounded(app_dir / STATUS_FILENAME, max_bytes=MAX_CONFIG_BYTES))
        if not isinstance(status, dict):
            raise ValueError("not an object")
    except (OSError, ValueError, RecursionError):
        line(True, "daemon", "no status file; it has not run yet")
    else:
        stats = status.get("last_sync_stats") if isinstance(status.get("last_sync_stats"), dict) else {}
        # The message itself can contain paths
        failing = bool(status.get("sync_error"))
        line(
            not failing,
            "daemon",
            ("reports a sync error, see sync_error in the status file" if failing else "no sync error")
            + f"; running at last report: {'yes' if status.get('watching') else 'no'}"
            + f", waiting for a free place: {_record_int(stats, 'skipped_cap')}",
        )
    return 1 if problems else 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Safely clone/sync agy CLI conversations into Antigravity App."
    )
    parser.add_argument(
        "--gemini-dir",
        type=Path,
        default=Path.home() / ".gemini",
        help="Path to .gemini root (default: ~/.gemini)",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help=f"Path to hot-reloaded JSON config (default: <gemini-dir>/antigravity/{CONFIG_FILENAME})",
    )
    parser.add_argument(
        "--init-config",
        action="store_true",
        help="Write default cli_sync_config.json (if missing, or with --force) and exit",
    )
    parser.add_argument(
        "--self-check",
        action="store_true",
        help="Print a read-only health report without conversation names, then exit.",
    )
    parser.add_argument(
        "--show-config",
        action="store_true",
        help="Print effective merged configuration as JSON and exit",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Force overwrite for --init-config, or run --apply even when enabled=false in config",
    )

    # Execution modes
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write cloned/updated conversations once (default without --watch is --dry-run)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview eligible conversations without writing any files",
    )
    parser.add_argument(
        "--watch",
        action="store_true",
        help="Run continuously as a lightweight background sync daemon / Antigravity Sidecar",
    )

    # One-click batch management actions for already-imported conversations
    parser.add_argument(
        "--hide-imported",
        action="store_true",
        help="Archive all imported CLI conversations so they are hidden from the main App sidebar",
    )
    parser.add_argument(
        "--show-imported",
        action="store_true",
        help="Unarchive all imported CLI conversations so they appear in the main App sidebar",
    )
    parser.add_argument(
        "--mark-imported-read",
        action="store_true",
        help="Mark all already-imported CLI conversations as read in place",
    )
    parser.add_argument(
        "--apply-sort-to-bottom",
        action="store_true",
        help="Apply current sort_to_bottom setting (or restore timestamps with --no-sort-to-bottom) to imported conversations",
    )
    parser.add_argument(
        "--restore-timestamps",
        action="store_true",
        help="Restore original timestamps on already-imported CLI conversations (reverses sort_to_bottom)",
    )
    parser.add_argument(
        "--apply-existing",
        action="store_true",
        help="Reconcile all already-imported CLI conversations with current config settings",
    )
    parser.add_argument(
        "--sync-archive",
        action="store_true",
        help="When used with --apply-existing, also apply archive_on_import state to existing imported conversations",
    )
    parser.add_argument(
        "--preview-prune",
        action="store_true",
        help="Preview which already-imported App clones would be removed by --prune-filtered without deleting anything",
    )
    parser.add_argument(
        "--prune-filtered",
        action="store_true",
        help="Safely remove already-imported App clones that do not match current filters (never touches CLI source DBs)",
    )
    parser.add_argument(
        "--remove-imported",
        action="store_true",
        help="Safely remove all (or --id specified) App clones while protecting diverged/pinned/starred chats",
    )
    parser.add_argument(
        "--include-protected",
        action="store_true",
        help="Allow --prune-filtered / --remove-imported to also remove diverged, pinned, or starred App clones",
    )

    # Core sync options (None = inherit from config/defaults)
    parser.add_argument(
        "--interval",
        type=float,
        default=None,
        help="Poll interval in seconds for --watch mode (default from config: 3.0)",
    )
    parser.add_argument(
        "--id",
        action="append",
        dest="ids",
        help="Only process specific CLI conversation UUID(s) (repeatable)",
    )
    parser.add_argument(
        "--min-steps",
        type=int,
        default=None,
        help="Skip conversations with fewer than N steps (default from config: 1)",
    )
    parser.add_argument(
        "--max-age-days",
        type=int,
        default=None,
        help="Only import CLI conversations modified within the last N days (0 = no limit)",
    )
    parser.add_argument(
        "--max-imported-total",
        type=int,
        default=None,
        help="Cap total alive imported CLI conversations in App (0 = no limit)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Maximum number of conversations to process per pass (0 = no limit)",
    )
    parser.add_argument(
        "--enable",
        dest="enabled",
        action="store_true",
        default=None,
        help="Override config enabled=true",
    )
    parser.add_argument(
        "--disable",
        dest="enabled",
        action="store_false",
        default=None,
        help="Override config enabled=false",
    )

    # Project routing
    parser.add_argument(
        "--keep-project",
        action="store_true",
        help="Legacy shorthand for --project-routing keep",
    )
    parser.add_argument(
        "--project-routing",
        choices=VALID_PROJECT_ROUTING,
        default=None,
        help="How CLI conversations are assigned to App projects (match | standalone | dedicated | keep)",
    )
    parser.add_argument(
        "--dedicated-project-id",
        type=str,
        default=None,
        help="Target App project ID when --project-routing dedicated is used",
    )

    # Readability features
    parser.add_argument(
        "--auto-mark-read",
        dest="auto_mark_read",
        action="store_true",
        default=None,
        help="Mark newly synced CLI conversations as read automatically",
    )
    parser.add_argument(
        "--no-auto-mark-read",
        dest="auto_mark_read",
        action="store_false",
        default=None,
        help="Disable automatic mark-as-read on import",
    )
    parser.add_argument(
        "--inbox-auto-resolve",
        dest="inbox_auto_resolve",
        action="store_true",
        default=None,
        help="Also set inbox_resolved_at so CLI conversations collapse into Inbox Resolved",
    )
    parser.add_argument(
        "--no-inbox-auto-resolve",
        dest="inbox_auto_resolve",
        action="store_false",
        default=None,
        help="Do not set inbox_resolved_at on import",
    )
    parser.add_argument(
        "--sort-to-bottom",
        dest="sort_to_bottom",
        action="store_true",
        default=None,
        help="Shift cloned timestamps backwards so CLI conversations sort below native App conversations",
    )
    parser.add_argument(
        "--no-sort-to-bottom",
        dest="sort_to_bottom",
        action="store_false",
        default=None,
        help="Keep original timestamps (disable sort-to-bottom)",
    )
    parser.add_argument(
        "--sort-to-bottom-years",
        type=int,
        default=None,
        help=f"Year offset for --sort-to-bottom ({MIN_SORT_YEARS}..{MAX_SORT_YEARS}, default: {DEFAULT_SORT_TO_BOTTOM_YEARS})",
    )
    parser.add_argument(
        "--restore-display-timestamps",
        dest="restore_display_timestamps",
        action="store_true",
        default=None,
        help="Restore real relative timestamps in App sidebar UI while sort_to_bottom keeps CLI chats at the bottom",
    )
    parser.add_argument(
        "--no-restore-display-timestamps",
        dest="restore_display_timestamps",
        action="store_false",
        default=None,
        help="Do not restore displayed relative timestamps in App sidebar UI",
    )
    parser.add_argument(
        "--archive-on-import",
        dest="archive_on_import",
        action="store_true",
        default=None,
        help="Import CLI conversations as archived (hidden from main sidebar, visible in Archived Only)",
    )
    parser.add_argument(
        "--no-archive-on-import",
        dest="archive_on_import",
        action="store_false",
        default=None,
        help="Do not archive CLI conversations on import",
    )
    parser.add_argument(
        "--exclude-non-interactive",
        dest="exclude_non_interactive",
        action="store_true",
        default=None,
        help="Skip non-interactive CLI sessions (e.g. headless -p runs)",
    )
    parser.add_argument(
        "--include-non-interactive",
        dest="exclude_non_interactive",
        action="store_false",
        default=None,
        help="Include non-interactive CLI sessions",
    )
    parser.add_argument(
        "--import-tag",
        action="append",
        dest="import_tags",
        default=None,
        help="Tag to attach to synced conversations (repeatable; default from config: cli-sync)",
    )
    parser.add_argument(
        "--no-import-tags",
        action="store_true",
        help="Do not attach any automatic tags to synced conversations",
    )

    # Brain / title / hot reload / guard toggles
    parser.add_argument(
        "--copy-brain",
        dest="copy_brain",
        action="store_true",
        default=None,
        help="Incrementally copy brain/<old_uuid> to antigravity/brain/<app_uuid>",
    )
    parser.add_argument(
        "--no-copy-brain",
        dest="copy_brain",
        action="store_false",
        default=None,
        help="Disable brain/ directory copying",
    )
    parser.add_argument(
        "--auto-title",
        dest="auto_title",
        action="store_true",
        default=None,
        help="Generate annotations/<app_uuid>.pbtxt with folder + preview when CLI has no title",
    )
    parser.add_argument(
        "--no-auto-title",
        dest="auto_title",
        action="store_false",
        default=None,
        help="Disable automatic title synthesis",
    )
    parser.add_argument(
        "--hot-reload",
        dest="hot_reload",
        action="store_true",
        default=None,
        help="Call inherited local ConversationService/UpdateConversation for instant sidebar reload",
    )
    parser.add_argument(
        "--no-hot-reload",
        dest="hot_reload",
        action="store_false",
        default=None,
        help="Disable local ConversationService RPC hot reload",
    )
    parser.add_argument(
        "--include-active",
        dest="include_active",
        action="store_true",
        default=None,
        help="Allow cloning conversations that currently hold a presence lock or -wal file",
    )
    parser.add_argument(
        "--no-include-active",
        dest="include_active",
        action="store_false",
        default=None,
        help="Skip conversations holding a presence lock or -wal file",
    )
    parser.add_argument(
        "--reimport-deleted",
        dest="reimport_deleted",
        action="store_true",
        default=None,
        help="Re-import conversations whose cloned App .db was deleted by the user",
    )
    parser.add_argument(
        "--no-reimport-deleted",
        dest="reimport_deleted",
        action="store_false",
        default=None,
        help="Respect manual deletion of cloned conversations inside the App",
    )
    return parser


def _configure_utf8_stdio() -> None:
    """Reconfigure stdout/stderr to UTF-8 with replacement so non-UTF-8 locales never crash print()."""
    for stream in (sys.stdout, sys.stderr):
        reconfig = getattr(stream, "reconfigure", None)
        if callable(reconfig):
            try:
                reconfig(encoding="utf-8", errors="replace")
            except (AttributeError, OSError, ValueError):
                pass


def main(argv: Optional[Sequence[str]] = None) -> int:
    _configure_utf8_stdio()
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    app_dir = args.gemini_dir / "antigravity"
    config_path = args.config or (app_dir / CONFIG_FILENAME)
    action_req_path = app_dir / ACTION_REQUEST_FILENAME
    status_path = app_dir / STATUS_FILENAME

    if args.init_config:
        if config_path.exists() and not args.force:
            print(f"[INFO] Config already exists (use --force to overwrite): {config_path}", flush=True)
            return 0
        _atomic_write_json(config_path, default_config())
        print(f"[OK] Wrote default config: {config_path}", flush=True)
        return 0

    loader = HotConfigLoader(config_path)
    base_cfg, _, cfg_err = loader.load_if_changed(quiet=args.self_check)
    eff_cfg = merge_cli_overrides(base_cfg, args)

    if args.self_check:
        return run_self_check(args.gemini_dir, eff_cfg, cfg_err)

    if args.show_config:
        print(json.dumps(eff_cfg, indent=2, ensure_ascii=False))
        return 0

    wanted = set(args.ids) if args.ids else None

    # One-click batch management CLI modes
    batch_flags = [
        (args.hide_imported, "hide_imported"),
        (args.show_imported, "show_imported"),
        (args.mark_imported_read, "mark_imported_read"),
        (args.apply_sort_to_bottom, "apply_sort_to_bottom"),
        (args.restore_timestamps, "restore_timestamps"),
        (args.apply_existing, "apply_existing"),
        (args.preview_prune, "preview_prune"),
        (args.prune_filtered, "prune_filtered"),
        (args.remove_imported, "remove_imported"),
    ]
    selected_actions = [name for flag, name in batch_flags if flag]
    if selected_actions:
        exit_code = 0
        for act in selected_actions:
            if act in CONFIG_DEPENDENT_ACTIONS and not loader.is_usable:
                print(f"[ERROR] Action '{act}' not run, the configuration cannot be used: {cfg_err}", flush=True)
                exit_code = 1
                continue
            act_params: Dict[str, Any] = {}
            if wanted:
                act_params["ids"] = list(wanted)
            if act == "apply_existing" and args.sync_archive:
                act_params["sync_archive"] = True
            if act in ("preview_prune", "prune_filtered", "remove_imported"):
                if args.include_protected:
                    act_params["include_protected"] = True
                if args.dry_run and act != "preview_prune":
                    act_params["dry_run"] = True
            res = run_batch_action(
                action=act,
                gemini_dir=args.gemini_dir,
                cfg=eff_cfg,
                params=act_params or None,
            )
            if act == "preview_prune":
                print(json.dumps(res, indent=2, ensure_ascii=False))
            if res.get("status") != "ok":
                exit_code = 1
        return exit_code

    if args.watch:
        stop_flag = False

        def _handle_stop(_signum: int, _frame: Any) -> None:
            nonlocal stop_flag
            stop_flag = True

        signal.signal(signal.SIGINT, _handle_stop)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, _handle_stop)

        lock = SingleInstanceLock(app_dir / WATCH_LOCK_FILENAME)
        if not lock.acquire(wait_seconds=15.0, poll_interval=0.25, stop_check=lambda: stop_flag):
            if stop_flag:
                print("[STOP] cli_to_app_sync watch daemon stopped while waiting for lock.", flush=True)
            else:
                print("[EXIT] Another cli_to_app_sync --watch instance is already running.", flush=True)
            return 0

        started_at = _now_utc_iso()
        ls_env = has_inherited_ls_env()
        reporter = StatusReporter(status_path)
        status_state: Dict[str, Any] = {
            "schema_version": CONFIG_SCHEMA_VERSION,
            "pid": os.getpid(),
            "started_at": started_at,
            "watching": True,
            "enabled": eff_cfg["enabled"],
            "has_ls_env": ls_env,
            "config_path": str(config_path),
            "config_error": loader.last_error,
            "active_config": eff_cfg,
            "last_sync_at": None,
            "last_sync_stats": None,
            "last_action": None,
            "recent_actions": [],
            "sync_error": None,
        }
        reporter.write(status_state, force=True)

        print(
            f"[START] cli_to_app_sync watch daemon | interval={eff_cfg['interval']}s | "
            f"enabled={eff_cfg['enabled']} | hot_reload={eff_cfg['hot_reload']} (ls_env={ls_env}) | "
            f"routing={eff_cfg['project_routing']} | auto_read={eff_cfg['auto_mark_read']} | "
            f"sort_bottom={eff_cfg['sort_to_bottom']} | archive={eff_cfg['archive_on_import']}",
            flush=True,
        )

        pending_hr: Dict[str, Any] = {}
        sync_cache = SyncCache()
        first_pass = True

        def _note_sync_error(message: Optional[str]) -> None:
            """Publish a pass-level failure; repeated identical errors are logged only once."""
            if message == status_state["sync_error"]:
                return
            status_state["sync_error"] = message
            print(f"[ERROR] Sync stopped: {message}" if message else "[OK] Sync recovered.", flush=True)
            reporter.write(status_state, force=True)

        def _try_sync_pass(**kwargs: Any) -> Tuple[Optional[Dict[str, int]], Optional[str]]:
            """Run one pass without letting a failure kill the daemon; returns `(stats, error)`."""
            try:
                result = run_sync_pass(cache=sync_cache, **kwargs)
            except (ImportMapError, SyncBusyError) as exc:
                err: Optional[str] = str(exc)
            except Exception as exc:
                err = f"Unexpected {type(exc).__name__}: {exc}"
            else:
                _note_sync_error(None)
                return result, None
            _note_sync_error(err)
            return None, err

        def _record_action(entry: Dict[str, Any]) -> None:
            """Publish a result. The list keeps it findable after a later action has finished."""
            entry["completed_at"] = _now_utc_iso()
            status_state["last_action"] = entry
            status_state["recent_actions"] = (status_state["recent_actions"] + [entry])[-MAX_RECENT_ACTIONS:]
            reporter.write(status_state, force=True)

        def _process_queued_action(cur_cfg: Dict[str, Any]) -> Optional[bool]:
            """Run one pending action request. Returns None without one, else whether it was sync_now."""
            consumed = consume_action_request(action_req_path)
            if consumed is None:
                return None
            req_obj, req_err = consumed
            if req_err or req_obj is None:
                _record_action({
                    "request_id": "",
                    "action": "invalid",
                    "status": "error",
                    "message": req_err or "Invalid request",
                    "stats": {},
                })
                return False

            req_id = str(req_obj.get("request_id") or "")
            act = str(req_obj.get("action") or "")
            act_params = req_obj.get("params") if isinstance(req_obj.get("params"), dict) else {}

            if act in CONFIG_DEPENDENT_ACTIONS and not loader.is_usable:
                _record_action({
                    "request_id": req_id,
                    "action": act,
                    "status": "error",
                    "message": f"Not run, the configuration cannot be used: {loader.last_error}",
                    "stats": {},
                })
                return False

            if act == "sync_now":
                raw_req_ids = act_params.get("ids")
                req_wanted: Optional[Set[str]] = (
                    {str(x) for x in raw_req_ids if x}
                    if isinstance(raw_req_ids, list) and raw_req_ids
                    else wanted
                )
                sync_stats, sync_err = _try_sync_pass(
                    gemini_dir=args.gemini_dir,
                    do_apply=True,
                    wanted_ids=req_wanted,
                    limit=args.limit,
                    quiet_noop=False,
                    pending_hot_reload=pending_hr,
                    config=cur_cfg,
                    ignore_disabled=bool(act_params.get("force", True)),
                )
                if sync_stats is None:
                    _record_action({
                        "request_id": req_id,
                        "action": act,
                        "status": "error",
                        "message": sync_err or "Sync failed",
                        "stats": {},
                    })
                    return True
                status_state["last_sync_at"] = _now_utc_iso()
                status_state["last_sync_stats"] = sync_stats
                _record_action({
                    "request_id": req_id,
                    "action": act,
                    "status": "ok" if sync_stats["errors"] == 0 else "error",
                    "message": (
                        f"Sync complete: created={sync_stats['created']}, "
                        f"updated={sync_stats['updated']}, errors={sync_stats['errors']}"
                    ),
                    "stats": sync_stats,
                })
                return True

            try:
                res = run_batch_action(
                    action=act,
                    gemini_dir=args.gemini_dir,
                    cfg=cur_cfg,
                    params=act_params,
                )
            except Exception as exc:  # a bad request must not take the daemon down
                res = {"status": "error", "message": f"Unexpected {type(exc).__name__}: {exc}", "stats": {}}
                print(f"[ERROR] Action '{act}' failed: {res['message']}", flush=True)
            _record_action({
                "request_id": req_id,
                "action": act,
                "status": res["status"],
                "message": res["message"],
                "stats": res["stats"],
            })
            return False

        try:
            while not stop_flag:
                base_cfg, cfg_changed, cfg_err = loader.load_if_changed(quiet=False)
                eff_cfg = merge_cli_overrides(base_cfg, args)
                status_state["enabled"] = eff_cfg["enabled"]
                status_state["config_error"] = cfg_err
                status_state["active_config"] = eff_cfg
                if cfg_changed or cfg_err:
                    reporter.write(status_state)

                handled_sync_now = _process_queued_action(eff_cfg)
                # More may be waiting. After a tick without a request, look again only after a pause:
                # a file that cannot be claimed must not turn this into a busy loop.
                look_for_requests = handled_sync_now is not None
                pass_ok = True

                if not handled_sync_now:
                    pass_stats, _pass_err = _try_sync_pass(
                        gemini_dir=args.gemini_dir,
                        do_apply=True,
                        wanted_ids=wanted,
                        limit=args.limit,
                        quiet_noop=not first_pass,
                        pending_hot_reload=pending_hr,
                        config=eff_cfg,
                    )
                    pass_ok = pass_stats is not None
                    prev_stats = status_state["last_sync_stats"] or {}
                    if pass_stats is not None and (
                        first_pass
                        or pass_stats["skipped_cap"] != prev_stats.get("skipped_cap", 0)
                        or pass_stats["created"]
                        or pass_stats["updated"]
                        or pass_stats["hot_reloaded"]
                        or pass_stats["errors"]
                    ):
                        status_state["last_sync_at"] = _now_utc_iso()
                        status_state["last_sync_stats"] = pass_stats
                        reporter.write(status_state)

                if pass_ok:
                    first_pass = False

                # Responsive 0.5s slices: wake immediately on config edits or UI batch action requests
                deadline = time.monotonic() + max(0.5, float(eff_cfg["interval"]))
                while not stop_flag and time.monotonic() < deadline:
                    if loader.has_stat_changed() or (look_for_requests and _pending_action_requests(action_req_path)):
                        break
                    time.sleep(min(0.5, max(0.05, deadline - time.monotonic())))
                    look_for_requests = True
        finally:
            status_state["watching"] = False
            reporter.write(status_state, force=True)
            lock.release()
            print("[STOP] cli_to_app_sync watch daemon stopped cleanly.", flush=True)
        return 0

    if not loader.is_usable:
        print(f"[ERROR] Not run, the configuration cannot be used: {cfg_err}", flush=True)
        return 1

    do_apply = bool(args.apply) and not bool(args.dry_run)
    if do_apply and not eff_cfg["hot_reload"] and is_desktop_app_running():
        print(
            "[NOTE] Antigravity.exe is running. Pass --hot-reload (when LS env is inherited) "
            "or restart Antigravity App so newly cloned conversations appear in the sidebar and search."
        )

    try:
        run_sync_pass(
            gemini_dir=args.gemini_dir,
            do_apply=do_apply,
            wanted_ids=wanted,
            limit=args.limit,
            config=eff_cfg,
            ignore_disabled=bool(args.force),
        )
    except (ImportMapError, SyncBusyError) as exc:
        print(f"[ERROR] {exc}", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
