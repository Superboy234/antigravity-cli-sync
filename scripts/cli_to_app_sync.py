#!/usr/bin/env python3
"""Safe CLI -> App conversation clone-sync & live Sidecar daemon for Antigravity.

Features:
- Defaults to `--dry-run` (read-only preview) unless `--apply` or `--watch` is passed.
- Uses non-blocking OS file lock probing (`LockFileEx` on Windows / `flock` on POSIX)
  on `presence/<uuid>.lock` and `-wal` checks to skip active CLI sessions.
- Uses SQLite online `backup()` API for crash-safe read snapshots.
- Clones completed CLI conversations into `~/.gemini/antigravity/conversations/`
  with fresh UUIDs, automatic workspace-URI project mapping, incremental `brain/`
  copying, and smart auto-titles for untitled sessions.
- When running inside a managed Antigravity Sidecar with inherited
  `ANTIGRAVITY_LS_ADDRESS` and `ANTIGRAVITY_CSRF_TOKEN`, uses the local
  `product.v1.ConversationService` API for instant live sidebar + search loading
  and atomic Hot-Replace on continued CLI sessions (preserving App annotations).
- App-side divergence guard and deletion respect prevent overwriting or
  resurrecting conversations modified or deleted in the App.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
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
from typing import Any, Dict, List, Optional, Set, Tuple

from decode_proto_wire import parse_wire_fields, rewrite_length_delimited_fields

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


def normalize_uri_to_path(uri: str) -> Optional[str]:
    """Normalize all 3 Antigravity Windows file:// URI variants to lowercase POSIX path."""
    if not uri:
        return None
    s = uri.strip()
    if s.lower().startswith("file:///"):
        rest = s[8:]
    elif s.lower().startswith("file://"):
        rest = s[7:]
    else:
        rest = s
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
        # Re-decode preserving original case for readability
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
        # Skip generic user home root like Users/<name>
        if len(parts) <= 2 and parts[0].lower() == "users":
            continue
        leaf = parts[-1]
        if leaf.lower() in GENERIC_LEAF_DIRS and len(parts) >= 2:
            leaf = parts[-2]
        if leaf.lower() in GENERIC_LEAF_DIRS or len(leaf) <= 1:
            continue
        return leaf[:28]
    return ""


