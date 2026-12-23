#!/usr/bin/env python3
"""Local Settings Web UI server & Antigravity Web UI Sidecar for cli-conversation-sync.

Zero-dependency Python 3 standard-library HTTP server that works in two modes:
1. Managed Antigravity Web UI Sidecar (`ANTIGRAVITY_SIDECAR_WEB_PORT` set):
   - Binds strictly to `127.0.0.1:<ANTIGRAVITY_SIDECAR_WEB_PORT>`.
   - Authenticates non-GET requests against `ANTIGRAVITY_SIDECAR_UI_TOKEN`.
   - Serves `/preload.js` so Antigravity's native side pane theme tokens and
     UI bridge (`window.sidecar`) work out of the box.
2. Standalone local browser mode (`python scripts/settings_ui.py [--port 8765] [--open]`):
   - Binds strictly to `127.0.0.1:<port>`.
   - Generates a per-process CSRF token injected via a `<meta>` tag and
     validates Host / Origin / Sec-Fetch-Site / X-Sidecar-Token headers.

Reads and atomically writes `~/.gemini/antigravity/cli_sync_config.json`,
dispatches batch actions via `~/.gemini/antigravity/cli_sync_action_request.json`,
and reads live status (`cli_sync_status.json`), synced history
(`cli_import_map.json` + `.pbtxt` metadata), and Antigravity projects
(`~/.gemini/config/projects/*.json`).
"""

from __future__ import annotations

import argparse
import datetime
import hmac
import json
import math
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

APP_VERSION = "1.3.0"
LOOPBACK_HOST = "127.0.0.1"
DEFAULT_STANDALONE_PORT = 8765
MAX_REQUEST_BODY_BYTES = 256 * 1024  # 256 KiB
# The child is killed after this; importing many conversations takes a while, more so on a busy machine
CLI_FALLBACK_TIMEOUT_SEC = 180
# Attempts for a file that another process holds for a moment. The pauses double up to 0.1 s, about
# 3.5 s in all: under full load a reader can stay suspended with the file open for a long time.
SHARING_RETRIES = 40
SHARING_PAUSE_MAX_SEC = 0.1
MAX_CONFIG_FILE_BYTES = 4 * 1024 * 1024  # 4 MiB
MAX_STATUS_FILE_BYTES = 4 * 1024 * 1024  # 4 MiB
MAX_IMPORT_MAP_BYTES = 32 * 1024 * 1024  # 32 MiB
MAX_PBTXT_FILE_BYTES = 2 * 1024 * 1024  # 2 MiB
MAX_PROJECT_FILE_BYTES = 2 * 1024 * 1024  # 2 MiB
MAX_STATIC_ASSET_BYTES = 4 * 1024 * 1024  # 4 MiB
HTTP_SOCKET_TIMEOUT_SEC = 15.0
ACTION_QUEUE_DIRNAME = "cli_sync_action_queue"
MAX_CONCURRENT_HTTP_REQUESTS = 64
MAX_NESTED_REGEX_REPEAT = 16  # larger (or unlimited) repeat counts must not be nested

VALID_PROJECT_ROUTING = ("match", "standalone", "dedicated", "keep")
VALID_INTERACTION_MODES = (1, 2)
VALID_ACTIONS = (
    "hide_imported",
    "show_imported",
    "mark_imported_read",
    "apply_sort_to_bottom",
    "restore_timestamps",
    "apply_existing",
    "sync_now",
    "preview_prune",
    "prune_filtered",
    "remove_imported",
)

UUID_LIKE_RE = re.compile(r"^[0-9a-fA-F-]{8,64}$")
SAFE_TAG_RE = re.compile(r'^[^\x00-\x1f\x7f"\\]{1,64}$')
PBTXT_TOKEN_RE = re.compile(
    r'(?P<key>[a-z_]+)\s*:\s*"(?P<str>(?:[^"\\]|\\.)*)"'
    r'|(?P<bkey>archived|marked_as_unread)\s*:\s*(?P<bool>true|false)\b'
    r'|(?P<tkey>last_user_view_time|inbox_resolved_at)\s*:?\s*\{[^}]*?seconds\s*:\s*(?P<secs>\d+)[^}]*\}'
)


def default_config() -> Dict[str, Any]:
    """Return a fresh copy of the canonical cli_sync_config.json schema."""
    return {
        "schema_version": 1,
        "enabled": True,
        "interval": 3.0,
        "copy_brain": True,
        "auto_title": True,
        "hot_reload": True,
        "auto_mark_read": False,
        "inbox_auto_resolve": False,
        "sort_to_bottom": False,
        "sort_to_bottom_years": 10,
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
            "include_projects": [],
            "exclude_projects": [],
            "include_workspace_patterns": [],
            "exclude_workspace_patterns": [],
            "exclude_title_regex": [],
            "max_age_days": 0,
            "max_imported_total": 0,
        },
    }


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _resolve_app_data_from_env() -> Optional[Path]:
    """Resolve `<appData>` directory from Antigravity sidecar env vars if present."""
    override = os.environ.get("ANTIGRAVITY_SIDECAR_APP_DATA_DIR", "").strip()
    if override:
        p = Path(override)
        if p.is_absolute():
            return p

    exec_data = os.environ.get("ANTIGRAVITY_EXECUTABLE_DATA_DIR", "").strip()
    if exec_data:
        cur = Path(exec_data)
        for parent in (cur, *cur.parents):
            if parent.name == "sidecar_data" and parent.parent != parent:
                return parent.parent
    return None


def resolve_paths(
    explicit_gemini_dir: Optional[Path] = None,
) -> Tuple[Path, Path]:
    """Return (gemini_dir, app_data_dir)."""
    if explicit_gemini_dir is not None:
        gemini_dir = explicit_gemini_dir.expanduser().resolve()
        return gemini_dir, gemini_dir / "antigravity"

    env_app = _resolve_app_data_from_env()
    if env_app is not None:
        app_dir = env_app.resolve()
        gemini_dir = app_dir.parent if app_dir.parent.name == ".gemini" else Path.home() / ".gemini"
        return gemini_dir, app_dir

    gemini_dir = (Path.home() / ".gemini").resolve()
    return gemini_dir, gemini_dir / "antigravity"


def _read_bytes_bounded(path: Path, *, max_bytes: int) -> bytes:
    """Read raw file bytes with an explicit upper bound to prevent OOM.

    Retries transient Windows NTFS PermissionError (ERROR_ACCESS_DENIED /
    ERROR_SHARING_VIOLATION) caused by concurrent atomic os.replace() swaps.
    """
    for attempt in range(SHARING_RETRIES):
        try:
            with open(path, "rb") as fh:
                st = os.fstat(fh.fileno())
                if st.st_size > max_bytes:
                    raise ValueError(f"{path.name} exceeds {max_bytes} bytes safety limit ({st.st_size} bytes)")
                raw = fh.read(max_bytes + 1)
            if len(raw) > max_bytes:
                raise ValueError(f"{path.name} exceeds {max_bytes} bytes safety limit")
            return raw
        except PermissionError:
            if attempt >= SHARING_RETRIES - 1:
                raise
            time.sleep(min(SHARING_PAUSE_MAX_SEC, 0.005 * 2**attempt))
    raise AssertionError("unreachable")  # pragma: no cover


def _read_text_bounded(path: Path, *, max_bytes: int, errors: str = "strict") -> str:
    # -sig: Windows PowerShell 5.1 and Notepad put a byte order mark in front of what they save
    return _read_bytes_bounded(path, max_bytes=max_bytes).decode("utf-8-sig", errors=errors)


def atomic_write_json(target: Path, payload: Dict[str, Any]) -> None:
    """Atomically write UTF-8 JSON without BOM via temp file + fsync + replace."""
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        last_err: Optional[OSError] = None
        for attempt in range(SHARING_RETRIES):
            try:
                os.replace(str(tmp_path), str(target))
                last_err = None
                break
            except PermissionError as exc:
                last_err = exc
                if attempt < SHARING_RETRIES - 1:
                    time.sleep(min(SHARING_PAUSE_MAX_SEC, 0.01 * 2**attempt))
        if last_err is not None:
            raise last_err
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def _as_bool(value: Any, field: str, errors: List[str]) -> bool:
    if isinstance(value, bool):
        return value
    errors.append(f"{field} must be a boolean")
    return False