def load_app_projects(projects_dir: Path) -> List[Tuple[str, str, str]]:
    """Return list of (normalized_folder_path, project_id, project_name), longest path first."""
    entries: List[Tuple[str, str, str]] = []
    if not projects_dir.exists():
        return entries
    for p in projects_dir.glob("*.json"):
        try:
            obj = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        pid = obj.get("id") or p.stem
        if pid in ("default-cli-project", "outside-of-project"):
            continue
        pname = obj.get("name") or pid
        resources = (obj.get("projectResources") or {}).get("resources") or []
        for r in resources:
            if not isinstance(r, dict):
                continue
            for key in ("gitFolder", "localFolder", "folder"):
                sub = r.get(key)
                if isinstance(sub, dict) and sub.get("folderUri"):
                    norm = normalize_uri_to_path(sub["folderUri"])
                    if norm:
                        entries.append((norm, pid, pname))
            if r.get("folderUri"):
                norm = normalize_uri_to_path(r["folderUri"])
                if norm:
                    entries.append((norm, pid, pname))
    entries.sort(key=lambda x: len(x[0]), reverse=True)
    return entries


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

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileW.restype = wintypes.HANDLE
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
    """Exclusive OS lock preventing duplicate `--watch` daemon instances."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = lock_path
        self._handle: Any = None

    def acquire(self) -> bool:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            GENERIC_READ = 0x80000000
            GENERIC_WRITE = 0x40000000
            FILE_SHARE_READ = 0x00000001
            FILE_SHARE_WRITE = 0x00000002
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

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateFileW.restype = wintypes.HANDLE
            h = k32.CreateFileW(
                str(self.lock_path),
                GENERIC_READ | GENERIC_WRITE,
                FILE_SHARE_READ | FILE_SHARE_WRITE,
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

    def release(self) -> None:
        if not self._handle:
            return
        if os.name == "nt":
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


def is_conversation_locked(presence_dir: Path, conv_id: str) -> bool:
    return _is_lock_file_held(presence_dir / f"{conv_id}.lock")


def is_desktop_app_running() -> bool:
    if os.name != "nt":
        return False
    try:
        out = subprocess.check_output(
            ["tasklist", "/FI", "IMAGENAME eq Antigravity.exe", "/NH"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
        return "Antigravity.exe" in out
    except Exception:
        return False


def load_cli_previews(cli_summary_db: Path) -> Dict[str, Tuple[str, str]]:
    """Return {conversation_id: (title, preview)} from a safe temporary snapshot."""
    res: Dict[str, Tuple[str, str]] = {}
    if not cli_summary_db.exists():
        return res
    try:
        with tempfile.TemporaryDirectory(prefix="agy_sync_sum_") as tmp:
            snap = Path(tmp) / "summary.db"
            shutil.copy2(cli_summary_db, snap)
            wal = Path(str(cli_summary_db) + "-wal")
            if wal.exists():
                shutil.copy2(wal, Path(str(snap) + "-wal"))
            con = sqlite3.connect(str(snap))
            con.execute("PRAGMA query_only = ON")
            for cid, title, preview in con.execute(
                "SELECT conversation_id, COALESCE(title, ''), COALESCE(preview, '') "
                "FROM conversation_summaries"
            ):
                res[cid] = (title, preview)
            con.close()
    except Exception:
        pass
    return res


def escape_pbtxt_string(s: str) -> str:
    cleaned = " ".join(s.replace("\r", " ").replace("\n", " ").split())
    cleaned = cleaned.replace("\\", "\\\\").replace('"', '\\"')
    return cleaned


def read_title_from_pbtxt(pbtxt_path: Path) -> Optional[str]:
    if not pbtxt_path.exists():
        return None
    try:
        txt = pbtxt_path.read_text(encoding="utf-8")
    except Exception:
        return None
    import re

    m = re.search(r'title\s*:\s*"((?:\\.|[^"\\])*)"', txt)
    if not m:
        return None
    raw = m.group(1)
    return raw.replace('\\"', '"').replace("\\\\", "\\")


def sqlite_safe_backup(src_db: Path, dst_db: Path) -> None:
    src = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True, timeout=5.0)
    try:
        dst = sqlite3.connect(str(dst_db))
        try:
            src.backup(dst)
            dst.commit()
        finally:
            dst.close()
    finally:
        src.close()


def inspect_conv_db(src_db: Path) -> Tuple[int, Optional[str], List[str], Optional[int], Optional[str]]:
    """Return (step_count, project_id, workspace_uris, interaction_mode, trajectory_id)."""
    with tempfile.TemporaryDirectory(prefix="agy_inspect_") as tmp:
        snap = Path(tmp) / "conv.db"
        shutil.copy2(src_db, snap)
        wal = Path(str(src_db) + "-wal")
        if wal.exists():
            shutil.copy2(wal, Path(str(snap) + "-wal"))
        con = sqlite3.connect(str(snap))
        con.execute("PRAGMA query_only = ON")
        steps = con.execute("SELECT COUNT(*) FROM steps").fetchone()[0]
        meta_row = con.execute("SELECT trajectory_id FROM trajectory_meta LIMIT 1").fetchone()
        traj_id = meta_row[0] if meta_row else None
        row = con.execute("SELECT data FROM trajectory_metadata_blob LIMIT 1").fetchone()
        con.close()
    if row and row[0]:
        proj, uris, mode = parse_metadata_blob(row[0])
        return steps, proj, uris, mode, traj_id
    return steps, None, [], None, traj_id


def count_steps_readonly(db_path: Path) -> Optional[int]:
    if not db_path.exists():
        return None
    try:
        with tempfile.TemporaryDirectory(prefix="agy_cnt_") as tmp:
            snap = Path(tmp) / "conv.db"
            shutil.copy2(db_path, snap)
            wal = Path(str(db_path) + "-wal")
            if wal.exists():
                shutil.copy2(wal, Path(str(snap) + "-wal"))
            con = sqlite3.connect(str(snap))
            con.execute("PRAGMA query_only = ON")
            n = con.execute("SELECT COUNT(*) FROM steps").fetchone()[0]
            con.close()
            return int(n)
    except Exception:
        return None


def sync_brain_incremental(src_brain: Path, dst_brain: Path) -> int:
    """Incrementally copy new or updated files from CLI brain dir into App brain dir."""
    if not src_brain.exists():
        return 0
    copied = 0
    for root, dirs, files in os.walk(src_brain):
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
                    if dst.st_size == sst.st_size and dst.st_mtime_ns >= sst.st_mtime_ns:
                        continue
                shutil.copy2(sfile, dfile)
                copied += 1
            except OSError:
                continue
    return copied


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
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            if 200 <= resp.status < 300:
                try:
                    return True, json.loads(body) if body.strip() else {}, "ok"
                except json.JSONDecodeError:
                    return True, {}, "ok"
            return False, None, f"http_{resp.status}"
    except urllib.error.HTTPError as e:
        return False, None, f"http_{e.code}"
    except Exception as e:
        return False, None, f"err:{type(e).__name__}"


def fetch_preserved_annotations(app_uuid: str) -> Dict[str, Any]:
    """Read user-editable annotations from an existing App conversation before Hot-Replace."""
    ok, data, _ = call_conversation_rpc("GetConversation", {"conversationId": app_uuid})
    if not ok or not isinstance(data, dict):
        return {}
    ann = data.get("annotations")
    if not isinstance(ann, dict):
        return {}
    keep: Dict[str, Any] = {}
    for key in ("title", "archived", "pinned", "starred", "tags", "conversationGroupId"):
        if key in ann and ann[key] not in (None, "", []):
            keep[key] = ann[key]
    return keep


def hot_reload_conversation(
    app_uuid: str,
    title: Optional[str],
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
) -> Tuple[str, str, Optional[str], int]:
    """Write or atomically update cloned conversation in App dir.

    Returns (app_uuid, trajectory_id, effective_title, app_db_mtime_ns).
    """
    app_uuid = existing_app_uuid or str(uuid.uuid4())
    traj_id = existing_traj_id or str(uuid.uuid4())

    app_convs = app_dir / "conversations"
    app_convs.mkdir(parents=True, exist_ok=True)
    tmp_db = app_convs / f".{app_uuid}.{os.getpid()}.db.tmp"
    final_db = app_convs / f"{app_uuid}.db"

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
                row[1], replacements, insert_missing=bool(target_project_id)
            )
            con.execute(
                "UPDATE trajectory_metadata_blob SET data = ? WHERE id = ?",
                (new_blob, row[0]),
            )
        con.commit()
    finally:
        con.close()

    for suffix in ("-wal", "-shm"):
        aux = Path(str(tmp_db) + suffix)
        if aux.exists():
            aux.unlink()
    tmp_db.replace(final_db)
    app_mtime_ns = final_db.stat().st_mtime_ns

    if copy_brain:
        sync_brain_incremental(cli_dir / "brain" / old_uuid, app_dir / "brain" / app_uuid)

    src_ann = cli_dir / "annotations" / f"{old_uuid}.pbtxt"
    app_ann_dir = app_dir / "annotations"
    app_ann_dir.mkdir(parents=True, exist_ok=True)
    dst_ann = app_ann_dir / f"{app_uuid}.pbtxt"
    effective_title = compose_title(src_ann, title_hint, uris, auto_title)

    # Preserve existing App annotation if user already renamed it inside App
    existing_app_title = read_title_from_pbtxt(dst_ann)
    if existing_app_title:
        effective_title = existing_app_title
    elif effective_title:
        escaped = escape_pbtxt_string(effective_title)
        dst_ann.write_text(f'title:"{escaped}"\n', encoding="utf-8")
    elif src_ann.exists() and not dst_ann.exists():
        shutil.copy2(src_ann, dst_ann)

    return app_uuid, traj_id, effective_title, app_mtime_ns


def load_import_map(map_path: Path) -> Dict[str, dict]:
    if not map_path.exists():
        return {}
    try:
        return json.loads(map_path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_import_map(map_path: Path, import_map: Dict[str, dict]) -> None:
    map_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_map = map_path.with_suffix(".json.tmp")
    tmp_map.write_text(json.dumps(import_map, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp_map.replace(map_path)


def run_sync_pass(
    *,
    gemini_dir: Path,
    do_apply: bool,
    wanted_ids: Optional[Set[str]],
    min_steps: int,
    limit: int,
    keep_project: bool,
    copy_brain: bool,
    auto_title: bool,
    include_active: bool,
    reimport_deleted: bool,
    hot_reload: bool,
    quiet_noop: bool = False,
    pending_hot_reload: Optional[Dict[str, Optional[str]]] = None,
) -> Dict[str, int]:
    app_dir = gemini_dir / "antigravity"
    cli_dir = gemini_dir / "antigravity-cli"
    cli_convs = cli_dir / "conversations"
    map_path = app_dir / "cli_import_map.json"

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
        "errors": 0,
    }

    if not cli_convs.exists():
        return stats

    import_map = load_import_map(map_path)
    map_dirty = False

    # Retry any pending hot-reloads from previous ticks (e.g. App LS still warming up)
    if do_apply and hot_reload and pending_hot_reload:
        for aid in list(pending_hot_reload.keys()):
            ok, _ = hot_reload_conversation(aid, pending_hot_reload[aid])
            if ok:
                stats["hot_reloaded"] += 1
                del pending_hot_reload[aid]

    # Fast scandir pass (stat-only) to find candidates without touching SQLite for unchanged rows
    db_entries: List[Tuple[Path, int, int]] = []
    with os.scandir(cli_convs) as it:
        for ent in it:
            if ent.is_file() and ent.name.endswith(".db"):
                try:
                    st = ent.stat()
                    db_entries.append((Path(ent.path), st.st_mtime_ns, st.st_size))
                except OSError:
                    continue
    db_entries.sort(key=lambda x: x[1], reverse=True)

    projects: Optional[List[Tuple[str, str, str]]] = None
    previews: Optional[Dict[str, Tuple[str, str]]] = None

    def ensure_lookups() -> Tuple[List[Tuple[str, str, str]], Dict[str, Tuple[str, str]]]:
        nonlocal projects, previews
        if projects is None:
            projects = [] if keep_project else load_app_projects(gemini_dir / "config/projects")
        if previews is None:
            previews = load_cli_previews(cli_dir / "conversation_summaries.db")
        return projects, previews

    processed = 0
    for db_path, src_mtime_ns, src_size in db_entries:
        old_uuid = db_path.stem
        if wanted_ids is not None and old_uuid not in wanted_ids:
            continue

        existing = import_map.get(old_uuid)
        is_update = False

        if existing:
            app_uuid = existing.get("app_uuid", "")
            app_db = app_dir / "conversations" / f"{app_uuid}.db"

            # Respect user deleting the synced clone inside the App
            if app_uuid and not app_db.exists():
                if not reimport_deleted:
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

        # Check CLI active lock / WAL before touching SQLite
        has_wal = Path(str(db_path) + "-wal").exists()
        if not include_active and (has_wal or is_conversation_locked(cli_dir / "presence", old_uuid)):
            stats["skipped_active"] += 1
            continue

        try:
            steps, orig_proj, uris, mode, _ = inspect_conv_db(db_path)
        except Exception as e:
            stats["errors"] += 1
            print(f"[WARN] Failed reading {old_uuid[:8]}..: {e}", flush=True)
            continue

        if steps < min_steps:
            stats["skipped_min_steps"] += 1
            continue

        if is_update and existing:
            prev_steps = int(existing.get("steps") or 0)
            # Backfill stat metadata for legacy v1 map entries without re-cloning if steps didn't grow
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
            app_steps = count_steps_readonly(app_db)
            if app_steps is not None and app_steps > prev_steps:
                stats["skipped_diverged"] += 1
                continue

        proj_list, preview_map = ensure_lookups()

        target_proj = orig_proj
        matched_label = orig_proj or "(none)"
        if is_update and existing and existing.get("target_project_id"):
            target_proj = existing["target_project_id"]
            matched_label = f"kept:{target_proj[:8]}.."
        elif not keep_project and orig_proj in (None, "", "default-cli-project"):
            matched = match_project_for_uris(uris, proj_list)
            if matched:
                target_proj = matched[0]
                matched_label = f"mapped:{matched[0][:8]}.."
                stats["remapped"] += 1

        title, preview = preview_map.get(old_uuid, ("", ""))
        title_hint = title or preview

        if do_apply:
            # When live hot-reload is active, perform atomic Hot-Replace so the running
            # App immediately loads updated steps while preserving user annotations:
            #   1) read & preserve App annotations (title/pinned/starred/archived/group)
            #   2) clone latest CLI DB to a fresh App UUID
            #   3) hot-load fresh UUID via UpdateConversation
            #   4) DeleteConversation(old_app_uuid) to cleanly swap out stale snapshot
            use_hot_replace = bool(is_update and existing and hot_reload and has_inherited_ls_env())
            old_app_uuid = existing["app_uuid"] if (is_update and existing) else None
            preserved_ann = fetch_preserved_annotations(old_app_uuid) if (use_hot_replace and old_app_uuid) else {}

            try:
                app_uuid, traj_id, eff_title, app_mtime_ns = clone_or_update_conversation(
                    old_uuid,
                    db_path,
                    app_dir,
                    cli_dir,
                    target_proj if target_proj != orig_proj else None,
                    existing_app_uuid=None if use_hot_replace else old_app_uuid,
                    existing_traj_id=None if use_hot_replace else (existing.get("trajectory_id") if (is_update and existing) else None),
                    copy_brain=copy_brain,
                    auto_title=auto_title,
                    title_hint=title_hint,
                    uris=uris,
                )
            except Exception as e:
                stats["errors"] += 1
                print(f"[WARN] Failed syncing {old_uuid[:8]}..: {e}", flush=True)
                continue

            if preserved_ann.get("title"):
                eff_title = preserved_ann["title"]
                dst_ann = app_dir / "annotations" / f"{app_uuid}.pbtxt"
                dst_ann.write_text(f'title:"{escape_pbtxt_string(eff_title)}"\n', encoding="utf-8")

            hr_note = ""
            hot_replace_ok = False
            if hot_reload:
                ok, reason = hot_reload_conversation(app_uuid, eff_title, preserved_ann or None)
                if ok:
                    stats["hot_reloaded"] += 1
                    hot_replace_ok = use_hot_replace
                    hr_note = " | hot_replace=ok" if use_hot_replace else " | hot_reload=ok"
                else:
                    hr_note = f" | hot_reload={reason}"
                    if pending_hot_reload is not None and reason != "no_inherited_ls_env":
                        pending_hot_reload[app_uuid] = eff_title

            # Only remove stale old App UUID after the replacement successfully hot-loaded
            if hot_replace_ok and old_app_uuid and old_app_uuid != app_uuid:
                del_ok, del_reason = delete_app_conversation(old_app_uuid)
                if not del_ok:
                    hr_note += f" (cleanup_old={del_reason})"
                old_brain = app_dir / "brain" / old_app_uuid
                if old_brain.exists():
                    shutil.rmtree(old_brain, ignore_errors=True)

            now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
            import_map[old_uuid] = {
                "app_uuid": app_uuid,
                "trajectory_id": traj_id,
                "steps": steps,
                "source_mtime_ns": src_mtime_ns,
                "source_size": src_size,
                "app_mtime_ns": app_mtime_ns,
                "orig_project_id": orig_proj,
                "target_project_id": target_proj,
                "title": eff_title or "",
                "imported_at": (existing or {}).get("imported_at", now_iso),
                "updated_at": now_iso,
            }
            # Persist incrementally after each conversation so interruptions never cause duplicates
            save_import_map(map_path, import_map)
            map_dirty = False

            verb = "HOT-REPLACED" if hot_replace_ok else ("UPDATED" if is_update else "CLONED")
            stats["updated" if is_update else "created"] += 1
            print(
                f"[{verb}] {old_uuid[:8]}.. -> {app_uuid[:8]}.. | steps={steps} | "
                f"proj={matched_label}{hr_note}",
                flush=True,
            )
        else:
            verb = "WOULD UPDATE" if is_update else "WOULD CLONE"
            stats["updated" if is_update else "created"] += 1
            print(
                f"[{verb}] {old_uuid[:8]}.. | steps={steps} | mode={mode} | "
                f"proj={matched_label} | has_ann={(cli_dir / 'annotations' / f'{old_uuid}.pbtxt').exists()}",
                flush=True,
            )

        processed += 1
        if limit and processed >= limit:
            break

    if do_apply and map_dirty:
        save_import_map(map_path, import_map)

    if not quiet_noop or stats["created"] or stats["updated"] or stats["hot_reloaded"] or stats["errors"]:
        mode_label = "APPLY" if do_apply else "DRY-RUN"
        print(
            f"Summary ({mode_label}): created={stats['created']}, updated={stats['updated']}, "
            f"remapped={stats['remapped']}, hot_reloaded={stats['hot_reloaded']}, "
            f"unchanged={stats['skipped_unchanged']}, active={stats['skipped_active']}, "
            f"min_steps={stats['skipped_min_steps']}, deleted={stats['skipped_deleted']}, "
            f"diverged={stats['skipped_diverged']}, errors={stats['errors']}",
            flush=True,
        )
    return stats


def main() -> int:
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
    parser.add_argument(
        "--interval",
        type=float,
        default=3.0,
        help="Poll interval in seconds for --watch mode (default: 3.0)",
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
        default=1,
        help="Skip conversations with fewer than N steps (default: 1)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Maximum number of conversations to process per pass (0 = no limit)",
    )
    parser.add_argument(
        "--keep-project",
        action="store_true",
        help="Keep original project_id instead of mapping default-cli-project to matching App project",
    )
    parser.add_argument(
        "--copy-brain",
        action="store_true",
        help="Incrementally copy brain/<old_uuid> to antigravity/brain/<app_uuid>",
    )
    parser.add_argument(
        "--auto-title",
        action="store_true",
        help="Generate annotations/<app_uuid>.pbtxt with folder + preview when CLI has no title",
    )
    parser.add_argument(
        "--hot-reload",
        action="store_true",
        help="Call inherited local ConversationService/UpdateConversation for instant sidebar reload",
    )
    parser.add_argument(
        "--include-active",
        action="store_true",
        help="Allow cloning conversations that currently hold a presence lock or -wal file",
    )
    parser.add_argument(
        "--reimport-deleted",
        action="store_true",
        help="Re-import conversations whose cloned App .db was deleted by the user",
    )
    args = parser.parse_args()

    wanted = set(args.ids) if args.ids else None

    if args.watch:
        lock = SingleInstanceLock(args.gemini_dir / "antigravity" / "cli_sync_watch.lock")
        if not lock.acquire():
            print("[EXIT] Another cli_to_app_sync --watch instance is already running.", flush=True)
            return 0

        stop_flag = False

        def _handle_stop(signum: int, _frame: Any) -> None:
            nonlocal stop_flag
            stop_flag = True

        signal.signal(signal.SIGINT, _handle_stop)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, _handle_stop)

        has_ls_env = bool(
            os.environ.get("ANTIGRAVITY_LS_ADDRESS")
            and (os.environ.get("ANTIGRAVITY_CSRF_TOKEN") or os.environ.get("ANTIGRAVITY_LS_CSRF_TOKEN"))
        )
        print(
            f"[START] cli_to_app_sync watch daemon | interval={args.interval}s | "
            f"hot_reload={args.hot_reload} (ls_env={has_ls_env}) | "
            f"copy_brain={args.copy_brain} | auto_title={args.auto_title}",
            flush=True,
        )
        pending_hr: Dict[str, Optional[str]] = {}
        first_pass = True
        try:
            while not stop_flag:
                run_sync_pass(
                    gemini_dir=args.gemini_dir,
                    do_apply=True,
                    wanted_ids=wanted,
                    min_steps=args.min_steps,
                    limit=args.limit,
                    keep_project=args.keep_project,
                    copy_brain=args.copy_brain,
                    auto_title=args.auto_title,
                    include_active=args.include_active,
                    reimport_deleted=args.reimport_deleted,
                    hot_reload=args.hot_reload,
                    quiet_noop=not first_pass,
                    pending_hot_reload=pending_hr,
                )
                first_pass = False
                # Responsive sleep in 0.5s slices
                deadline = time.monotonic() + max(0.5, args.interval)
                while not stop_flag and time.monotonic() < deadline:
                    time.sleep(min(0.5, max(0.05, deadline - time.monotonic())))
        finally:
            lock.release()
            print("[STOP] cli_to_app_sync watch daemon stopped cleanly.", flush=True)
        return 0

    do_apply = bool(args.apply) and not bool(args.dry_run)
    if do_apply and not args.hot_reload and is_desktop_app_running():
        print(
            "[NOTE] Antigravity.exe is running. Pass --hot-reload (when LS env is inherited) "
            "or restart Antigravity App so newly cloned conversations appear in the sidebar and search."
        )

    run_sync_pass(
        gemini_dir=args.gemini_dir,
        do_apply=do_apply,
        wanted_ids=wanted,
        min_steps=args.min_steps,
        limit=args.limit,
        keep_project=args.keep_project,
        copy_brain=args.copy_brain,
        auto_title=args.auto_title,
        include_active=args.include_active,
        reimport_deleted=args.reimport_deleted,
        hot_reload=args.hot_reload,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