def _clean_str_list(
    value: Any,
    field: str,
    errors: List[str],
    *,
    max_items: int = 100,
    max_len: int = 256,
    item_validator: Optional[Callable[[str], Optional[str]]] = None,
) -> List[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        errors.append(f"{field} must be a list of strings")
        return []
    out: List[str] = []
    seen = set()
    for idx, raw in enumerate(value):
        if not isinstance(raw, str):
            errors.append(f"{field}[{idx}] must be a string")
            continue
        item = raw.strip()
        if not item:
            continue
        if len(item) > max_len:
            errors.append(f"{field}[{idx}] exceeds max length {max_len}")
            continue
        if item_validator is not None:
            err = item_validator(item)
            if err:
                errors.append(f"{field}[{idx}]: {err}")
                continue
        if item not in seen:
            seen.add(item)
            out.append(item)
    if len(out) > max_items:
        errors.append(f"{field} exceeds max {max_items} items")
    return out


def _has_nested_unbounded_repeat(pattern: str) -> bool:
    """Detect `(a+)+`-style patterns, whose matching time explodes on text that almost matches."""
    try:
        from re import _parser as sre_parser  # type: ignore[attr-defined]  # Python 3.11+
    except ImportError:
        import sre_parse as sre_parser  # type: ignore[no-redef]

    def _walk(node: Any, inside_repeat: bool) -> bool:
        if isinstance(node, sre_parser.SubPattern):
            return any(_walk(item, inside_repeat) for item in node)
        if not isinstance(node, (tuple, list)):
            return False
        if len(node) == 2 and str(node[0]) in ("MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT"):
            low, high, body = node[1]
            many = high > MAX_NESTED_REGEX_REPEAT
            if many and inside_repeat and low != high:
                return True
            return _walk(body, inside_repeat or many)
        return any(_walk(child, inside_repeat) for child in node)

    return _walk(sre_parser.parse(pattern), False)


def _check_title_regex(pattern: str) -> Optional[str]:
    try:
        re.compile(pattern)
        nested = _has_nested_unbounded_repeat(pattern)
    except (re.error, OverflowError, RecursionError) as exc:
        return f"invalid regex ({exc})"
    if nested:
        return "nested unbounded repetition such as (a+)+ is not allowed because it can hang the sync"
    return None


def validate_and_normalize_config(raw: Any) -> Tuple[Dict[str, Any], List[str]]:
    """Validate incoming config payload and merge defaults cleanly.

    Returns (normalized_config, errors). If errors is non-empty, callers must
    reject the write.
    """
    if not isinstance(raw, dict):
        return default_config(), ["Configuration payload must be a JSON object"]

    base = default_config()
    errors: List[str] = []

    bool_fields = (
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
    for key in bool_fields:
        if key in raw:
            base[key] = _as_bool(raw[key], key, errors)

    if "schema_version" in raw:
        sv = raw["schema_version"]
        if isinstance(sv, bool) or not isinstance(sv, int) or sv != 1:
            errors.append("schema_version must be 1")
        else:
            base["schema_version"] = sv

    if "interval" in raw:
        iv = raw["interval"]
        if isinstance(iv, bool) or not isinstance(iv, (int, float)):
            errors.append("interval must be a number between 0.5 and 3600")
        elif not 0.5 <= iv <= 3600:  # also refuses NaN, and integers too large for float()
            errors.append("interval must be between 0.5 and 3600 seconds")
        else:
            base["interval"] = round(float(iv), 2)

    if "sort_to_bottom_years" in raw:
        yrs = raw["sort_to_bottom_years"]
        if isinstance(yrs, bool) or not isinstance(yrs, int):
            errors.append("sort_to_bottom_years must be an integer between 1 and 25")
        elif yrs < 1 or yrs > 25:
            errors.append("sort_to_bottom_years must be between 1 and 25")
        else:
            base["sort_to_bottom_years"] = yrs

    if "project_routing" in raw:
        pr = raw["project_routing"]
        if not isinstance(pr, str) or pr not in VALID_PROJECT_ROUTING:
            errors.append(
                f"project_routing must be one of {', '.join(VALID_PROJECT_ROUTING)}"
            )
        else:
            base["project_routing"] = pr

    if "dedicated_project_id" in raw:
        dp = raw["dedicated_project_id"]
        if dp is None:
            base["dedicated_project_id"] = ""
        elif not isinstance(dp, str):
            errors.append("dedicated_project_id must be a string")
        else:
            dp_s = dp.strip()
            if len(dp_s) > 128 or any(ord(ch) < 32 for ch in dp_s):
                errors.append("dedicated_project_id contains invalid characters")
            else:
                base["dedicated_project_id"] = dp_s

    if base["project_routing"] == "dedicated" and not base["dedicated_project_id"]:
        errors.append("dedicated_project_id is required when project_routing is 'dedicated'")

    if "import_tags" in raw:
        def _check_tag(tag: str) -> Optional[str]:
            if not SAFE_TAG_RE.match(tag):
                return 'tag cannot contain quotes, backslashes, or control characters'
            return None

        base["import_tags"] = _clean_str_list(
            raw["import_tags"],
            "import_tags",
            errors,
            max_items=20,
            max_len=64,
            item_validator=_check_tag,
        )

    filters_raw = raw.get("filters")
    if filters_raw is not None:
        if not isinstance(filters_raw, dict):
            errors.append("filters must be a JSON object")
        else:
            f_out = base["filters"]
            if "min_steps" in filters_raw:
                ms = filters_raw["min_steps"]
                if isinstance(ms, bool) or not isinstance(ms, int):
                    errors.append("filters.min_steps must be an integer between 0 and 10000")
                elif ms < 0 or ms > 10000:
                    errors.append("filters.min_steps must be between 0 and 10000")
                else:
                    f_out["min_steps"] = ms

            if "exclude_non_interactive" in filters_raw:
                f_out["exclude_non_interactive"] = _as_bool(
                    filters_raw["exclude_non_interactive"],
                    "filters.exclude_non_interactive",
                    errors,
                )

            if "interaction_modes" in filters_raw:
                im = filters_raw["interaction_modes"]
                if not isinstance(im, list):
                    errors.append("filters.interaction_modes must be a list of integers (1 or 2)")
                else:
                    cleaned_modes: List[int] = []
                    for idx, item in enumerate(im):
                        if isinstance(item, bool) or not isinstance(item, int) or item not in VALID_INTERACTION_MODES:
                            errors.append(
                                f"filters.interaction_modes[{idx}] must be 1 (interactive) or 2 (non-interactive)"
                            )
                        elif item not in cleaned_modes:
                            cleaned_modes.append(item)
                    cleaned_modes.sort()
                    f_out["interaction_modes"] = cleaned_modes

            for list_key in (
                "include_projects",
                "exclude_projects",
                "include_workspace_patterns",
                "exclude_workspace_patterns",
            ):
                if list_key in filters_raw:
                    f_out[list_key] = _clean_str_list(
                        filters_raw[list_key],
                        f"filters.{list_key}",
                        errors,
                        max_items=100,
                        max_len=256,
                    )

            if "exclude_title_regex" in filters_raw:
                f_out["exclude_title_regex"] = _clean_str_list(
                    filters_raw["exclude_title_regex"],
                    "filters.exclude_title_regex",
                    errors,
                    max_items=50,
                    max_len=256,
                    item_validator=_check_title_regex,
                )

            if "max_age_days" in filters_raw:
                mad = filters_raw["max_age_days"]
                if isinstance(mad, bool) or not isinstance(mad, int):
                    errors.append("filters.max_age_days must be an integer between 0 and 3650")
                elif mad < 0 or mad > 3650:
                    errors.append("filters.max_age_days must be between 0 and 3650")
                else:
                    f_out["max_age_days"] = mad

            if "max_imported_total" in filters_raw:
                mit = filters_raw["max_imported_total"]
                if isinstance(mit, bool) or not isinstance(mit, int):
                    errors.append("filters.max_imported_total must be an integer between 0 and 10000")
                elif mit < 0 or mit > 10000:
                    errors.append("filters.max_imported_total must be between 0 and 10000")
                else:
                    f_out["max_imported_total"] = mit

    return base, errors


def load_config_safe(config_path: Path) -> Tuple[Dict[str, Any], bool, Optional[str]]:
    """Read cli_sync_config.json safely, returning (config, exists, parse_error)."""
    if not config_path.exists():
        return default_config(), False, None
    try:
        raw = json.loads(_read_text_bounded(config_path, max_bytes=MAX_CONFIG_FILE_BYTES))
    except Exception as exc:
        return default_config(), True, f"Failed to parse config JSON: {exc}"
    if not isinstance(raw, dict):
        return default_config(), True, "Config file root must be a JSON object"

    # Tolerant merge for display even if an external edit has partial fields
    merged = default_config()
    for key, val in raw.items():
        if key == "filters" and isinstance(val, dict):
            for fkey, fval in val.items():
                if fkey in merged["filters"]:
                    merged["filters"][fkey] = fval
        elif key in merged and key != "filters":
            merged[key] = val

    normalized, errors = validate_and_normalize_config(merged)
    if errors:
        return merged, True, "; ".join(errors)
    return normalized, True, None


def keep_unusable_config(config_path: Path) -> Optional[Path]:
    """Copy a config file that cannot be used beside it, before it is replaced.

    Returns the copy, or None when the file is fine or missing. Raises OSError when no copy
    could be made; the caller must not write then.
    """
    _cfg, exists, err = load_config_safe(config_path)
    if not exists or err is None:
        return None
    base = f"{config_path.name}.unusable-{time.strftime('%Y%m%d-%H%M%S')}"
    for n in range(100):
        copy = config_path.with_name(base + (f"-{n}" if n else ""))
        try:
            out = open(copy, "xb")  # never replaces an earlier copy
        except FileExistsError:
            continue
        try:
            with out, open(config_path, "rb") as src:
                shutil.copyfileobj(src, out)
                out.flush()
                os.fsync(out.fileno())
        except BaseException:
            try:
                copy.unlink()
            except OSError:
                pass
            raise
        try:
            print(f"[WARN] {config_path.name} was not usable ({err}); kept as {copy.name}", file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass  # nobody reads the log any more; the copy is what counts
        return copy
    raise OSError(f"no free name for a copy of {config_path.name}")


def _unescape_pbtxt_str(raw: str) -> str:
    """Best-effort unescape for protobuf text format string literals."""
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
                # Octal escape sequence (possibly multi-byte UTF-8)
                byte_buf = bytearray()
                while i + 1 < n and raw[i] == "\\" and raw[i + 1] in "01234567":
                    oct_digits = raw[i + 1 : i + 4]
                    m = re.match(r"^[0-7]{1,3}", oct_digits)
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


def parse_annotation_pbtxt(path: Path) -> Dict[str, Any]:
    """Read lightweight metadata fields from an App annotation `.pbtxt` file."""
    meta: Dict[str, Any] = {
        "title": "",
        "archived": False,
        "marked_as_unread": False,
        "tags": [],
        "last_user_view_time": None,
        "inbox_resolved_at": None,
    }
    if not path.exists():
        return meta
    try:
        text = _read_text_bounded(path, max_bytes=MAX_PBTXT_FILE_BYTES, errors="replace")
    except (OSError, ValueError):
        return meta

    for m in PBTXT_TOKEN_RE.finditer(text):
        key = m.group("key")
        if key is not None:
            val = _unescape_pbtxt_str(m.group("str"))
            if key == "title":
                meta["title"] = val
            elif key == "tags" and val and val not in meta["tags"]:
                meta["tags"].append(val)
            continue
        bkey = m.group("bkey")
        if bkey is not None:
            meta[bkey] = m.group("bool") == "true"
            continue
        tkey = m.group("tkey")
        if tkey is not None:
            try:
                meta[tkey] = int(m.group("secs"))
            except ValueError:
                pass

    return meta


def _get_win32_kernel32():
    """Return kernel32 handle with explicit 64-bit safe argtypes/restype."""
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k32.GetExitCodeProcess.restype = wintypes.BOOL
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
    return k32


class CrossProcessFileLock:
    """Exclusive OS file lock for cross-process coordination on shared JSON files."""

    def __init__(self, lock_path: Path, *, wait_seconds: float = 5.0) -> None:
        self.lock_path = lock_path
        self.wait_seconds = max(0.0, float(wait_seconds))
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

    def acquire(self) -> bool:
        if self._try_acquire():
            return True
        if self.wait_seconds <= 0:
            return False
        deadline = time.monotonic() + self.wait_seconds
        while time.monotonic() < deadline:
            time.sleep(min(0.03, max(0.005, deadline - time.monotonic())))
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

    def __enter__(self) -> "CrossProcessFileLock":
        if not self.acquire():
            raise TimeoutError(f"Timed out acquiring file lock: {self.lock_path}")
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self.release()


def is_pid_alive(pid: Any) -> bool:
    """Check whether a local process with the given PID is currently running."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = _get_win32_kernel32()
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = wintypes.DWORD()
            if not k32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    else:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False


def is_lock_held(lock_path: Path) -> bool:
    """Non-blocking probe to detect if another process holds the watch lock."""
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


def load_projects_list(gemini_dir: Path) -> List[Dict[str, Any]]:
    """Read available Antigravity App projects from `~/.gemini/config/projects/*.json`."""
    projects_dir = gemini_dir / "config" / "projects"
    out: List[Dict[str, Any]] = []
    if not projects_dir.exists():
        return out
    for p in sorted(projects_dir.glob("*.json")):
        try:
            obj = json.loads(_read_text_bounded(p, max_bytes=MAX_PROJECT_FILE_BYTES))
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        pid = str(obj.get("id") or p.stem).strip()
        if not pid or pid in ("default-cli-project", "outside-of-project"):
            continue
        name = str(obj.get("name") or pid).strip()
        resources = (obj.get("projectResources") or {}).get("resources") or []
        folders_count = len(resources) if isinstance(resources, list) else 0
        out.append({"id": pid, "name": name, "folders_count": folders_count})
    out.sort(key=lambda item: (item["name"].lower(), item["id"].lower()))
    return out


class SettingsStore:
    """Encapsulates safe file I/O, state inspection, and batch action dispatch."""

    def __init__(
        self,
        gemini_dir: Path,
        app_data_dir: Path,
        *,
        sync_script: Optional[Path] = None,
        allow_cli_fallback: bool = True,
        sidecar_wait_seconds: float = 2.5,
        sidecar_exec_wait_seconds: float = 12.0,
    ) -> None:
        self.gemini_dir = gemini_dir
        self.app_data_dir = app_data_dir
        self.cli_data_dir = gemini_dir / "antigravity-cli"
        self.config_path = app_data_dir / "cli_sync_config.json"
        self.status_path = app_data_dir / "cli_sync_status.json"
        self.action_request_path = app_data_dir / "cli_sync_action_request.json"
        self.action_queue_dir = app_data_dir / ACTION_QUEUE_DIRNAME
        self.config_lock_path = app_data_dir / ".cli_sync_config.json.lock"
        self.action_lock_path = app_data_dir / ".cli_sync_action_request.lock"
        self.import_map_path = app_data_dir / "cli_import_map.json"
        self.watch_lock_path = app_data_dir / "cli_sync_watch.lock"
        self.sync_script = sync_script or (Path(__file__).resolve().parent / "cli_to_app_sync.py")
        self.allow_cli_fallback = allow_cli_fallback
        self.sidecar_wait_seconds = max(0.2, float(sidecar_wait_seconds))
        self.sidecar_exec_wait_seconds = max(0.5, float(sidecar_exec_wait_seconds))
        self._action_lock = threading.Lock()
        self._config_lock = threading.Lock()
        self._src_ts_lock = threading.Lock()
        self._src_ts_cache: Dict[Tuple[str, int, int], int] = {}
        self._sync_mod: Any = None

    def _load_sync_module(self) -> Any:
        """Lazily import sibling cli_to_app_sync module for read-only helpers."""
        if self._sync_mod is not None:
            return self._sync_mod
        scripts_dir = str(Path(__file__).resolve().parent)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import cli_to_app_sync as _sync_mod  # type: ignore[import-not-found]

        self._sync_mod = _sync_mod
        return _sync_mod

    @staticmethod
    def _parse_iso_ts_sec(raw: Any) -> int:
        if not isinstance(raw, str) or not raw.strip():
            return 0
        try:
            s = raw.strip()
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            dt = datetime.datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.timezone.utc)
            return max(0, int(dt.timestamp()))
        except Exception:
            return 0

    def _resolve_source_ts_readonly(self, cli_uuid: str, entry: Dict[str, Any]) -> int:
        """Resolve true unshifted source timestamp (Unix seconds) without writing to disk."""
        recorded = entry.get("source_last_modified_sec")
        if isinstance(recorded, (int, float)) and not isinstance(recorded, bool) and int(recorded) > 0:
            return int(recorded)

        src_db = self.cli_data_dir / "conversations" / f"{cli_uuid}.db"
        fallback_mtime_ns = 0
        raw_mtime_ns = entry.get("source_mtime_ns")
        if isinstance(raw_mtime_ns, int) and not isinstance(raw_mtime_ns, bool) and raw_mtime_ns > 0:
            fallback_mtime_ns = raw_mtime_ns

        if src_db.exists():
            try:
                st = src_db.stat()
                cache_key = (cli_uuid, st.st_mtime_ns, st.st_size)
                with self._src_ts_lock:
                    cached = self._src_ts_cache.get(cache_key)
                if cached is not None:
                    return cached
                ts = 0
                try:
                    sync_mod = self._load_sync_module()
                    ts = int(sync_mod.resolve_source_last_modified_sec(src_db, fallback_mtime_ns))
                except Exception:
                    ts = int(st.st_mtime)
                if ts > 0:
                    with self._src_ts_lock:
                        if len(self._src_ts_cache) > 4096:
                            self._src_ts_cache.clear()
                        self._src_ts_cache[cache_key] = ts
                    return ts
            except OSError:
                pass

        if fallback_mtime_ns > 0:
            return int(fallback_mtime_ns // 1_000_000_000)

        for key in ("updated_at", "imported_at"):
            parsed = self._parse_iso_ts_sec(entry.get(key))
            if parsed > 0:
                return parsed
        return 0

    def get_display_timestamps_payload(self) -> Dict[str, Any]:
        """Return `{app_uuid: true_unix_sec}` map for shifted CLI rows to restore sidebar display."""
        cfg = self.get_config_payload()["config"]
        enabled = bool(cfg.get("restore_display_timestamps", True))
        sort_to_bottom = bool(cfg.get("sort_to_bottom", False))
        sort_years = int(cfg.get("sort_to_bottom_years", 10) or 10)
        now_sec = int(time.time())

        ts_map: Dict[str, int] = {}
        if enabled:
            imap = self._read_import_map()
            conv_dir = self.app_data_dir / "conversations"
            for cli_uuid, entry in imap.items():
                if not isinstance(entry, dict):
                    continue
                if not (entry.get("sort_to_bottom") or entry.get("timestamp_shifted")):
                    continue
                app_uuid = str(entry.get("app_uuid") or "").strip()
                if not app_uuid:
                    continue
                if not (conv_dir / f"{app_uuid}.db").exists():
                    continue
                src_ts = self._resolve_source_ts_readonly(cli_uuid, entry)
                if src_ts > 0:
                    ts_map[app_uuid] = src_ts

        return {
            "ok": True,
            "enabled": enabled,
            "sort_to_bottom": sort_to_bottom,
            "sort_to_bottom_years": sort_years,
            "active": bool(enabled and len(ts_map) > 0),
            "count": len(ts_map),
            "server_time_sec": now_sec,
            "map": ts_map,
        }

    def preview_prune_direct(self, params: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        """Run read-only prune preview locally without blocking the sidecar action queue."""
        request_id = str(uuid.uuid4())
        try:
            sync_mod = self._load_sync_module()
            cfg = self.get_config_payload()["config"]
            raw_ids = params.get("ids")
            wanted_ids = set(raw_ids) if isinstance(raw_ids, list) and raw_ids else None
            preview = sync_mod.evaluate_prune_candidates(
                gemini_dir=self.gemini_dir,
                cfg=cfg,
                wanted_ids=wanted_ids,
                include_protected=bool(params.get("include_protected", False)),
                remove_all=bool(params.get("remove_all", False)),
            )
            msg = (
                f"Preview: {preview['would_prune']} would be removed, "
                f"{preview['would_keep']} kept ({preview['protected']} protected) "
                f"out of {preview['total_alive']} imported."
            )
            return HTTPStatus.OK, {
                "ok": True,
                "via": "direct",
                "request_id": request_id,
                "action": "preview_prune",
                "result": {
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
                },
            }
        except Exception as exc:
            return HTTPStatus.INTERNAL_SERVER_ERROR, {
                "ok": False,
                "via": "direct",
                "request_id": request_id,
                "action": "preview_prune",
                "error": f"Failed to preview prune: {exc}",
            }

    def get_config_payload(self) -> Dict[str, Any]:
        with self._config_lock:
            cfg, exists, err = load_config_safe(self.config_path)
        return {
            "config": cfg,
            "defaults": default_config(),
            "exists": exists,
            "parse_error": err,
            "config_path": str(self.config_path),
        }

    def save_config(self, raw: Any) -> Tuple[Optional[Dict[str, Any]], List[str]]:
        normalized, errors = validate_and_normalize_config(raw)
        if errors:
            return None, errors
        with self._config_lock:
            with CrossProcessFileLock(self.config_lock_path):
                keep_unusable_config(self.config_path)
                atomic_write_json(self.config_path, normalized)
        return normalized, []

    def reset_config(self) -> Dict[str, Any]:
        cfg = default_config()
        with self._config_lock:
            with CrossProcessFileLock(self.config_lock_path):
                keep_unusable_config(self.config_path)
                atomic_write_json(self.config_path, cfg)
        return cfg

    def read_status(self) -> Dict[str, Any]:
        status: Dict[str, Any] = {}
        status_exists = self.status_path.exists()
        if status_exists:
            try:
                loaded = json.loads(_read_text_bounded(self.status_path, max_bytes=MAX_STATUS_FILE_BYTES))
                if isinstance(loaded, dict):
                    status = loaded
            except Exception as exc:
                status = {"status_read_error": str(exc)}

        pid = status.get("pid")
        pid_alive = is_pid_alive(pid)
        lock_held = is_lock_held(self.watch_lock_path)
        running = bool(pid_alive or lock_held)

        return {
            "running": running,
            "pid_alive": pid_alive,
            "lock_held": lock_held,
            "status_file_exists": status_exists,
            "raw": status,
        }

    def _read_import_map(self) -> Dict[str, Dict[str, Any]]:
        if not self.import_map_path.exists():
            return {}
        try:
            raw = json.loads(_read_text_bounded(self.import_map_path, max_bytes=MAX_IMPORT_MAP_BYTES))
            if isinstance(raw, dict):
                return {str(k): v for k, v in raw.items() if isinstance(v, dict)}
        except Exception:
            pass
        return {}

    def _build_imported_items(
        self, project_names: Dict[str, str]
    ) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
        imap = self._read_import_map()
        conv_dir = self.app_data_dir / "conversations"
        ann_dir = self.app_data_dir / "annotations"

        items: List[Dict[str, Any]] = []
        counts = {
            "total_synced": 0,
            "active_in_app": 0,
            "archived": 0,
            "deleted_in_app": 0,
            "marked_read": 0,
            "sorted_bottom": 0,
        }

        for cli_uuid, entry in imap.items():
            app_uuid = str(entry.get("app_uuid") or "").strip()
            if not app_uuid:
                continue
            counts["total_synced"] += 1
            app_db_exists = (conv_dir / f"{app_uuid}.db").exists()
            ann_path = ann_dir / f"{app_uuid}.pbtxt"
            ann_exists = app_db_exists and ann_path.exists()
            ann = parse_annotation_pbtxt(ann_path) if ann_exists else {
                "title": "",
                "archived": False,
                "marked_as_unread": False,
                "tags": [],
                "last_user_view_time": None,
                "inbox_resolved_at": None,
            }

            title = ann.get("title") or str(entry.get("title") or "")
            archived = bool(ann.get("archived", False)) if ann_exists else bool(entry.get("archived", False))
            has_view_ts = ann.get("last_user_view_time") is not None
            marked_unread = bool(ann.get("marked_as_unread", False))
            read_hint = bool(has_view_ts and not marked_unread)
            sorted_bottom = bool(entry.get("sort_to_bottom") or entry.get("timestamp_shifted"))

            if not app_db_exists:
                counts["deleted_in_app"] += 1
                state = "deleted"
            elif archived:
                counts["archived"] += 1
                state = "archived"
            else:
                counts["active_in_app"] += 1
                state = "visible"

            if app_db_exists and read_hint:
                counts["marked_read"] += 1
            if sorted_bottom:
                counts["sorted_bottom"] += 1

            target_proj = str(entry.get("target_project_id") or "")
            orig_proj = str(entry.get("orig_project_id") or "")
            proj_label = project_names.get(target_proj) or (
                "Standalone" if target_proj == "outside-of-project" else (target_proj or orig_proj or "-")
            )

            items.append(
                {
                    "cli_uuid": cli_uuid,
                    "app_uuid": app_uuid,
                    "title": title,
                    "steps": int(entry.get("steps") or 0),
                    "target_project_id": target_proj,
                    "orig_project_id": orig_proj,
                    "project_label": proj_label,
                    "imported_at": str(entry.get("imported_at") or ""),
                    "updated_at": str(entry.get("updated_at") or entry.get("imported_at") or ""),
                    "state": state,
                    "app_db_exists": app_db_exists,
                    "archived": archived,
                    "read_hint": read_hint,
                    "sorted_bottom": sorted_bottom,
                    "tags": ann.get("tags") or [],
                    "interaction_mode": entry.get("interaction_mode"),
                }
            )

        items.sort(key=lambda x: (x["updated_at"], x["imported_at"], x["cli_uuid"]), reverse=True)
        return items, counts

    def get_imported_list(
        self,
        *,
        query: str = "",
        project: str = "",
        state: str = "",
        limit: int = 100,
        offset: int = 0,
    ) -> Dict[str, Any]:
        projects = load_projects_list(self.gemini_dir)
        proj_names = {p["id"]: p["name"] for p in projects}
        items, counts = self._build_imported_items(proj_names)

        q = query.strip().lower()
        proj_filter = project.strip()
        state_filter = state.strip().lower()

        filtered: List[Dict[str, Any]] = []
        for item in items:
            if state_filter and state_filter != "all" and item["state"] != state_filter:
                continue
            if proj_filter and proj_filter != "all" and item["target_project_id"] != proj_filter:
                continue
            if q:
                hay = " ".join(
                    (
                        item["title"],
                        item["cli_uuid"],
                        item["app_uuid"],
                        item["project_label"],
                        item["target_project_id"],
                        " ".join(item["tags"]),
                    )
                ).lower()
                if q not in hay:
                    continue
            filtered.append(item)

        safe_offset = max(0, offset)
        safe_limit = min(max(1, limit), 500)
        page = filtered[safe_offset : safe_offset + safe_limit]
        return {
            "total": len(items),
            "filtered": len(filtered),
            "offset": safe_offset,
            "limit": safe_limit,
            "counts": counts,
            "items": page,
        }

    def get_state_payload(self, *, mode: str) -> Dict[str, Any]:
        cfg_payload = self.get_config_payload()
        status_info = self.read_status()
        projects = load_projects_list(self.gemini_dir)
        proj_names = {p["id"]: p["name"] for p in projects}
        _, counts = self._build_imported_items(proj_names)

        cli_conv_dir = self.cli_data_dir / "conversations"
        cli_db_count = 0
        if cli_conv_dir.exists():
            try:
                cli_db_count = sum(1 for _ in cli_conv_dir.glob("*.db"))
            except OSError:
                cli_db_count = 0

        counts["cli_source_dbs"] = cli_db_count
        return {
            "version": APP_VERSION,
            "mode": mode,
            "can_open_conversation": mode == "sidecar",
            "config": cfg_payload["config"],
            "defaults": cfg_payload["defaults"],
            "config_exists": cfg_payload["exists"],
            "config_parse_error": cfg_payload["parse_error"],
            "config_path": cfg_payload["config_path"],
            "status": status_info,
            "projects": projects,
            "summary": counts,
            "server_time": _utc_now_iso(),
        }

    def _validate_action_params(
        self, action: str, params: Any
    ) -> Tuple[Dict[str, Any], List[str]]:
        if params is None:
            return {}, []
        if not isinstance(params, dict):
            return {}, ["params must be a JSON object"]

        cleaned: Dict[str, Any] = {}
        errors: List[str] = []

        if "ids" in params and params["ids"] is not None:
            raw_ids = params["ids"]
            if not isinstance(raw_ids, list):
                errors.append("params.ids must be a list of UUID strings")
            else:
                ids_out: List[str] = []
                for idx, item in enumerate(raw_ids):
                    if not isinstance(item, str) or not UUID_LIKE_RE.match(item.strip()):
                        errors.append(f"params.ids[{idx}] is not a valid conversation ID")
                    else:
                        cid = item.strip()
                        if cid not in ids_out:
                            ids_out.append(cid)
                if len(ids_out) > 500:
                    errors.append("params.ids exceeds max 500 items")
                elif ids_out:
                    cleaned["ids"] = ids_out

        for bkey in (
            "sort_to_bottom",
            "inbox_auto_resolve",
            "force",
            "sync_archive",
            "include_protected",
            "remove_all",
            "dry_run",
        ):
            if bkey in params and params[bkey] is not None:
                if not isinstance(params[bkey], bool):
                    errors.append(f"params.{bkey} must be a boolean")
                else:
                    cleaned[bkey] = params[bkey]

        if "sort_to_bottom_years" in params and params["sort_to_bottom_years"] is not None:
            yrs = params["sort_to_bottom_years"]
            if isinstance(yrs, bool) or not isinstance(yrs, int) or yrs < 1 or yrs > 25:
                errors.append("params.sort_to_bottom_years must be an integer between 1 and 25")
            else:
                cleaned["sort_to_bottom_years"] = yrs

        return cleaned, errors

    def _run_cli_fallback(
        self, action: str, params: Dict[str, Any]
    ) -> Dict[str, Any]:
        if not self.sync_script.exists():
            return {
                "ok": False,
                "via": "none",
                "error": "Sync sidecar is not running and cli_to_app_sync.py was not found.",
            }

        action_flag_map = {
            "hide_imported": ["--hide-imported"],
            "show_imported": ["--show-imported"],
            "mark_imported_read": ["--mark-imported-read"],
            "apply_sort_to_bottom": ["--apply-sort-to-bottom"],
            "restore_timestamps": ["--restore-timestamps"],
            "apply_existing": ["--apply-existing"],
            "sync_now": ["--apply"],
            "preview_prune": ["--preview-prune"],
            "prune_filtered": ["--prune-filtered"],
            "remove_imported": ["--remove-imported"],
        }
        flags = list(action_flag_map[action])
        if action in ("apply_sort_to_bottom", "apply_existing"):
            if "sort_to_bottom" in params:
                flags.append("--sort-to-bottom" if params["sort_to_bottom"] else "--no-sort-to-bottom")
            if "sort_to_bottom_years" in params:
                flags.extend(["--sort-to-bottom-years", str(params["sort_to_bottom_years"])])
        if action in ("mark_imported_read", "apply_existing") and "inbox_auto_resolve" in params:
            flags.append("--inbox-auto-resolve" if params["inbox_auto_resolve"] else "--no-inbox-auto-resolve")
        if action == "apply_existing" and params.get("sync_archive"):
            flags.append("--sync-archive")
        if action in ("preview_prune", "prune_filtered", "remove_imported"):
            if params.get("include_protected"):
                flags.append("--include-protected")
            if params.get("dry_run") and action != "preview_prune":
                flags.append("--dry-run")
        if action == "sync_now" and params.get("force", True):
            flags.append("--force")
        for cid in params.get("ids", []):
            flags.extend(["--id", cid])

        cmd = [
            sys.executable,
            "-X",
            "utf8",
            str(self.sync_script),
            "--gemini-dir",
            str(self.gemini_dir),
            *flags,
        ]
        child_env = os.environ.copy()
        child_env["PYTHONUTF8"] = "1"
        child_env["PYTHONIOENCODING"] = "utf-8:replace"
        try:
            proc = subprocess.run(
                cmd,
                env=child_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=CLI_FALLBACK_TIMEOUT_SEC,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "via": "cli_fallback",
                "error": f"Direct CLI fallback timed out after {CLI_FALLBACK_TIMEOUT_SEC}s.",
            }
        except OSError as exc:
            return {
                "ok": False,
                "via": "cli_fallback",
                "error": f"Failed to start CLI fallback: {exc}",
            }

        out_lines = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
        err_lines = [line.strip() for line in (proc.stderr or "").splitlines() if line.strip()]
        tail_msg = " | ".join((out_lines or err_lines)[-3:])[:400]
        if proc.returncode != 0:
            return {
                "ok": False,
                "via": "cli_fallback",
                "exit_code": proc.returncode,
                "error": tail_msg or f"CLI fallback exited with status {proc.returncode}",
            }
        return {
            "ok": True,
            "via": "cli_fallback",
            "message": tail_msg or f"Completed {action} via offline CLI fallback.",
            "completed_at": _utc_now_iso(),
        }

    def _enqueue_action_request(self, req_payload: Dict[str, Any]) -> Path:
        """Publish one action request for the sync sidecar and return the file that carries it.

        The legacy single-slot file is used whenever it is free, so sidecars that predate the queue
        directory keep working. Only when another unconsumed request already occupies the slot is a
        uniquely named per-request file enqueued instead, so concurrent UI instances never overwrite
        or drop pending actions. Raises TimeoutError when the cross-process action lock stays busy.
        """
        with CrossProcessFileLock(self.action_lock_path):
            if not self.action_request_path.exists():
                target_req_path = self.action_request_path
            else:
                self.action_queue_dir.mkdir(parents=True, exist_ok=True)
                # Request ids are our own UUIDs; the filter only keeps the file name safe by construction.
                request_id = re.sub(r"[^A-Za-z0-9_-]", "_", str(req_payload.get("request_id") or uuid.uuid4()))[:64]
                target_req_path = self.action_queue_dir / f"{time.time_ns():020d}_{request_id}.json"
            atomic_write_json(target_req_path, req_payload)
            return target_req_path

    def dispatch_action(self, raw: Any) -> Tuple[int, Dict[str, Any]]:
        if not isinstance(raw, dict):
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "Request body must be a JSON object"}

        action = raw.get("action")
        if not isinstance(action, str) or action not in VALID_ACTIONS:
            return HTTPStatus.BAD_REQUEST, {
                "ok": False,
                "error": f"action must be one of {', '.join(VALID_ACTIONS)}",
            }

        params, errors = self._validate_action_params(action, raw.get("params"))
        if errors:
            return HTTPStatus.BAD_REQUEST, {"ok": False, "error": "; ".join(errors), "errors": errors}

        if action == "preview_prune":
            return self.preview_prune_direct(params)

        request_id = str(uuid.uuid4())
        req_payload = {
            "request_id": request_id,
            "action": action,
            "params": params,
            "requested_at": _utc_now_iso(),
        }

        with self._action_lock:
            try:
                target_req_path = self._enqueue_action_request(req_payload)
            except TimeoutError:
                return HTTPStatus.SERVICE_UNAVAILABLE, {
                    "ok": False,
                    "via": "sidecar",
                    "request_id": request_id,
                    "action": action,
                    "error": "Action queue lock timed out; please retry.",
                }

            # Phase 1: wait for running sidecar to pick up (consume/claim) or finish the request.
            pickup_deadline = time.monotonic() + self.sidecar_wait_seconds
            picked_up = False
            while time.monotonic() < pickup_deadline:
                result = self._find_completed_action(request_id)
                if result is not None:
                    return HTTPStatus.OK, {
                        "ok": result.get("status") != "error",
                        "via": "sidecar",
                        "request_id": request_id,
                        "action": action,
                        "result": result,
                    }
                if not target_req_path.exists():
                    picked_up = True
                    break
                time.sleep(0.08)

            # Phase 2: sidecar picked up the request; wait longer for completion.
            if picked_up:
                exec_deadline = time.monotonic() + self.sidecar_exec_wait_seconds
                while time.monotonic() < exec_deadline:
                    result = self._find_completed_action(request_id)
                    if result is not None:
                        return HTTPStatus.OK, {
                            "ok": result.get("status") != "error",
                            "via": "sidecar",
                            "request_id": request_id,
                            "action": action,
                            "result": result,
                        }
                    time.sleep(0.1)
                return HTTPStatus.ACCEPTED, {
                    "ok": True,
                    "via": "sidecar",
                    "pending": True,
                    "request_id": request_id,
                    "action": action,
                    "message": "Action accepted by running sync sidecar and is still processing.",
                }

            # Not picked up in time: atomically retract only if still our own unconsumed request.
            try:
                retracted = self._retract_if_same_request(target_req_path, request_id)
            except TimeoutError:
                # The request is still published and may be executed later: running the CLI fallback
                # now could execute it twice, and claiming "picked up" would be a guess.
                return HTTPStatus.SERVICE_UNAVAILABLE, {
                    "ok": False,
                    "via": "sidecar",
                    "request_id": request_id,
                    "action": action,
                    "error": (
                        "The action request could not be withdrawn; "
                        "it may still run once the sync sidecar picks it up."
                    ),
                }
            if not retracted:
                # Sidecar claimed it right at the deadline boundary: check result once more before fallback.
                result = self._find_completed_action(request_id)
                if result is not None:
                    return HTTPStatus.OK, {
                        "ok": result.get("status") != "error",
                        "via": "sidecar",
                        "request_id": request_id,
                        "action": action,
                        "result": result,
                    }
                return HTTPStatus.ACCEPTED, {
                    "ok": True,
                    "via": "sidecar",
                    "pending": True,
                    "request_id": request_id,
                    "action": action,
                    "message": "Action was claimed by running sync sidecar at the timeout boundary.",
                }

            if is_lock_held(self.watch_lock_path):
                # The daemon is alive, just busy. A child process writing next to it would import the
                # same conversations a second time, as clones neither import map keeps track of.
                return HTTPStatus.SERVICE_UNAVAILABLE, {
                    "ok": False,
                    "via": "sidecar",
                    "request_id": request_id,
                    "action": action,
                    "error": (
                        "The sync sidecar is still running and busy, so it did not take the request in time. "
                        "Nothing was changed; please try again in a moment."
                    ),
                }

            if self.allow_cli_fallback:
                fb = self._run_cli_fallback(action, params)
                code = HTTPStatus.OK if fb.get("ok") else HTTPStatus.SERVICE_UNAVAILABLE
                fb["request_id"] = request_id
                fb["action"] = action
                return code, fb

            return HTTPStatus.SERVICE_UNAVAILABLE, {
                "ok": False,
                "via": "sidecar",
                "request_id": request_id,
                "action": action,
                "error": "Sync sidecar did not pick up the action request (is it running?).",
            }

    def _find_completed_action(self, request_id: str) -> Optional[Dict[str, Any]]:
        if not self.status_path.exists():
            return None
        try:
            data = json.loads(_read_text_bounded(self.status_path, max_bytes=MAX_STATUS_FILE_BYTES))
        except Exception:
            return None
        if not isinstance(data, dict):
            return None
        last_action = data.get("last_action")
        if isinstance(last_action, dict) and last_action.get("request_id") == request_id:
            return last_action
        recent = data.get("recent_actions")
        if isinstance(recent, list):
            for entry in reversed(recent):
                if isinstance(entry, dict) and entry.get("request_id") == request_id:
                    return entry
        return None

    @staticmethod
    def _retry_sharing_violation(op: Callable[[], Any]) -> bool:
        """Run one rename/unlink, riding out transient Windows sharing violations.

        Returns True when it went through and False when the file is already gone. A violation
        that outlasts the retries is re-raised, because the file is then still in place.
        """
        for attempt in range(SHARING_RETRIES):
            try:
                op()
                return True
            except FileNotFoundError:
                return False
            except PermissionError:
                if attempt >= SHARING_RETRIES - 1:
                    raise
                time.sleep(min(SHARING_PAUSE_MAX_SEC, 0.005 * 2**attempt))
        raise AssertionError("unreachable")  # pragma: no cover

    def _retract_if_same_request(self, req_path: Path, request_id: str) -> bool:
        """Atomically retract an unconsumed request via rename+verify (eliminates TOCTOU).

        Returns True when our request was withdrawn before any sidecar could consume it and False
        when it was no longer there to withdraw (a sidecar claimed it first). Raises TimeoutError
        when the action lock stays busy or the file cannot be moved, i.e. whenever the request may
        still be on disk.
        """
        with CrossProcessFileLock(self.action_lock_path):
            claim = req_path.with_name(f".{req_path.name}.retract.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
            try:
                if req_path.parent == self.action_queue_dir:
                    # Queue file names are unique per request: nothing else can own this one.
                    return self._retry_sharing_violation(req_path.unlink)
                if not self._retry_sharing_violation(lambda: os.replace(str(req_path), str(claim))):
                    return False
            except OSError as exc:
                raise TimeoutError(f"Could not withdraw action request: {exc}") from exc

            try:
                data = json.loads(_read_text_bounded(claim, max_bytes=MAX_REQUEST_BODY_BYTES))
            except Exception:
                data = None
            if data is None or (isinstance(data, dict) and data.get("request_id") == request_id):
                # Ours (or unreadable, which no sidecar could have executed either): drop it.
                try:
                    claim.unlink(missing_ok=True)
                except OSError:
                    pass
                return True

            # The slot holds somebody else's pending request (ours was consumed and the slot reused):
            # put it back without losing it.
            try:
                if not req_path.exists():
                    os.replace(str(claim), str(req_path))
                else:
                    self.action_queue_dir.mkdir(parents=True, exist_ok=True)
                    fallback_q = self.action_queue_dir / f"{time.time_ns():020d}_{uuid.uuid4().hex[:8]}.json"
                    os.replace(str(claim), str(fallback_q))
            except OSError:
                try:
                    claim.unlink(missing_ok=True)
                except OSError:
                    pass
            return False


def _reject_json_constant(name: str) -> Any:
    raise ValueError(f"{name} is not valid JSON")


def _without_non_finite(value: Any) -> Any:
    """Replace NaN/Infinity (left behind in a status or config file) by None."""
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {k: _without_non_finite(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_without_non_finite(v) for v in value]
    return value


class SettingsUIServer(ThreadingHTTPServer):
    """Loopback-only HTTP server with explicit security context and bounded concurrency."""

    # On Windows SO_REUSEADDR lets a second socket bind a port that is already being served; elsewhere
    # it only skips the TIME_WAIT delay after a restart.
    allow_reuse_address = os.name != "nt"
    allow_reuse_port = False
    daemon_threads = True
    request_queue_size = 32

    def __init__(
        self,
        host: str,
        port: int,
        store: SettingsStore,
        *,
        ui_dir: Path,
        mode: str,
        auth_token: str,
        embed_csrf_meta: bool,
        sdk_preload_path: Optional[Path] = None,
    ) -> None:
        if host != LOOPBACK_HOST:
            raise ValueError(f"SettingsUIServer must bind strictly to {LOOPBACK_HOST}, got {host!r}")
        self.store = store
        self.ui_dir = ui_dir
        self.mode = mode
        self.auth_token = auth_token
        self.embed_csrf_meta = embed_csrf_meta
        self.sdk_preload_path = sdk_preload_path
        self._conn_sem = threading.BoundedSemaphore(MAX_CONCURRENT_HTTP_REQUESTS)
        super().__init__((host, port), SettingsUIRequestHandler)

    def server_bind(self) -> None:
        exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if exclusive is not None:
            self.socket.setsockopt(socket.SOL_SOCKET, exclusive, 1)
        super().server_bind()

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._conn_sem.acquire(timeout=0.5):
            self._refuse_connection(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:  # no handler thread was started, so nobody else gives the slot back
            self._conn_sem.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._conn_sem.release()

    def _refuse_connection(self, request: Any) -> None:
        """Answer 503 from the accept loop, without spending a thread on the connection."""
        body = b'{"ok":false,"error":"Too many connections"}'
        head = (
            "HTTP/1.1 503 Service Unavailable\r\n"
            "Content-Type: application/json; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n"
        )
        try:
            request.settimeout(0.1)
            request.sendall(head.encode("ascii") + body)
            request.shutdown(socket.SHUT_WR)
            # Closing with unread input resets the connection, and the client may lose the answer.
            request.recv(65536)
        except OSError:
            pass
        self.shutdown_request(request)

    @property
    def bound_port(self) -> int:
        return int(self.server_address[1])


class SettingsUIRequestHandler(BaseHTTPRequestHandler):
    """HTTP handler enforcing loopback Host, same-origin/CORS, CSP, and token auth."""

    server: SettingsUIServer  # type: ignore[assignment]
    protocol_version = "HTTP/1.1"
    timeout = HTTP_SOCKET_TIMEOUT_SEC

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Keep stdout/stderr quiet during normal polling to minimize log disk writes.
        return

    def _allowed_hosts(self) -> Tuple[str, ...]:
        port = self.server.bound_port
        return (
            f"127.0.0.1:{port}",
            f"localhost:{port}",
            f"[::1]:{port}",
            "127.0.0.1",
            "localhost",
            "[::1]",
        )

    def _allowed_origins(self) -> Tuple[str, ...]:
        port = self.server.bound_port
        return (
            f"http://127.0.0.1:{port}",
            f"http://localhost:{port}",
            f"http://[::1]:{port}",
        )

    def _extract_token(self, parsed_url: urllib.parse.ParseResult) -> str:
        hdr = (self.headers.get("X-Sidecar-Token") or "").strip()
        if hdr:
            return hdr
        qs = urllib.parse.parse_qs(parsed_url.query, keep_blank_values=False)
        vals = qs.get("token")
        return vals[0].strip() if vals else ""

    def _has_valid_token(self, parsed_url: urllib.parse.ParseResult) -> bool:
        expected = self.server.auth_token
        if not expected:
            return False
        provided = self._extract_token(parsed_url)
        if not provided:
            return False
        # As bytes: compare_digest() raises TypeError for non-ASCII str.
        return hmac.compare_digest(provided.encode("utf-8", "replace"), expected.encode("utf-8", "replace"))

    def _check_host_and_origin(
        self, parsed_url: urllib.parse.ParseResult, *, is_mutation: bool
    ) -> Optional[Tuple[int, str]]:
        host = (self.headers.get("Host") or "").strip().lower()
        if host and host not in self._allowed_hosts():
            return HTTPStatus.FORBIDDEN, "Forbidden Host header"

        fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if fetch_site == "cross-site":
            return HTTPStatus.FORBIDDEN, "Cross-site requests are blocked"

        origin = (self.headers.get("Origin") or "").strip()
        if origin:
            origin_l = origin.lower()
            if origin_l in self._allowed_origins():
                pass
            elif self.server.mode == "sidecar" and (
                origin_l == "null" or origin_l.startswith("plugin://")
            ):
                # Sandboxed/blob sidecar iframes may send Origin: null or plugin://;
                # mutations still require a valid sidecar token below.
                if is_mutation and not self._has_valid_token(parsed_url):
                    return HTTPStatus.UNAUTHORIZED, "Unauthorized"
            else:
                return HTTPStatus.FORBIDDEN, "Cross-origin requests are blocked"

        if is_mutation and not self._has_valid_token(parsed_url):
            return HTTPStatus.UNAUTHORIZED, "Missing or invalid X-Sidecar-Token"

        return None

    def _send_security_headers(
        self,
        *,
        content_type: str,
        content_length: int,
        is_html: bool = False,
        cache_control: str = "no-store",
    ) -> None:
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(content_length))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", cache_control)
        if is_html:
            csp = (
                "default-src 'self'; script-src 'self'; style-src 'self'; "
                "img-src 'self' data:; font-src 'self' data:; connect-src 'self'; "
                "object-src 'none'; base-uri 'none'; form-action 'none'; frame-src 'none'"
            )
            if self.server.mode != "sidecar":
                # The standalone page carries the mutation token; only the App embeds the sidecar page.
                csp += "; frame-ancestors 'none'"
                self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", csp)

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        *,
        content_type: str,
        is_html: bool = False,
        cache_control: str = "no-store",
    ) -> None:
        self.send_response(status)
        self._send_security_headers(
            content_type=content_type,
            content_length=len(body),
            is_html=is_html,
            cache_control=cache_control,
        )
        if status >= 400:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        self.wfile.flush()
        if self.close_connection:
            try:
                self.connection.shutdown(socket.SHUT_WR)
            except OSError:
                pass
            # Drain a bounded amount of unread request body so Windows TCP does
            # not emit an immediate RST before the client reads the 4xx response.
            try:
                self.connection.settimeout(0.2)
                remaining = 1024 * 1024
                while remaining > 0:
                    chunk = self.connection.recv(min(65536, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
            except OSError:
                pass

    def _send_json(self, status: int, payload: Dict[str, Any]) -> None:
        try:
            text = json.dumps(payload, ensure_ascii=False, allow_nan=False)
        except ValueError:
            # JSON.parse() rejects NaN/Infinity, which would leave the UI unable to load anything.
            text = json.dumps(_without_non_finite(payload), ensure_ascii=False)
        data = text.encode("utf-8")
        self._send_bytes(
            status,
            data,
            content_type="application/json; charset=utf-8",
            cache_control="no-store",
        )

    def _read_json_body(self, *, required: bool = False) -> Tuple[Optional[Any], Optional[Tuple[int, str]]]:
        missing = (HTTPStatus.BAD_REQUEST, "Request body is required")
        transfer_enc = (self.headers.get("Transfer-Encoding") or "").strip()
        if transfer_enc:
            return None, (HTTPStatus.LENGTH_REQUIRED, "Transfer-Encoding is not supported; provide Content-Length")

        cl_values = self.headers.get_all("Content-Length") or []
        if len(cl_values) > 1:
            return None, (HTTPStatus.BAD_REQUEST, "Duplicate Content-Length headers")
        raw_len = cl_values[0].strip() if cl_values else None
        if raw_len is None:
            return (None, missing) if required else ({}, None)
        if not raw_len.isascii() or not raw_len.isdigit():
            return None, (HTTPStatus.BAD_REQUEST, "Invalid Content-Length header")
        # Compare digit counts first: int() refuses very long digit strings (ValueError since 3.11).
        if len(raw_len) > 12 or int(raw_len) > MAX_REQUEST_BODY_BYTES:
            return None, (HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Request body exceeds 256 KiB limit")
        length = int(raw_len)
        if length == 0:
            return (None, missing) if required else ({}, None)

        chunks: List[bytes] = []
        remaining = length
        while remaining > 0:
            try:
                chunk = self.rfile.read(min(65536, remaining))
            except socket.timeout:
                return None, (HTTPStatus.REQUEST_TIMEOUT, "Timed out reading request body")
            except OSError as exc:
                return None, (HTTPStatus.BAD_REQUEST, f"Failed reading request body: {exc}")
            if not chunk:
                return None, (HTTPStatus.BAD_REQUEST, "Incomplete request body")
            chunks.append(chunk)
            remaining -= len(chunk)
        body = b"".join(chunks)
        try:
            return json.loads(body.decode("utf-8"), parse_constant=_reject_json_constant), None
        except Exception as exc:
            return None, (HTTPStatus.BAD_REQUEST, f"Invalid JSON body: {exc}")

    def _serve_index(self) -> None:
        index_path = self.server.ui_dir / "index.html"
        if not index_path.exists():
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "UI index.html not found"})
            return
        try:
            html = _read_text_bounded(index_path, max_bytes=MAX_STATIC_ASSET_BYTES)
        except (OSError, ValueError):
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Failed to read index.html"})
            return
        meta_token = self.server.auth_token if self.server.embed_csrf_meta else ""
        html = html.replace("__SIDECAR_CSRF_TOKEN__", meta_token)
        self._send_bytes(
            HTTPStatus.OK,
            html.encode("utf-8"),
            content_type="text/html; charset=utf-8",
            is_html=True,
            cache_control="no-store",
        )

    def _serve_preload(self) -> None:
        # In managed Antigravity sidecar mode, prefer the host's bundled sidecar_sdk/preload.js
        # when present so host keyboard forwarding and window.sidecar APIs match the App version.
        if (
            self.server.mode == "sidecar"
            and self.server.sdk_preload_path is not None
            and self.server.sdk_preload_path.exists()
        ):
            try:
                body = _read_bytes_bounded(self.server.sdk_preload_path, max_bytes=MAX_STATIC_ASSET_BYTES)
                self._send_bytes(
                    HTTPStatus.OK,
                    body,
                    content_type="application/javascript; charset=utf-8",
                    cache_control="no-store",
                )
                return
            except (OSError, ValueError):
                pass

        fallback = self.server.ui_dir / "preload_fallback.js"
        if not fallback.exists():
            self._send_bytes(
                HTTPStatus.OK,
                b"/* fallback preload unavailable */\n",
                content_type="application/javascript; charset=utf-8",
            )
            return
        try:
            fb_bytes = _read_bytes_bounded(fallback, max_bytes=MAX_STATIC_ASSET_BYTES)
        except (OSError, ValueError):
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Failed to read preload asset"})
            return
        self._send_bytes(
            HTTPStatus.OK,
            fb_bytes,
            content_type="application/javascript; charset=utf-8",
            cache_control="no-store",
        )

    def _serve_static(self, filename: str, content_type: str) -> None:
        file_path = self.server.ui_dir / filename
        if not file_path.exists():
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Asset not found"})
            return
        try:
            asset_bytes = _read_bytes_bounded(file_path, max_bytes=MAX_STATIC_ASSET_BYTES)
        except (OSError, ValueError):
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Failed to read static asset"})
            return
        self._send_bytes(
            HTTPStatus.OK,
            asset_bytes,
            content_type=content_type,
            cache_control="no-store",
        )

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        err = self._check_host_and_origin(parsed, is_mutation=False)
        if err is not None:
            self._send_json(err[0], {"ok": False, "error": err[1]})
            return

        path = parsed.path
        if path in ("/", "/index.html"):
            self._serve_index()
            return
        if path == "/preload.js":
            self._serve_preload()
            return
        if path == "/styles.css":
            self._serve_static("styles.css", "text/css; charset=utf-8")
            return
        if path == "/app.js":
            self._serve_static("app.js", "application/javascript; charset=utf-8")
            return
        if path == "/api/health":
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "mode": self.server.mode, "version": APP_VERSION},
            )
            return
        if path == "/api/state":
            self._send_json(
                HTTPStatus.OK,
                self.server.store.get_state_payload(mode=self.server.mode),
            )
            return
        if path == "/api/config":
            self._send_json(HTTPStatus.OK, self.server.store.get_config_payload())
            return
        if path == "/api/display-timestamps":
            self._send_json(HTTPStatus.OK, self.server.store.get_display_timestamps_payload())
            return
        if path == "/api/imported":
            qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
            q = qs.get("q", [""])[0]
            project = qs.get("project", [""])[0]
            state = qs.get("state", [""])[0]
            try:
                limit = int(qs.get("limit", ["100"])[0])
            except ValueError:
                limit = 100
            try:
                offset = int(qs.get("offset", ["0"])[0])
            except ValueError:
                offset = 0
            payload = self.server.store.get_imported_list(
                query=q,
                project=project,
                state=state,
                limit=limit,
                offset=offset,
            )
            self._send_json(HTTPStatus.OK, payload)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})

    def do_PUT(self) -> None:  # noqa: N802
        self._handle_mutation()

    def do_POST(self) -> None:  # noqa: N802
        self._handle_mutation()

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"ok": False, "error": "Method not allowed"})

    def do_DELETE(self) -> None:  # noqa: N802
        self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"ok": False, "error": "Method not allowed"})

    def _handle_mutation(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        err = self._check_host_and_origin(parsed, is_mutation=True)
        if err is not None:
            self._send_json(err[0], {"ok": False, "error": err[1]})
            return

        path = parsed.path
        if path == "/api/config":
            body, body_err = self._read_json_body(required=True)  # nothing would mean all defaults
            if body_err is not None:
                self._send_json(body_err[0], {"ok": False, "error": body_err[1]})
                return
            try:
                saved, errors = self.server.store.save_config(body)
            except TimeoutError as exc:
                self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": str(exc)})
                return
            except OSError as exc:
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"ok": False, "error": f"Config not changed: {exc}"},
                )
                return
            if errors or saved is None:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "error": "; ".join(errors), "errors": errors},
                )
                return
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "config": saved, "saved_at": _utc_now_iso()},
            )
            return

        if path == "/api/config/reset" and self.command == "POST":
            # The body carries nothing we need, but it must be consumed (and be well-formed): left
            # unread it would be parsed as the start of the next request on a keep-alive connection.
            _, body_err = self._read_json_body()
            if body_err is not None:
                self._send_json(body_err[0], {"ok": False, "error": body_err[1]})
                return
            try:
                cfg = self.server.store.reset_config()
            except TimeoutError as exc:
                self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": str(exc)})
                return
            except OSError as exc:
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"ok": False, "error": f"Config not changed: {exc}"},
                )
                return
            self._send_json(
                HTTPStatus.OK,
                {"ok": True, "config": cfg, "saved_at": _utc_now_iso()},
            )
            return

        if path == "/api/action" and self.command == "POST":
            body, body_err = self._read_json_body()
            if body_err is not None:
                self._send_json(body_err[0], {"ok": False, "error": body_err[1]})
                return
            try:
                status_code, resp = self.server.store.dispatch_action(body)
            except TimeoutError as exc:
                self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"ok": False, "error": str(exc)})
                return
            self._send_json(status_code, resp)
            return

        if path in ("/api/config/reset", "/api/action"):
            self._send_json(HTTPStatus.METHOD_NOT_ALLOWED, {"ok": False, "error": "Method not allowed"})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})


def create_server(
    *,
    gemini_dir: Optional[Path] = None,
    ui_dir: Optional[Path] = None,
    port: Optional[int] = None,
    sync_script: Optional[Path] = None,
    allow_cli_fallback: bool = True,
    sidecar_wait_seconds: float = 2.5,
    sidecar_exec_wait_seconds: float = 12.0,
) -> SettingsUIServer:
    """Create a configured SettingsUIServer (managed sidecar or standalone)."""
    resolved_gemini, resolved_app = resolve_paths(gemini_dir)
    resolved_ui = ui_dir or (Path(__file__).resolve().parent.parent / "ui")

    env_port_raw = os.environ.get("ANTIGRAVITY_SIDECAR_WEB_PORT", "").strip()
    env_token = os.environ.get("ANTIGRAVITY_SIDECAR_UI_TOKEN", "").strip()

    if port is None and env_port_raw:
        mode = "sidecar"
        bind_port = int(env_port_raw)
        if env_token:
            auth_token = env_token
            embed_csrf_meta = False
        else:
            auth_token = secrets.token_urlsafe(32)
            embed_csrf_meta = True
    else:
        mode = "standalone"
        bind_port = DEFAULT_STANDALONE_PORT if port is None else int(port)
        auth_token = secrets.token_urlsafe(32)
        embed_csrf_meta = True

    sdk_preload = resolved_app / "lib" / "node_modules" / "sidecar_sdk" / "preload.js"

    store = SettingsStore(
        resolved_gemini,
        resolved_app,
        sync_script=sync_script,
        allow_cli_fallback=allow_cli_fallback,
        sidecar_wait_seconds=sidecar_wait_seconds,
        sidecar_exec_wait_seconds=sidecar_exec_wait_seconds,
    )

    return SettingsUIServer(
        LOOPBACK_HOST,
        bind_port,
        store,
        ui_dir=resolved_ui,
        mode=mode,
        auth_token=auth_token,
        embed_csrf_meta=embed_csrf_meta,
        sdk_preload_path=sdk_preload,
    )


def _maybe_start_settings_modal_bridge(
    server: SettingsUIServer,
    *,
    disable_modal: bool,
    explicit_gemini_dir: Optional[Path],
    cdp_url: Optional[str],
    cdp_port: Optional[int],
) -> Optional[Any]:
    """Start optional loopback CDP Settings-modal bridge if enabled and available."""
    if disable_modal or os.environ.get("AGY_DISABLE_SETTINGS_MODAL", "").strip().lower() in ("1", "true", "yes"):
        return None
    has_explicit_cdp = bool(
        cdp_url
        or cdp_port is not None
        or os.environ.get("AGY_CDP_URL", "").strip()
        or os.environ.get("AGY_CDP_PORT", "").strip()
    )
    # Avoid attaching isolated --gemini-dir test instances to the user's live App unless CDP was explicitly requested.
    if explicit_gemini_dir is not None and not has_explicit_cdp:
        return None
    try:
        import settings_modal_bridge  # type: ignore[import-not-found]
    except Exception:
        return None
    try:
        bridge = settings_modal_bridge.SettingsModalBridge(
            server.store,
            server.ui_dir,
            app_version=APP_VERSION,
            explicit_cdp_url=cdp_url,
            explicit_cdp_port=cdp_port,
        )
        bridge.start()
        return bridge
    except Exception:
        return None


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
    parser = argparse.ArgumentParser(
        description="CLI Conversation Sync Settings Web UI (Antigravity Sidecar & standalone)."
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Loopback port to listen on (defaults to ANTIGRAVITY_SIDECAR_WEB_PORT or 8765)",
    )
    parser.add_argument(
        "--gemini-dir",
        type=Path,
        default=None,
        help="Override ~/.gemini root directory",
    )
    parser.add_argument(
        "--open",
        action="store_true",
        help="Open the settings URL in the default browser (standalone mode)",
    )
    parser.add_argument(
        "--no-settings-modal",
        action="store_true",
        help="Disable optional CDP integration into Antigravity's Settings modal",
    )
    parser.add_argument(
        "--cdp-url",
        type=str,
        default=None,
        help="Explicit loopback CDP endpoint URL (e.g. http://127.0.0.1:9222; overrides AGY_CDP_URL)",
    )
    parser.add_argument(
        "--cdp-port",
        type=int,
        default=None,
        help="Explicit loopback CDP port (overrides AGY_CDP_PORT)",
    )
    args = parser.parse_args(argv)

    try:
        server = create_server(gemini_dir=args.gemini_dir, port=args.port)
    except OSError as exc:
        wanted = args.port if args.port is not None else os.environ.get("ANTIGRAVITY_SIDECAR_WEB_PORT", "").strip()
        print(
            f"[settings-ui] Cannot listen on {LOOPBACK_HOST}:{wanted or DEFAULT_STANDALONE_PORT}: {exc}. "
            "Is another Settings UI already running?",
            file=sys.stderr,
            flush=True,
        )
        return 1
    url = f"http://{LOOPBACK_HOST}:{server.bound_port}/"

    def _shutdown_handler(signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, _shutdown_handler)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _shutdown_handler)

    modal_bridge = _maybe_start_settings_modal_bridge(
        server,
        disable_modal=bool(args.no_settings_modal),
        explicit_gemini_dir=args.gemini_dir,
        cdp_url=args.cdp_url,
        cdp_port=args.cdp_port,
    )

    print(f"[sidecar] listening on {LOOPBACK_HOST}:{server.bound_port}", flush=True)
    if server.mode == "standalone":
        print(f"[settings-ui] Open in browser: {url}", flush=True)
        if args.open:
            try:
                webbrowser.open(url)
            except Exception:
                pass

    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        if modal_bridge is not None:
            try:
                modal_bridge.stop()
            except Exception:
                pass
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
