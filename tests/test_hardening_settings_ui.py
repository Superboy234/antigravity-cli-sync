#!/usr/bin/env python3
"""Hardening regression tests for scripts/settings_ui.py.

Covers bounded file I/O, cross-process locking, the action-request queue protocol,
HTTP request-body limits and bounded concurrency. Everything runs against temp
directories and loopback servers bound to port 0; all fixtures are synthetic.
"""

from __future__ import annotations

import functools
import http.client
import io
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
UI_DIR = REPO_ROOT / "ui"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import settings_modal_bridge  # noqa: E402
import settings_ui  # noqa: E402


def _http_request(
    port: int,
    method: str,
    path: str,
    *,
    body: Optional[bytes] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 15.0,
) -> Tuple[int, Dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(method, path, body=body, headers=dict(headers or {}))
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, data
    finally:
        conn.close()


class _IsolatedStoreCase(unittest.TestCase):
    """Creates an isolated fake ~/.gemini tree and a SettingsStore bound to it."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agy_ui_hard_")
        self.addCleanup(self._tmp.cleanup)
        self.gemini_dir = Path(self._tmp.name) / ".gemini"
        self.app_dir = self.gemini_dir / "antigravity"
        self.app_dir.mkdir(parents=True)
        self.store = settings_ui.SettingsStore(
            self.gemini_dir,
            self.app_dir,
            allow_cli_fallback=False,
            sidecar_wait_seconds=0.3,
            sidecar_exec_wait_seconds=1.0,
        )


class _IsolatedServerCase(unittest.TestCase):
    """Starts an isolated loopback Settings UI server on an ephemeral port."""

    def _start_server(self, **kwargs: Any) -> "settings_ui.SettingsUIServer":
        tmp = tempfile.TemporaryDirectory(prefix="agy_ui_hard_srv_")
        self.addCleanup(tmp.cleanup)
        gemini_dir = Path(tmp.name) / ".gemini"
        (gemini_dir / "antigravity").mkdir(parents=True)
        opts: Dict[str, Any] = {
            "gemini_dir": gemini_dir,
            "ui_dir": UI_DIR,
            "port": 0,
            "allow_cli_fallback": False,
            "sidecar_wait_seconds": 0.3,
            "sidecar_exec_wait_seconds": 1.0,
        }
        opts.update(kwargs)
        server = settings_ui.create_server(**opts)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()

        def _stop() -> None:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        self.addCleanup(_stop)
        return server


class BoundedFileReadTests(_IsolatedStoreCase):
    """Files the UI reads are size-capped so a huge or corrupt file cannot exhaust memory."""

    def test_oversized_config_reports_safety_limit_instead_of_being_parsed(self) -> None:
        cfg_path = self.store.config_path
        # A syntactically valid but absurdly padded config: parsing it would mean loading it whole.
        cfg_path.write_bytes(b"{" + b" " * (4 * 1024 * 1024 + 128) + b"}")
        cfg, exists, err = settings_ui.load_config_safe(cfg_path)
        self.assertTrue(exists)
        self.assertIsNotNone(err)
        self.assertIn("safety limit", str(err))
        self.assertEqual(cfg, settings_ui.default_config())

        # The same guard must surface through the store payload the UI renders.
        payload = self.store.get_config_payload()
        self.assertIn("safety limit", str(payload["parse_error"]))

    def test_oversized_status_and_import_map_are_ignored_without_loading_them(self) -> None:
        big_status = {"pid": 1, "last_action": {"request_id": "req-big", "status": "ok"}, "pad": "x" * 4096}
        self.store.status_path.write_text(json.dumps(big_status), encoding="utf-8")
        big_map = {
            f"{i:08d}-aaaa-aaaa-aaaa-aaaaaaaaaaaa": {"app_uuid": f"{i:08d}-bbbb-bbbb-bbbb-bbbbbbbbbbbb"}
            for i in range(64)
        }
        self.store.import_map_path.write_text(json.dumps(big_map), encoding="utf-8")

        with mock.patch.object(settings_ui, "MAX_STATUS_FILE_BYTES", 2048, create=True), mock.patch.object(
            settings_ui, "MAX_IMPORT_MAP_BYTES", 2048, create=True
        ):
            status = self.store.read_status()
            self.assertIn("safety limit", str(status["raw"].get("status_read_error")))
            self.assertIsNone(self.store._find_completed_action("req-big"))
            self.assertEqual(self.store._read_import_map(), {})

        # With the real limits the very same files are read normally.
        self.assertEqual(self.store.read_status()["raw"].get("pid"), 1)
        self.assertEqual(self.store._find_completed_action("req-big"), big_status["last_action"])
        self.assertEqual(len(self.store._read_import_map()), 64)

    def test_oversized_pbtxt_and_project_files_are_skipped(self) -> None:
        ann = self.app_dir / "ann.pbtxt"
        ann.write_text('title:"kept small"\narchived:true\n', encoding="utf-8")
        huge_ann = self.app_dir / "huge.pbtxt"
        huge_ann.write_text('title:"' + "t" * 2048 + '"\narchived:true\n', encoding="utf-8")

        projects_dir = self.gemini_dir / "config" / "projects"
        projects_dir.mkdir(parents=True)
        (projects_dir / "small.json").write_text(json.dumps({"id": "small", "name": "Small"}), encoding="utf-8")
        (projects_dir / "huge.json").write_text(
            json.dumps({"id": "huge", "name": "Huge", "pad": "p" * 2048}), encoding="utf-8"
        )

        with mock.patch.object(settings_ui, "MAX_PBTXT_FILE_BYTES", 512, create=True), mock.patch.object(
            settings_ui, "MAX_PROJECT_FILE_BYTES", 512, create=True
        ):
            self.assertEqual(settings_ui.parse_annotation_pbtxt(ann)["title"], "kept small")
            skipped = settings_ui.parse_annotation_pbtxt(huge_ann)
            self.assertEqual(skipped["title"], "")
            self.assertFalse(skipped["archived"])
            self.assertEqual([p["id"] for p in settings_ui.load_projects_list(self.gemini_dir)], ["small"])

        self.assertEqual(
            sorted(p["id"] for p in settings_ui.load_projects_list(self.gemini_dir)), ["huge", "small"]
        )

    def test_crlf_pbtxt_written_by_older_windows_builds_parses_like_lf(self) -> None:
        # Older plugin builds rewrote annotations through text mode on Windows, i.e. with CRLF.
        lf_text = (
            'title:"hello \\"archived:true\\" \\346\\270\\254\\350\\251\\246"\n'
            'tags:"cli-sync"\n'
            'tags:"custom"\n'
            "archived:true\n"
            "marked_as_unread:false\n"
            "last_user_view_time:{\n"
            "  seconds:1730000000\n"
            "  nanos:0\n"
            "}\n"
            "inbox_resolved_at:{seconds:1730000123 nanos:5}\n"
        )
        lf_path = self.app_dir / "lf.pbtxt"
        crlf_path = self.app_dir / "crlf.pbtxt"
        lf_path.write_bytes(lf_text.encode("utf-8"))
        crlf_path.write_bytes(lf_text.replace("\n", "\r\n").encode("utf-8"))
        self.assertIn(b"\r\n", crlf_path.read_bytes())

        lf_meta = settings_ui.parse_annotation_pbtxt(lf_path)
        crlf_meta = settings_ui.parse_annotation_pbtxt(crlf_path)
        self.assertEqual(crlf_meta, lf_meta)
        self.assertEqual(
            lf_meta,
            {
                "title": 'hello "archived:true" 測試',
                "archived": True,
                "marked_as_unread": False,
                "tags": ["cli-sync", "custom"],
                "last_user_view_time": 1730000000,
                "inbox_resolved_at": 1730000123,
            },
        )

    def test_bounded_reader_retries_transient_sharing_violations(self) -> None:
        target = self.app_dir / "swap.json"
        target.write_bytes(b'{"ok": true}')
        real_open = open
        calls = {"n": 0}

        def _flaky_open(path: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
            if Path(path) == target:
                calls["n"] += 1
                if calls["n"] <= 2:
                    raise PermissionError(13, "simulated sharing violation during os.replace")
            return real_open(path, mode, *args, **kwargs)

        with mock.patch.object(settings_ui, "open", _flaky_open, create=True), mock.patch.object(
            settings_ui.time, "sleep", lambda _s: None
        ):
            self.assertEqual(settings_ui._read_bytes_bounded(target, max_bytes=1024), b'{"ok": true}')
            self.assertEqual(calls["n"], 3)

        def _always_denied(path: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
            raise PermissionError(13, "still locked")

        with mock.patch.object(settings_ui, "open", _always_denied, create=True), mock.patch.object(
            settings_ui.time, "sleep", lambda _s: None
        ):
            with self.assertRaises(PermissionError):
                settings_ui._read_bytes_bounded(target, max_bytes=1024)

        with self.assertRaises(ValueError):
            settings_ui._read_bytes_bounded(target, max_bytes=4)


class BoundedStaticAssetTests(_IsolatedServerCase):
    def test_oversized_static_assets_fail_closed_with_500(self) -> None:
        server = self._start_server()
        port = server.bound_port
        for asset in ("/", "/app.js", "/styles.css", "/preload.js"):
            status, _, _ = _http_request(port, "GET", asset)
            self.assertEqual(status, 200, f"GET {asset} should work with the real limit")

        with mock.patch.object(settings_ui, "MAX_STATIC_ASSET_BYTES", 64, create=True):
            for asset in ("/", "/app.js", "/styles.css", "/preload.js"):
                status, headers, body = _http_request(port, "GET", asset)
                self.assertEqual(status, 500, f"GET {asset} must fail closed when the asset exceeds the cap")
                self.assertIn("application/json", headers.get("content-type", ""))
                self.assertIn("error", json.loads(body.decode("utf-8")))


@unittest.skipUnless(os.name == "nt", "Win32 ctypes prototypes only exist on Windows")
class Win32CtypesSignatureTests(unittest.TestCase):
    """kernel32 calls must declare argtypes/restype so 64-bit HANDLE values survive the FFI."""

    def test_kernel32_prototypes_are_declared_once_for_all_callers(self) -> None:
        import ctypes
        from ctypes import wintypes

        k32 = settings_ui._get_win32_kernel32()
        self.assertIs(k32.OpenProcess.restype, wintypes.HANDLE)
        self.assertEqual(list(k32.OpenProcess.argtypes), [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD])
        self.assertIs(k32.CreateFileW.restype, wintypes.HANDLE)
        self.assertEqual(len(k32.CreateFileW.argtypes), 7)
        self.assertIs(k32.GetExitCodeProcess.argtypes[0], wintypes.HANDLE)
        self.assertIs(k32.LockFileEx.argtypes[0], wintypes.HANDLE)
        self.assertEqual(len(k32.LockFileEx.argtypes), 6)
        self.assertIs(k32.UnlockFileEx.argtypes[0], wintypes.HANDLE)
        self.assertEqual(list(k32.CloseHandle.argtypes), [wintypes.HANDLE])

        # A handle value that does not fit in a C int used to raise ctypes.ArgumentError
        # ("int too long to convert") because untyped calls marshal Python ints as 32-bit.
        wide_handle = 0x1_0000_1234
        exit_code = wintypes.DWORD()
        self.assertEqual(k32.GetExitCodeProcess(wide_handle, ctypes.byref(exit_code)), 0)

    def test_pid_and_lock_probes_still_work_through_typed_prototypes(self) -> None:
        self.assertTrue(settings_ui.is_pid_alive(os.getpid()))
        self.assertFalse(settings_ui.is_pid_alive(0))
        self.assertFalse(settings_ui.is_pid_alive(True))
        self.assertFalse(settings_ui.is_pid_alive("123"))

        # Keep the Popen handle open so the exited child's PID cannot be recycled before the probe.
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        try:
            child.wait(timeout=30)
            self.assertFalse(settings_ui.is_pid_alive(child.pid))
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)

        with tempfile.TemporaryDirectory(prefix="agy_ui_lockprobe_") as td:
            lock_path = Path(td) / "probe.lock"
            self.assertFalse(settings_ui.is_lock_held(lock_path))
            lock_path.write_bytes(b"")
            self.assertFalse(settings_ui.is_lock_held(lock_path))

            # A byte-range lock taken through a different handle must be reported as held.
            import msvcrt

            with open(lock_path, "r+b") as holder:
                msvcrt.locking(holder.fileno(), msvcrt.LK_NBLCK, 1)
                try:
                    self.assertTrue(settings_ui.is_lock_held(lock_path))
                finally:
                    holder.seek(0)
                    msvcrt.locking(holder.fileno(), msvcrt.LK_UNLCK, 1)
            self.assertFalse(settings_ui.is_lock_held(lock_path))

    def test_probes_route_through_the_shared_typed_kernel32_helper(self) -> None:
        real_helper = settings_ui._get_win32_kernel32
        calls = []

        def _spy() -> Any:
            calls.append(1)
            return real_helper()

        with tempfile.TemporaryDirectory(prefix="agy_ui_lockprobe_") as td:
            lock_path = Path(td) / "probe.lock"
            lock_path.write_bytes(b"")
            with mock.patch.object(settings_ui, "_get_win32_kernel32", _spy):
                self.assertTrue(settings_ui.is_pid_alive(os.getpid()))
                self.assertEqual(len(calls), 1, "is_pid_alive must use the typed kernel32 prototypes")
                self.assertFalse(settings_ui.is_lock_held(lock_path))
                self.assertEqual(len(calls), 2, "is_lock_held must use the typed kernel32 prototypes")


_LOCK_HOLDER_CHILD = r"""
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
import settings_ui

lock = settings_ui.CrossProcessFileLock(Path(sys.argv[2]), wait_seconds=60.0)
for line in sys.stdin:
    command = line.strip()
    if command == "acquire":
        print("locked" if lock.acquire() else "timeout", flush=True)
    elif command == "release":
        lock.release()
        print("released", flush=True)
"""


def _short_file_lock(wait_seconds: float = 0.25) -> Any:
    """CrossProcessFileLock factory with a short wait, so contention tests stay fast."""
    return functools.partial(settings_ui.CrossProcessFileLock, wait_seconds=wait_seconds)


class CrossProcessFileLockTests(unittest.TestCase):
    """The OS-level lock that serialises writers of the shared JSON files across processes."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agy_ui_lock_")
        self.addCleanup(self._tmp.cleanup)
        # Parent directory intentionally missing: the lock must create it on demand.
        self.lock_path = Path(self._tmp.name) / "antigravity" / ".unit.lock"

    def _spawn_holder(self) -> "subprocess.Popen[str]":
        proc = subprocess.Popen(
            [sys.executable, "-c", _LOCK_HOLDER_CHILD, str(SCRIPTS_DIR), str(self.lock_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        def _reap() -> None:
            if proc.poll() is None:
                proc.kill()
            try:
                proc.communicate(timeout=60)
            except Exception:
                pass

        self.addCleanup(_reap)
        return proc

    def _ask(self, proc: "subprocess.Popen[str]", command: str, timeout: float = 120.0) -> str:
        """Send one command to the holder child and return its one-line answer (never blocks forever)."""
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(command + "\n")
        proc.stdin.flush()
        box: Dict[str, str] = {}

        def _reader() -> None:
            box["line"] = proc.stdout.readline()  # type: ignore[union-attr]

        t = threading.Thread(target=_reader, daemon=True)
        t.start()
        t.join(timeout=timeout)
        if t.is_alive():
            self.fail(f"lock holder child did not answer {command!r} in time")
        return box.get("line", "").strip()

    def test_second_acquirer_is_excluded_until_release(self) -> None:
        first = settings_ui.CrossProcessFileLock(self.lock_path, wait_seconds=0)
        second = settings_ui.CrossProcessFileLock(self.lock_path, wait_seconds=0)
        self.assertTrue(first.acquire())
        self.assertTrue(self.lock_path.exists())
        try:
            self.assertFalse(second.acquire())
            with self.assertRaises(TimeoutError):
                with settings_ui.CrossProcessFileLock(self.lock_path, wait_seconds=0.2):
                    self.fail("entered the lock while another holder still owned it")
        finally:
            first.release()
        first.release()  # releasing twice is harmless

        with settings_ui.CrossProcessFileLock(self.lock_path, wait_seconds=0):
            self.assertFalse(second.acquire())
        self.assertTrue(second.acquire())
        second.release()

    def test_waiter_gets_the_lock_as_soon_as_the_holder_releases(self) -> None:
        holder = settings_ui.CrossProcessFileLock(self.lock_path, wait_seconds=0)
        self.assertTrue(holder.acquire())
        releaser = threading.Timer(0.3, holder.release)
        releaser.start()
        started = time.monotonic()
        try:
            with settings_ui.CrossProcessFileLock(self.lock_path, wait_seconds=30.0):
                waited = time.monotonic() - started
        finally:
            releaser.join(timeout=10)
        self.assertGreaterEqual(waited, 0.2)

    def test_lock_excludes_other_processes_and_dies_with_its_holder(self) -> None:
        proc = self._spawn_holder()
        self.assertEqual(self._ask(proc, "acquire"), "locked")
        self.assertFalse(settings_ui.CrossProcessFileLock(self.lock_path, wait_seconds=0).acquire())
        with self.assertRaises(TimeoutError):
            with settings_ui.CrossProcessFileLock(self.lock_path, wait_seconds=0.3):
                self.fail("entered the lock while another process still owned it")

        # Released by its holder: we can take it, and while we hold it the other process cannot.
        self.assertEqual(self._ask(proc, "release"), "released")
        mine = settings_ui.CrossProcessFileLock(self.lock_path, wait_seconds=60.0)
        self.assertTrue(mine.acquire())
        mine.release()

        # Unlike an "exists on disk" lock file, a holder that dies must never leave a stale lock behind.
        self.assertEqual(self._ask(proc, "acquire"), "locked")
        self.assertFalse(settings_ui.CrossProcessFileLock(self.lock_path, wait_seconds=0).acquire())
        proc.kill()
        proc.wait(timeout=60)
        self.assertTrue(mine.acquire(), "the OS did not drop the lock of a dead holder")
        mine.release()


class ConfigSaveLockingTests(_IsolatedStoreCase):
    """Config writes are serialised across processes and tolerate transient sharing violations."""

    def test_save_and_reset_refuse_to_write_without_the_cross_process_lock(self) -> None:
        holder = settings_ui.CrossProcessFileLock(self.app_dir / ".cli_sync_config.json.lock", wait_seconds=0)
        self.assertTrue(holder.acquire())
        try:
            with mock.patch.object(settings_ui, "CrossProcessFileLock", _short_file_lock()):
                with self.assertRaises(TimeoutError):
                    self.store.save_config(settings_ui.default_config())
                with self.assertRaises(TimeoutError):
                    self.store.reset_config()
            self.assertFalse(self.store.config_path.exists(), "nothing may be written without the lock")
        finally:
            holder.release()

        cfg = settings_ui.default_config()
        cfg["auto_mark_read"] = True
        saved, errors = self.store.save_config(cfg)
        self.assertEqual(errors, [])
        self.assertIsNotNone(saved)
        self.assertTrue(json.loads(self.store.config_path.read_text(encoding="utf-8"))["auto_mark_read"])
        self.assertFalse(self.store.reset_config()["auto_mark_read"])
        self.assertEqual(self.store.config_lock_path, self.app_dir / ".cli_sync_config.json.lock")

    def test_concurrent_saves_and_reads_never_fail_or_leave_temp_files(self) -> None:
        problems: List[str] = []

        def _worker(seed: int) -> None:
            try:
                for i in range(8):
                    cfg = settings_ui.default_config()
                    cfg["auto_mark_read"] = bool((seed + i) % 2)
                    cfg["sort_to_bottom_years"] = 1 + ((seed + i) % 20)
                    saved, errors = self.store.save_config(cfg)
                    if errors or saved is None:
                        problems.append(f"worker {seed}: save rejected {errors}")
                    loaded, exists, err = settings_ui.load_config_safe(self.store.config_path)
                    if not exists or err is not None:
                        problems.append(f"worker {seed}: read failed exists={exists} err={err}")
                    elif loaded.get("schema_version") != 1:
                        problems.append(f"worker {seed}: torn config {loaded!r}")
            except Exception as exc:  # pragma: no cover - only on regression
                problems.append(f"worker {seed}: {exc!r}")

        threads = [threading.Thread(target=_worker, args=(n,)) for n in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=120)
        self.assertFalse(any(t.is_alive() for t in threads), "config writers deadlocked")
        self.assertEqual(problems, [])
        self.assertEqual([p.name for p in self.app_dir.iterdir() if p.name.endswith(".tmp")], [])

    def test_atomic_write_survives_repeated_sharing_violations(self) -> None:
        target = self.app_dir / "retry.json"
        real_replace = os.replace
        calls = {"n": 0}

        def _flaky_replace(src: Any, dst: Any) -> None:
            calls["n"] += 1
            if calls["n"] < 40:
                raise PermissionError(13, "simulated sharing violation")
            real_replace(src, dst)

        with mock.patch.object(settings_ui.os, "replace", _flaky_replace), mock.patch.object(
            settings_ui.time, "sleep", lambda _s: None
        ):
            settings_ui.atomic_write_json(target, {"ok": True})
        self.assertEqual(calls["n"], 40)
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"ok": True})

        def _always_denied(src: Any, dst: Any) -> None:
            raise PermissionError(13, "still locked")

        with mock.patch.object(settings_ui.os, "replace", _always_denied), mock.patch.object(
            settings_ui.time, "sleep", lambda _s: None
        ):
            with self.assertRaises(PermissionError):
                settings_ui.atomic_write_json(target, {"ok": False})
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"ok": True})
        self.assertEqual([p.name for p in self.app_dir.iterdir() if p.name.endswith(".tmp")], [])


class UnusableConfigTests(_IsolatedServerCase):
    """A config file the server cannot use may hold settings worth keeping."""

    BROKEN = b'{"interval": 7, "filters": {"max_imported_total": 40},,}'

    def setUp(self) -> None:
        self.server = self._start_server()
        self.store = self.server.store
        self.config_path = self.store.config_path
        self.good = dict(settings_ui.default_config(), interval=9.0)
        self.writes = (
            ("PUT", "/api/config", json.dumps(self.good).encode("utf-8")),
            ("POST", "/api/config/reset", b"{}"),
        )
        silence = mock.patch.object(sys, "stderr", io.StringIO())
        silence.start()
        self.addCleanup(silence.stop)

    def request(self, method: str, path: str, body: Optional[bytes]) -> Tuple[int, Dict[str, Any]]:
        status, _, data = _http_request(
            self.server.bound_port, method, path, body=body, headers={"X-Sidecar-Token": self.server.auth_token}
        )
        return status, json.loads(data.decode("utf-8"))

    def copies(self) -> List[bytes]:
        return sorted(p.read_bytes() for p in self.config_path.parent.glob("*.unusable-*"))

    def test_save_and_reset_keep_every_unusable_file(self) -> None:
        contents = []
        with mock.patch.object(settings_ui.time, "strftime", return_value="20260101-000000"):  # same second
            for method, path, body in self.writes:
                for broken in (self.BROKEN, b"\xff\xfe not text", b"[]", b'{"interval": "often"}'):
                    contents.append(broken + b" " * len(contents))
                    self.config_path.write_bytes(contents[-1])
                    status, reply = self.request(method, path, body)
                    self.assertEqual((status, reply["ok"]), (200, True), (path, broken))
                    self.assertIsNone(settings_ui.load_config_safe(self.config_path)[2])
                    self.assertEqual(self.copies(), sorted(contents))

    def test_closed_log_does_not_fail_the_save(self) -> None:
        self.config_path.write_bytes(self.BROKEN)
        log = mock.Mock()
        log.write.side_effect = BrokenPipeError("log closed")
        with mock.patch.object(sys, "stderr", log):
            _saved, errors = self.store.save_config(self.good)
        self.assertEqual((errors, self.copies()), ([], [self.BROKEN]))

    def test_usable_or_missing_file_leaves_no_copy(self) -> None:
        for _ in range(2):
            for method, path, body in self.writes:
                self.assertEqual(self.request(method, path, body)[0], 200)
        self.assertEqual(self.copies(), [])

    def test_nothing_is_written_when_the_copy_fails(self) -> None:
        self.config_path.write_bytes(self.BROKEN)
        with mock.patch("shutil.copyfileobj", side_effect=OSError("disk full")):
            for method, path, body in self.writes:
                status, reply = self.request(method, path, body)
                self.assertEqual((status, reply["ok"]), (500, False), path)
                self.assertIn("disk full", reply["error"])
            for method, payload in (("save_config", self.good), ("reset_config", {})):
                status, reply = settings_modal_bridge.handle_bridge_rpc(self.store, method, payload)
                self.assertEqual((status, reply["ok"]), (500, False), method)
        self.assertEqual(self.config_path.read_bytes(), self.BROKEN)
        self.assertEqual(self.copies(), [], "no half copy stays behind")

    def test_failed_write_is_answered_and_changes_nothing(self) -> None:
        settings_ui.atomic_write_json(self.config_path, self.good)
        before = self.config_path.read_bytes()
        with mock.patch.object(settings_ui, "atomic_write_json", side_effect=PermissionError("in use")):
            for method, path, body in self.writes:
                status, reply = self.request(method, path, body)
                self.assertEqual((status, reply["ok"]), (500, False), path)
                self.assertIn("in use", reply["error"])
        self.assertEqual(self.config_path.read_bytes(), before)

    def test_put_without_a_json_object_changes_nothing(self) -> None:
        settings_ui.atomic_write_json(self.config_path, self.good)
        before = self.config_path.read_bytes()
        for body in (None, b"", b" ", b"null", b"[]", b'"x"', b"1", b"{nope"):
            status, reply = self.request("PUT", "/api/config", body)
            self.assertEqual((status, reply["ok"]), (400, False), body)
            self.assertEqual(self.config_path.read_bytes(), before, body)


class ConfigLockHttpTests(_IsolatedServerCase):
    def test_config_writes_answer_503_while_the_config_lock_is_held_elsewhere(self) -> None:
        server = self._start_server()
        port = server.bound_port
        auth = {"X-Sidecar-Token": server.auth_token}
        raw_cfg = json.dumps(settings_ui.default_config()).encode("utf-8")
        app_dir = server.store.app_data_dir

        holder = settings_ui.CrossProcessFileLock(app_dir / ".cli_sync_config.json.lock", wait_seconds=0)
        self.assertTrue(holder.acquire())
        try:
            with mock.patch.object(settings_ui, "CrossProcessFileLock", _short_file_lock()):
                for method, path, body in (("PUT", "/api/config", raw_cfg), ("POST", "/api/config/reset", b"{}")):
                    status, _, data = _http_request(port, method, path, body=body, headers=auth)
                    self.assertEqual(status, 503, f"{method} {path} must report the busy lock as retryable")
                    payload = json.loads(data.decode("utf-8"))
                    self.assertFalse(payload["ok"])
                    self.assertIn("lock", payload["error"].lower())
            self.assertFalse((app_dir / "cli_sync_config.json").exists())
        finally:
            holder.release()

        status, _, _ = _http_request(port, "PUT", "/api/config", body=raw_cfg, headers=auth)
        self.assertEqual(status, 200)
        status, _, _ = _http_request(port, "POST", "/api/config/reset", body=b"{}", headers=auth)
        self.assertEqual(status, 200)


_QUEUE_FILE_RE = re.compile(r"^\d{20}_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.json$")


def _claim_request_file(path: Path) -> Optional[Dict[str, Any]]:
    """Test-side consumer step: claim a request file by rename, then read and delete it."""
    claim = path.with_name(f".{path.name}.claim.test.{uuid.uuid4().hex[:8]}.tmp")
    try:
        os.replace(str(path), str(claim))
    except OSError:
        return None
    try:
        return json.loads(claim.read_text(encoding="utf-8"))
    finally:
        claim.unlink()


def _consume_one_request(app_dir: Path) -> Optional[Dict[str, Any]]:
    """Queue-aware consumer used by the tests: legacy single file first, then the queue in name order."""
    legacy = app_dir / "cli_sync_action_request.json"
    if legacy.exists():
        got = _claim_request_file(legacy)
        if got is not None:
            return got
    queue_dir = app_dir / "cli_sync_action_queue"
    if queue_dir.is_dir():
        for name in sorted(n for n in os.listdir(queue_dir) if n.endswith(".json") and not n.startswith(".")):
            got = _claim_request_file(queue_dir / name)
            if got is not None:
                return got
    return None


def _litter(app_dir: Path) -> List[str]:
    """Temp/claim files that must never survive an action round-trip."""
    return sorted(str(p.relative_to(app_dir)) for p in app_dir.rglob("*.tmp"))


class ActionQueueProtocolTests(_IsolatedStoreCase):
    """UI -> sidecar action requests: legacy single slot first, per-request queue files under contention."""

    def setUp(self) -> None:
        super().setUp()
        self.legacy_path = self.app_dir / "cli_sync_action_request.json"
        self.queue_dir = self.app_dir / "cli_sync_action_queue"
        self.status_path = self.app_dir / "cli_sync_status.json"
        # Round-trip tests use a long pickup window: it ends as soon as the fake sidecar reacts, and it
        # keeps them stable on a loaded machine.
        self.patient_store = settings_ui.SettingsStore(
            self.gemini_dir,
            self.app_dir,
            allow_cli_fallback=False,
            sidecar_wait_seconds=30.0,
            sidecar_exec_wait_seconds=30.0,
        )

    def _queue_names(self) -> List[str]:
        if not self.queue_dir.is_dir():
            return []
        return sorted(n for n in os.listdir(self.queue_dir) if not n.startswith("."))

    def _write_foreign_pending_request(self, request_id: str = "other-ui-1") -> Dict[str, Any]:
        payload = {"request_id": request_id, "action": "sync_now", "params": {"force": True}}
        settings_ui.atomic_write_json(self.legacy_path, payload)
        return payload

    def test_free_slot_uses_the_legacy_single_file_so_older_sidecars_keep_working(self) -> None:
        seen: Dict[str, Any] = {}

        def _old_sidecar() -> None:
            # Mirrors the pre-queue daemon: read + unlink the single file, publish only `last_action`.
            deadline = time.monotonic() + 60.0
            while time.monotonic() < deadline:
                if self.legacy_path.exists():
                    req = json.loads(self.legacy_path.read_text(encoding="utf-8"))
                    self.legacy_path.unlink()
                    seen.update(req)
                    settings_ui.atomic_write_json(
                        self.status_path,
                        {
                            "schema_version": 1,
                            "last_action": {
                                "request_id": req["request_id"],
                                "action": req["action"],
                                "status": "ok",
                                "message": "done",
                                "stats": {"updated": 3},
                            },
                        },
                    )
                    return
                time.sleep(0.01)

        worker = threading.Thread(target=_old_sidecar, daemon=True)
        worker.start()
        code, resp = self.patient_store.dispatch_action({"action": "mark_imported_read"})
        worker.join(timeout=60)
        self.assertEqual(code, 200)
        self.assertTrue(resp["ok"])
        self.assertEqual(resp["via"], "sidecar")
        self.assertEqual(resp["result"]["stats"], {"updated": 3})
        self.assertEqual(seen["request_id"], resp["request_id"])
        self.assertFalse(self.queue_dir.exists(), "the queue directory is only for contended requests")
        self.assertEqual(_litter(self.app_dir), [])

    def test_pending_request_of_another_ui_is_never_overwritten(self) -> None:
        foreign = self._write_foreign_pending_request()
        seen_names: List[str] = []
        stop = threading.Event()

        def _observer() -> None:
            while not stop.is_set():
                for name in self._queue_names():
                    if name not in seen_names:
                        seen_names.append(name)
                time.sleep(0.01)

        watcher = threading.Thread(target=_observer, daemon=True)
        watcher.start()
        try:
            code, resp = self.store.dispatch_action({"action": "mark_imported_read"})
        finally:
            stop.set()
            watcher.join(timeout=10)

        # No sidecar is running and the CLI fallback is disabled: our request times out ...
        self.assertEqual(code, 503)
        self.assertIn("did not pick up", resp["error"])
        # ... but the other UI's pending request must still be exactly where it was.
        self.assertTrue(self.legacy_path.exists(), "a pending request of another UI was destroyed")
        self.assertEqual(json.loads(self.legacy_path.read_text(encoding="utf-8")), foreign)
        # Ours travelled through one uniquely named queue file and was withdrawn again.
        self.assertEqual(len(seen_names), 1, seen_names)
        self.assertRegex(seen_names[0], _QUEUE_FILE_RE)
        self.assertIn(resp["request_id"], seen_names[0])
        self.assertEqual(self._queue_names(), [])
        self.assertEqual(_litter(self.app_dir), [])

    def test_queued_request_is_served_and_its_result_is_found_in_recent_actions(self) -> None:
        foreign = self._write_foreign_pending_request()
        seen: Dict[str, Any] = {}

        def _queue_aware_sidecar() -> None:
            deadline = time.monotonic() + 60.0
            while time.monotonic() < deadline:
                names = self._queue_names()
                if names:
                    req = _claim_request_file(self.queue_dir / names[0])
                    if req is None:
                        continue
                    seen.update(req)
                    ours = {
                        "request_id": req["request_id"],
                        "action": req["action"],
                        "status": "ok",
                        "message": "hidden",
                        "stats": {"updated": 7},
                    }
                    later = {"request_id": "other-ui-2", "action": "sync_now", "status": "ok", "stats": {}}
                    # A later action already replaced `last_action`; ours only survives in the history.
                    settings_ui.atomic_write_json(
                        self.status_path,
                        {"schema_version": 1, "last_action": later, "recent_actions": [ours, later]},
                    )
                    return
                time.sleep(0.01)

        worker = threading.Thread(target=_queue_aware_sidecar, daemon=True)
        worker.start()
        code, resp = self.patient_store.dispatch_action({"action": "hide_imported"})
        worker.join(timeout=60)
        self.assertEqual(code, 200)
        self.assertTrue(resp["ok"])
        self.assertEqual(resp["via"], "sidecar")
        self.assertEqual(resp["result"]["stats"], {"updated": 7})
        self.assertEqual(seen["action"], "hide_imported")
        self.assertEqual(seen["request_id"], resp["request_id"])
        self.assertEqual(json.loads(self.legacy_path.read_text(encoding="utf-8")), foreign)
        self.assertEqual(self._queue_names(), [])
        self.assertEqual(_litter(self.app_dir), [])

    def test_many_producers_lose_nothing_and_duplicate_nothing(self) -> None:
        # Four stores on one data directory stand in for four UI processes: they share nothing but the
        # cross-process action lock.
        stores = [self.store] + [
            settings_ui.SettingsStore(self.gemini_dir, self.app_dir, allow_cli_fallback=False) for _ in range(3)
        ]
        per_store = 6
        sent: List[str] = []
        sent_lock = threading.Lock()
        consumed: List[str] = []
        problems: List[str] = []
        producers_done = threading.Event()

        def _producer(idx: int, store: Any) -> None:
            try:
                for i in range(per_store):
                    rid = str(uuid.uuid4())
                    with sent_lock:
                        sent.append(rid)
                    target = store._enqueue_action_request(
                        {"request_id": rid, "action": "sync_now", "params": {"n": idx * 100 + i}}
                    )
                    if target != self.legacy_path and target.parent != self.queue_dir:
                        problems.append(f"unexpected request location {target}")
            except Exception as exc:  # pragma: no cover - only on regression
                problems.append(f"producer {idx}: {exc!r}")

        def _consumer() -> None:
            deadline = time.monotonic() + 90.0
            while time.monotonic() < deadline:
                req = _consume_one_request(self.app_dir)
                if req is not None:
                    consumed.append(str(req.get("request_id")))
                    continue
                if producers_done.is_set() and not self.legacy_path.exists() and not self._queue_names():
                    return
                time.sleep(0.003)
            problems.append("consumer timed out")

        consumer = threading.Thread(target=_consumer, daemon=True)
        consumer.start()
        producers = [threading.Thread(target=_producer, args=(i, s)) for i, s in enumerate(stores)]
        for t in producers:
            t.start()
        for t in producers:
            t.join(timeout=120)
        producers_done.set()
        consumer.join(timeout=120)

        self.assertEqual(problems, [])
        self.assertEqual(len(consumed), len(stores) * per_store, "requests were lost or duplicated")
        self.assertEqual(sorted(consumed), sorted(sent))
        self.assertFalse(self.legacy_path.exists())
        self.assertEqual(self._queue_names(), [])
        self.assertEqual(_litter(self.app_dir), [])

    def test_retract_only_withdraws_our_own_single_slot_request(self) -> None:
        # Slot now holds somebody else's request (ours was consumed and the slot reused).
        foreign = self._write_foreign_pending_request("req-B")
        self.assertFalse(self.store._retract_if_same_request(self.legacy_path, "req-A"))
        self.assertEqual(json.loads(self.legacy_path.read_text(encoding="utf-8")), foreign)
        self.assertEqual(self._queue_names(), [])
        self.assertEqual(_litter(self.app_dir), [])

        # Our own unconsumed request is withdrawn.
        self.assertTrue(self.store._retract_if_same_request(self.legacy_path, "req-B"))
        self.assertFalse(self.legacy_path.exists())
        self.assertEqual(_litter(self.app_dir), [])

        # Nothing left to withdraw: a sidecar got there first.
        self.assertFalse(self.store._retract_if_same_request(self.legacy_path, "req-B"))

    def test_retract_requeues_a_foreign_request_when_the_slot_was_refilled_meanwhile(self) -> None:
        foreign = self._write_foreign_pending_request("req-B")
        newcomer = {"request_id": "req-C", "action": "sync_now", "params": {}}
        real_read = settings_ui._read_text_bounded

        def _read_and_refill(path: Path, **kwargs: Any) -> str:
            text = real_read(path, **kwargs)
            if ".retract." in path.name and not self.legacy_path.exists():
                # A producer that predates the action lock grabs the slot while we verify the claim.
                settings_ui.atomic_write_json(self.legacy_path, newcomer)
            return text

        with mock.patch.object(settings_ui, "_read_text_bounded", _read_and_refill):
            self.assertFalse(self.store._retract_if_same_request(self.legacy_path, "req-A"))

        self.assertEqual(json.loads(self.legacy_path.read_text(encoding="utf-8")), newcomer)
        names = self._queue_names()
        self.assertEqual(len(names), 1, names)
        self.assertEqual(json.loads((self.queue_dir / names[0]).read_text(encoding="utf-8")), foreign)
        self.assertEqual(_litter(self.app_dir), [])

    def test_retract_of_a_queued_request(self) -> None:
        self._write_foreign_pending_request()
        target = self.store._enqueue_action_request({"request_id": "req-Q", "action": "sync_now", "params": {}})
        self.assertEqual(target.parent, self.queue_dir)
        self.assertTrue(self.store._retract_if_same_request(target, "req-Q"))
        self.assertFalse(target.exists())
        self.assertFalse(self.store._retract_if_same_request(target, "req-Q"))
        self.assertTrue(self.legacy_path.exists())

    def test_retract_retries_transient_sharing_violations_and_reports_persistent_ones(self) -> None:
        real_replace = os.replace
        real_unlink = Path.unlink

        def _flaky(real: Any, failures: int) -> Any:
            calls = {"n": 0}

            def _op(*args: Any, **kwargs: Any) -> Any:
                calls["n"] += 1
                if calls["n"] <= failures:
                    raise PermissionError(13, "simulated sharing violation")
                return real(*args, **kwargs)

            return _op

        no_sleep = mock.patch.object(settings_ui.time, "sleep", lambda _s: None)

        # Single slot: two violations, then the rename goes through.
        self._write_foreign_pending_request("req-A")
        with mock.patch.object(settings_ui.os, "replace", _flaky(real_replace, 2)), no_sleep:
            self.assertTrue(self.store._retract_if_same_request(self.legacy_path, "req-A"))
        self.assertFalse(self.legacy_path.exists())

        # Single slot: the violation never clears -> the request is still on disk and we must say so.
        self._write_foreign_pending_request("req-A")
        with mock.patch.object(settings_ui.os, "replace", _flaky(real_replace, 10**6)), no_sleep:
            with self.assertRaises(TimeoutError):
                self.store._retract_if_same_request(self.legacy_path, "req-A")
        self.assertTrue(self.legacy_path.exists())

        # Queue file: same contract for unlink.
        target = self.store._enqueue_action_request({"request_id": "req-Q", "action": "sync_now", "params": {}})
        with mock.patch.object(Path, "unlink", _flaky(real_unlink, 10**6)), no_sleep:
            with self.assertRaises(TimeoutError):
                self.store._retract_if_same_request(target, "req-Q")
        self.assertTrue(target.exists())
        with mock.patch.object(Path, "unlink", _flaky(real_unlink, 2)), no_sleep:
            self.assertTrue(self.store._retract_if_same_request(target, "req-Q"))
        self.assertFalse(target.exists())

    def test_busy_action_lock_fails_fast_without_writing_a_request(self) -> None:
        holder = settings_ui.CrossProcessFileLock(self.app_dir / ".cli_sync_action_request.lock", wait_seconds=0)
        self.assertTrue(holder.acquire())
        try:
            with mock.patch.object(settings_ui, "CrossProcessFileLock", _short_file_lock()):
                code, resp = self.store.dispatch_action({"action": "mark_imported_read"})
        finally:
            holder.release()
        self.assertEqual(code, 503)
        self.assertFalse(resp["ok"])
        self.assertIn("lock timed out", resp["error"])
        self.assertFalse(self.legacy_path.exists())
        self.assertEqual(self._queue_names(), [])

    def test_request_that_cannot_be_withdrawn_is_reported_and_never_run_twice(self) -> None:
        store = settings_ui.SettingsStore(
            self.gemini_dir,
            self.app_dir,
            allow_cli_fallback=True,
            sidecar_wait_seconds=0.3,
            sidecar_exec_wait_seconds=1.0,
        )
        fallback_calls: List[str] = []

        def _fake_fallback(action: str, _params: Dict[str, Any]) -> Dict[str, Any]:
            fallback_calls.append(action)
            return {"ok": True, "via": "cli_fallback"}

        store._run_cli_fallback = _fake_fallback  # type: ignore[method-assign]

        # Another process takes the action lock right after our request was published and keeps it
        # past the pickup window (taken from inside the first result poll, so the order is fixed).
        holder = settings_ui.CrossProcessFileLock(store.action_lock_path, wait_seconds=30.0)
        real_find = store._find_completed_action
        state = {"held": False}

        def _find_then_block(request_id: str) -> Optional[Dict[str, Any]]:
            if not state["held"]:
                state["held"] = holder.acquire()
            return real_find(request_id)

        store._find_completed_action = _find_then_block  # type: ignore[method-assign]
        try:
            with mock.patch.object(settings_ui, "CrossProcessFileLock", _short_file_lock()):
                code, resp = store.dispatch_action({"action": "mark_imported_read"})
        finally:
            holder.release()
        self.assertTrue(state["held"], "test setup: the competing lock holder never got the lock")
        self.assertEqual(code, 503)
        self.assertFalse(resp["ok"])
        self.assertIn("may still run", resp["error"])
        # The request is still published, so running the CLI fallback as well could execute it twice.
        self.assertEqual(fallback_calls, [])
        self.assertEqual(json.loads(self.legacy_path.read_text(encoding="utf-8"))["request_id"], resp["request_id"])

        # Once the lock is free again the same store works normally (fallback, since no sidecar runs).
        self.legacy_path.unlink()
        code, resp = store.dispatch_action({"action": "mark_imported_read"})
        self.assertEqual(code, 200)
        self.assertEqual(resp["via"], "cli_fallback")
        self.assertEqual(fallback_calls, ["mark_imported_read"])
        self.assertFalse(self.legacy_path.exists())

    def test_completed_action_lookup_accepts_last_action_and_recent_actions(self) -> None:
        old_entry = {"request_id": "req-1", "action": "hide_imported", "status": "ok"}
        new_entry = {"request_id": "req-2", "action": "sync_now", "status": "ok"}

        # Older sidecars only publish `last_action`.
        settings_ui.atomic_write_json(self.status_path, {"last_action": new_entry})
        self.assertEqual(self.store._find_completed_action("req-2"), new_entry)
        self.assertIsNone(self.store._find_completed_action("req-1"))

        # Newer sidecars keep a bounded history so a result is not lost to the next action.
        settings_ui.atomic_write_json(
            self.status_path, {"last_action": new_entry, "recent_actions": [old_entry, new_entry]}
        )
        self.assertEqual(self.store._find_completed_action("req-1"), old_entry)
        self.assertEqual(self.store._find_completed_action("req-2"), new_entry)
        self.assertIsNone(self.store._find_completed_action("req-3"))

        # Malformed history is ignored instead of breaking the poll loop.
        for junk in ("nope", {"request_id": "req-1"}, [None, 7, "req-1", ["req-1"]]):
            settings_ui.atomic_write_json(self.status_path, {"last_action": None, "recent_actions": junk})
            self.assertIsNone(self.store._find_completed_action("req-1"))


class ActionDispatchHttpTests(_IsolatedServerCase):
    def test_lock_timeout_escaping_dispatch_is_answered_with_json_503(self) -> None:
        server = self._start_server()

        def _busy(_raw: Any) -> Tuple[int, Dict[str, Any]]:
            raise TimeoutError("Timed out acquiring file lock: synthetic")

        with mock.patch.object(server.store, "dispatch_action", _busy):
            status, headers, body = _http_request(
                server.bound_port,
                "POST",
                "/api/action",
                body=json.dumps({"action": "sync_now"}).encode("utf-8"),
                headers={"X-Sidecar-Token": server.auth_token},
            )
        self.assertEqual(status, 503)
        self.assertIn("application/json", headers.get("content-type", ""))
        payload = json.loads(body.decode("utf-8"))
        self.assertFalse(payload["ok"])
        self.assertIn("lock", payload["error"])


def _raw_http_exchange(
    port: int,
    chunks: List[bytes],
    *,
    half_close: bool = False,
    pause: float = 0.0,
    timeout: float = 20.0,
) -> Tuple[int, Dict[str, str], bytes]:
    """Send hand-written request bytes and parse the single response (for requests http.client cannot emit)."""
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        for i, chunk in enumerate(chunks):
            if i and pause:
                time.sleep(pause)
            sock.sendall(chunk)
        if half_close:
            sock.shutdown(socket.SHUT_WR)
        raw = bytearray()
        while b"\r\n\r\n" not in raw:
            data = sock.recv(65536)
            if not data:
                raise AssertionError(f"connection closed before a response arrived (got {bytes(raw)!r})")
            raw.extend(data)
        head, _, rest = bytes(raw).partition(b"\r\n\r\n")
        lines = head.decode("iso-8859-1").split("\r\n")
        status = int(lines[0].split(" ", 2)[1])
        headers = {k.strip().lower(): v.strip() for k, v in (ln.split(":", 1) for ln in lines[1:] if ":" in ln)}
        want = int(headers.get("content-length", "0"))
        body = bytearray(rest)
        while len(body) < want:
            data = sock.recv(65536)
            if not data:
                break
            body.extend(data)
        return status, headers, bytes(body[:want])


class RequestBodyHardeningTests(_IsolatedServerCase):
    """Mutating endpoints only ever act on a complete, unambiguous, bounded JSON body."""

    def setUp(self) -> None:
        self.server = self._start_server()
        self.port = self.server.bound_port
        self.token = self.server.auth_token
        self.config_path = self.server.store.config_path

    def _head(self, method: str, path: str, *extra: str) -> bytes:
        lines = [f"{method} {path} HTTP/1.1", f"Host: 127.0.0.1:{self.port}", f"X-Sidecar-Token: {self.token}"]
        lines.extend(extra)
        return ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")

    def _error_of(self, body: bytes) -> str:
        payload = json.loads(body.decode("utf-8"))
        self.assertFalse(payload["ok"])
        return str(payload["error"])

    def test_chunked_bodies_are_refused_instead_of_being_read_as_empty(self) -> None:
        chunked = b"2\r\n{}\r\n0\r\n\r\n"
        for method, path in (("PUT", "/api/config"), ("POST", "/api/config/reset"), ("POST", "/api/action")):
            status, headers, body = _raw_http_exchange(
                self.port, [self._head(method, path, "Transfer-Encoding: chunked"), chunked]
            )
            self.assertEqual(status, 411, f"{method} {path}")
            self.assertEqual(headers.get("connection"), "close")
            self.assertIn("Transfer-Encoding", self._error_of(body))
        # In particular a chunked PUT must not have been saved as an empty (= default) config.
        self.assertFalse(self.config_path.exists())
        self.assertFalse(self.server.store.action_request_path.exists())

    def test_ambiguous_or_malformed_content_length_is_refused(self) -> None:
        cases = (
            (("Content-Length: 2", "Content-Length: 2"), b"{}", "Duplicate Content-Length"),
            (("Content-Length: 2", "Content-Length: 40"), b"{}", "Duplicate Content-Length"),
            (("Content-Length: +2",), b"{}", "Invalid Content-Length"),
            (("Content-Length: 1_0",), b"{}        ", "Invalid Content-Length"),
            (("Content-Length: -1",), b"{}", "Invalid Content-Length"),
            (("Content-Length: 2.0",), b"{}", "Invalid Content-Length"),
        )
        for extra, payload, expected in cases:
            status, _, body = _raw_http_exchange(self.port, [self._head("PUT", "/api/config", *extra), payload])
            self.assertEqual(status, 400, extra)
            self.assertIn(expected, self._error_of(body))
        self.assertFalse(self.config_path.exists(), "a request with an ambiguous length was acted upon")

    def test_absurdly_long_content_length_is_refused_cleanly(self) -> None:
        # More digits than int() accepts by default (4300): must be an ordinary error response.
        status, headers, body = _raw_http_exchange(
            self.port, [self._head("PUT", "/api/config", "Content-Length: " + "9" * 5000), b"{}"]
        )
        self.assertIn(status, (400, 413))
        self.assertIn("application/json", headers.get("content-type", ""))
        self._error_of(body)
        self.assertFalse(self.config_path.exists())

    def test_truncated_body_is_refused_even_when_its_prefix_is_valid_json(self) -> None:
        # Announces 64 bytes, delivers "{}" and closes its sending side.
        status, _, body = _raw_http_exchange(
            self.port, [self._head("PUT", "/api/config", "Content-Length: 64"), b"{}"], half_close=True
        )
        self.assertEqual(status, 400)
        self.assertIn("Incomplete request body", self._error_of(body))
        self.assertFalse(self.config_path.exists(), "a truncated request body was saved as the new config")

    def test_body_at_the_size_limit_and_bodies_sent_in_pieces_are_accepted(self) -> None:
        cfg = settings_ui.default_config()
        cfg["auto_mark_read"] = True
        raw = json.dumps(cfg).encode("utf-8")
        padded = raw + b" " * (settings_ui.MAX_REQUEST_BODY_BYTES - len(raw))
        self.assertEqual(len(padded), settings_ui.MAX_REQUEST_BODY_BYTES)
        status, _, _ = _http_request(
            self.port, "PUT", "/api/config", body=padded, headers={"X-Sidecar-Token": self.token}
        )
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(self.config_path.read_text(encoding="utf-8"))["auto_mark_read"])

        status, _, _ = _http_request(
            self.port, "PUT", "/api/config", body=padded + b" ", headers={"X-Sidecar-Token": self.token}
        )
        self.assertEqual(status, 413)

        cfg["auto_mark_read"] = False
        raw = json.dumps(cfg).encode("utf-8")
        third = len(raw) // 3
        status, _, _ = _raw_http_exchange(
            self.port,
            [self._head("PUT", "/api/config", f"Content-Length: {len(raw)}"), raw[:third], raw[third : 2 * third], raw[2 * third :]],
            pause=0.05,
        )
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(self.config_path.read_text(encoding="utf-8"))["auto_mark_read"])

    def test_reset_consumes_its_body_so_keep_alive_connections_stay_in_sync(self) -> None:
        # ui/app.js posts '{}' to /api/config/reset; unread, those two bytes used to be parsed as the
        # start of the next request on the same connection.
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        try:
            for method, path, body in (
                ("POST", "/api/config/reset", b"{}"),
                ("GET", "/api/health", None),
                ("PUT", "/api/config", json.dumps(settings_ui.default_config()).encode("utf-8")),
                ("POST", "/api/config/reset", b'{"ignored": true}'),
                ("GET", "/api/config", None),
            ):
                conn.request(method, path, body=body, headers={"X-Sidecar-Token": self.token})
                resp = conn.getresponse()
                data = resp.read()
                self.assertEqual(resp.status, 200, f"{method} {path} on a reused connection: {data[:120]!r}")
        finally:
            conn.close()

        # The reset body is validated like any other body.
        for extra, payload, expected_status in (
            ((f"Content-Length: {settings_ui.MAX_REQUEST_BODY_BYTES + 1}",), b"", 413),
            (("Content-Length: 5",), b"{nope", 400),
        ):
            status, _, _ = _raw_http_exchange(
                self.port, [self._head("POST", "/api/config/reset", *extra), payload]
            )
            self.assertEqual(status, expected_status, extra)

    def test_stalled_body_is_answered_with_408_instead_of_pinning_a_thread(self) -> None:
        self.assertIsNotNone(settings_ui.SettingsUIRequestHandler.timeout, "handler sockets must have a timeout")
        self.assertEqual(settings_ui.SettingsUIRequestHandler.timeout, settings_ui.HTTP_SOCKET_TIMEOUT_SEC)
        self.assertTrue(1.0 <= settings_ui.HTTP_SOCKET_TIMEOUT_SEC <= 60.0)

        with mock.patch.object(settings_ui.SettingsUIRequestHandler, "timeout", 0.5):
            started = time.monotonic()
            # Announces 64 bytes, sends two and then just keeps the connection open.
            status, headers, body = _raw_http_exchange(
                self.port, [self._head("PUT", "/api/config", "Content-Length: 64"), b"{}"], timeout=30.0
            )
            elapsed = time.monotonic() - started
        self.assertEqual(status, 408)
        self.assertEqual(headers.get("connection"), "close")
        self.assertIn("Timed out", self._error_of(body))
        self.assertLess(elapsed, 25.0)
        self.assertFalse(self.config_path.exists())

    def test_idle_keep_alive_connection_is_closed_by_the_server(self) -> None:
        with mock.patch.object(settings_ui.SettingsUIRequestHandler, "timeout", 0.5):
            with socket.create_connection(("127.0.0.1", self.port), timeout=30.0) as sock:
                sock.settimeout(30.0)
                sock.sendall(self._head("GET", "/api/health"))
                raw = bytearray()
                while b'"ok": true' not in raw:
                    data = sock.recv(65536)
                    self.assertTrue(data, "server closed before answering")
                    raw.extend(data)
                # No further request: the server must hang up on its own instead of waiting forever.
                self.assertEqual(sock.recv(65536), b"")


class FallbackWhileDaemonRunsTests(_IsolatedStoreCase):
    """A child `--apply` next to a live watch daemon creates duplicate, untracked clones."""

    def setUp(self) -> None:
        super().setUp()
        self.fallbacks: List[str] = []

        def _fake_fallback(action: str, _params: Dict[str, Any]) -> Dict[str, Any]:
            self.fallbacks.append(action)
            return {"ok": True, "via": "cli_fallback"}

        self.store.allow_cli_fallback = True
        self.store._run_cli_fallback = _fake_fallback  # type: ignore[method-assign]

    def test_no_fallback_while_the_watch_lock_is_held(self) -> None:
        import cli_to_app_sync

        # The daemon's own lock class: this is what a busy daemon looks like from the outside.
        daemon_lock = cli_to_app_sync.SingleInstanceLock(self.app_dir / cli_to_app_sync.WATCH_LOCK_FILENAME)
        self.assertTrue(daemon_lock.acquire())
        try:
            for action in ("sync_now", "remove_imported"):
                code, resp = self.store.dispatch_action({"action": action})
                self.assertEqual(code, 503)
                self.assertFalse(resp["ok"])
                self.assertIn("still running", resp["error"])
                self.assertEqual(resp["action"], action)
            self.assertEqual(self.fallbacks, [], "a second writer was started next to the live daemon")
            # Withdrawn, not left behind to run unexpectedly much later.
            self.assertFalse(self.store.action_request_path.exists())
            self.assertFalse(self.store.action_queue_dir.exists())
        finally:
            daemon_lock.release()

        # The lock file stays on disk after the daemon is gone; only a held lock may block the fallback.
        self.assertTrue(self.store.watch_lock_path.exists())
        code, resp = self.store.dispatch_action({"action": "sync_now"})
        self.assertEqual((code, resp["via"]), (200, "cli_fallback"))
        self.assertEqual(self.fallbacks, ["sync_now"])

    def test_lock_is_probed_after_the_pickup_window(self) -> None:
        # The daemon comes up while we are still waiting for a pickup.
        holder = settings_ui.CrossProcessFileLock(self.store.watch_lock_path, wait_seconds=30.0)
        self.addCleanup(holder.release)
        real_find = self.store._find_completed_action

        def _find(request_id: str) -> Optional[Dict[str, Any]]:
            if holder._handle is None:
                self.assertTrue(holder.acquire())
            return real_find(request_id)

        self.store._find_completed_action = _find  # type: ignore[method-assign]
        code, resp = self.store.dispatch_action({"action": "sync_now"})
        self.assertEqual(code, 503)
        self.assertIn("still running", resp["error"])
        self.assertEqual(self.fallbacks, [])


class PortOwnershipTests(_IsolatedServerCase):
    """The UI either owns its port alone or refuses to start."""

    def _create(self, port: int) -> "settings_ui.SettingsUIServer":
        return settings_ui.create_server(
            gemini_dir=self.gemini_dir, ui_dir=UI_DIR, port=port, allow_cli_fallback=False
        )

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="agy_ui_port_")
        self.addCleanup(tmp.cleanup)
        self.gemini_dir = Path(tmp.name) / ".gemini"
        (self.gemini_dir / "antigravity").mkdir(parents=True)

    def test_refuses_a_port_that_is_already_served(self) -> None:
        squatter = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(squatter.close)
        squatter.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        squatter.bind(("127.0.0.1", 0))
        squatter.listen(4)
        port = int(squatter.getsockname()[1])
        with self.assertRaises(OSError):
            self._create(port).server_close()

        # The command line reports it instead of ending in a traceback.
        err = io.StringIO()
        with mock.patch.object(settings_ui, "_configure_utf8_stdio", lambda: None), mock.patch.object(
            sys, "stderr", err
        ):
            code = settings_ui.main(
                ["--gemini-dir", str(self.gemini_dir), "--port", str(port), "--no-settings-modal"]
            )
        self.assertNotEqual(code, 0)
        self.assertIn(str(port), err.getvalue())

    @unittest.skipUnless(os.name == "nt", "only Windows lets SO_REUSEADDR take over a listening port")
    def test_nobody_can_bind_on_top_of_a_running_server(self) -> None:
        server = self._start_server()
        intruder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(intruder.close)
        intruder.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        with self.assertRaises(OSError):
            intruder.bind(("127.0.0.1", server.bound_port))

    def test_port_can_be_taken_again_right_after_a_restart(self) -> None:
        # The managed sidecar is restarted on the same port while old connections are in TIME_WAIT.
        port = 0
        for _ in range(3):
            server = self._create(port)
            port = server.bound_port
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            thread.start()
            for path in ("/api/health", "/api/unknown"):  # client-side and server-side close
                _http_request(port, "GET", path)
            server.shutdown()
            server.server_close()
            thread.join(timeout=10)


class RequestValidationTests(_IsolatedServerCase):
    def setUp(self) -> None:
        self.server = self._start_server()
        self.port = self.server.bound_port

    def _put(self, body: bytes) -> Tuple[int, str]:
        status, _, data = _http_request(
            self.port, "PUT", "/api/config", body=body, headers={"X-Sidecar-Token": self.server.auth_token}
        )
        return status, data.decode("utf-8")

    @staticmethod
    def _strict_loads(data: bytes) -> Any:
        """Parse like JSON.parse(): NaN and Infinity are syntax errors."""

        def _reject(name: str) -> Any:
            raise AssertionError(f"response contains the non-JSON constant {name}")

        return json.loads(data.decode("utf-8"), parse_constant=_reject)

    def test_non_finite_and_huge_numbers_are_refused(self) -> None:
        for raw in ("NaN", "Infinity", "-Infinity", "1e999", "-1e999", "1" + "0" * 400):
            with self.subTest(interval=raw[:12]):
                status, _ = self._put(b'{"interval": %s}' % raw.encode("ascii"))
                self.assertEqual(status, 400)
        self.assertFalse(self.server.store.config_path.exists())
        # The modal bridge hands parsed objects to the store directly.
        for value in (float("nan"), float("inf"), 10**400):
            saved, errors = self.server.store.save_config({"interval": value})
            self.assertIsNone(saved)
            self.assertIn("interval", errors[0])

    def test_state_stays_strict_json_when_the_file_already_contains_nan(self) -> None:
        # Written by an older version, or by hand.
        for raw in ("NaN", "1e999"):
            self.server.store.config_path.write_text('{"interval": %s}' % raw, encoding="utf-8")
            self.server.store.status_path.write_text('{"pid": 1, "x": %s}' % raw, encoding="utf-8")
            for path in ("/api/state", "/api/config"):
                with self.subTest(path=path, raw=raw):
                    status, _, data = _http_request(self.port, "GET", path)
                    self.assertEqual(status, 200)
                    self._strict_loads(data)

    def test_non_ascii_token_is_a_plain_401(self) -> None:
        crashes: List[Any] = []
        self.server.handle_error = lambda *_a: crashes.append(sys.exc_info()[1])  # type: ignore[method-assign]
        head = f"POST {{path}} HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n{{extra}}Content-Length: 0\r\n\r\n"
        for path, extra in (
            ("/api/config/reset", "X-Sidecar-Token: caf\xe9\r\n"),
            ("/api/config/reset?token=%C3%A9", ""),
            ("/api/config/reset?token=%FF", ""),
        ):
            with self.subTest(path=path):
                raw = head.format(path=path, extra=extra).encode("latin-1")
                status, _, _ = _raw_http_exchange(self.port, [raw])
                self.assertEqual(status, 401)
        self.assertEqual(crashes, [])

    def test_standalone_page_cannot_be_framed(self) -> None:
        _, headers, _ = _http_request(self.port, "GET", "/")
        self.assertIn("frame-ancestors 'none'", headers["content-security-policy"])
        self.assertEqual(headers["x-frame-options"], "DENY")
        # The managed sidecar page is meant to be framed by the App.
        self.server.mode = "sidecar"
        _, headers, _ = _http_request(self.port, "GET", "/")
        self.assertNotIn("frame-ancestors", headers["content-security-policy"])
        self.assertNotIn("x-frame-options", headers)


class TitleRegexPolicyTests(unittest.TestCase):
    """Title filters run on untrusted text while `re` holds the GIL: catastrophic patterns hang everything."""

    @staticmethod
    def _errors(pattern: str) -> List[str]:
        return settings_ui.validate_and_normalize_config({"filters": {"exclude_title_regex": [pattern]}})[1]

    def test_nested_unbounded_quantifiers_are_refused(self) -> None:
        for pattern in (
            "(a+)+$",
            "(a*)*b",
            "(?:a+)*",
            "(a+?)+?$",
            "([a-z]+ ?)+$",
            "(a{2,})+$",
            "(?:x(?:y|z+))*$",
            "(?=(a+)+$)a",
            "(?i:(\\w+\\s?)*)!",
            "(a+){30}$",
            "(a{1,200})+$",
        ):
            with self.subTest(pattern=pattern):
                errors = self._errors(pattern)
                self.assertEqual(len(errors), 1, errors)
                self.assertIn("nested", errors[0])

    def test_ordinary_patterns_are_still_accepted(self) -> None:
        for pattern in (
            "^test",
            "^\\[bot\\].*",
            "a+b+c*",
            "(foo|bar)+",
            "(?:ab)+c*",
            "(\\d+\\.){3}\\d+",
            "([0-9a-f]{32})+",
            "(a+)?b",
            "(?i)draft \\d{1,4}$",
        ):
            with self.subTest(pattern=pattern):
                self.assertEqual(self._errors(pattern), [])

    def test_patterns_the_engine_cannot_represent_are_validation_errors(self) -> None:
        for pattern in ("a{99999999999999999999}", "[unclosed", "(" * 120 + ")" * 119):
            with self.subTest(pattern=pattern[:24]):
                errors = self._errors(pattern)
                self.assertEqual(len(errors), 1)
                self.assertIn("invalid regex", errors[0])


class BoundedConcurrencyTests(_IsolatedServerCase):
    """Handler threads are capped; excess connections get a cheap 503 from the accept loop."""

    LIMIT = 3

    def setUp(self) -> None:
        with mock.patch.object(settings_ui, "MAX_CONCURRENT_HTTP_REQUESTS", self.LIMIT, create=True):
            self.server = self._start_server()
        self.port = self.server.bound_port

    def _free_slots(self) -> int:
        sem = self.server._conn_sem
        taken = 0
        while taken < self.LIMIT and sem.acquire(blocking=False):
            taken += 1
        for _ in range(taken):
            sem.release()
        return taken

    def _wait_for_free_slots(self, expected: int, timeout: float = 30.0) -> None:
        deadline = time.monotonic() + timeout
        free = self._free_slots()
        while free != expected and time.monotonic() < deadline:
            time.sleep(0.02)
            free = self._free_slots()
        self.assertEqual(free, expected, "connection slots were not accounted for correctly")

    def _open_idle_connection(self) -> socket.socket:
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=30.0)
        self.addCleanup(sock.close)
        return sock

    def _read_all(self, sock: socket.socket) -> bytes:
        sock.settimeout(30.0)
        raw = bytearray()
        while True:
            data = sock.recv(65536)
            if not data:
                return bytes(raw)
            raw.extend(data)

    def test_excess_connections_are_refused_with_503_and_slots_are_recycled(self) -> None:
        self.assertGreaterEqual(self.server.request_queue_size, 16)

        # Occupy every slot with a connection that never sends a request. Connections are accepted in
        # order, so these own their slots before any later connection is looked at.
        idle = [self._open_idle_connection() for _ in range(self.LIMIT)]

        request = (
            f"GET /api/health HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nConnection: close\r\n\r\n"
        ).encode("ascii")
        for send_first in (True, False):
            extra = self._open_idle_connection()
            if send_first:
                # A real client has usually sent its request before the server decides to refuse.
                extra.sendall(request)
            raw = self._read_all(extra)
            head, _, body = raw.partition(b"\r\n\r\n")
            lines = head.decode("ascii").split("\r\n")
            self.assertEqual(lines[0], "HTTP/1.1 503 Service Unavailable")
            headers = {k.strip().lower(): v.strip() for k, v in (ln.split(":", 1) for ln in lines[1:])}
            self.assertEqual(headers["connection"], "close")
            self.assertEqual(int(headers["content-length"]), len(body))
            self.assertEqual(json.loads(body.decode("utf-8")), {"ok": False, "error": "Too many connections"})
            extra.close()

        # Nothing was leaked by the refusals, and hanging up frees the slots again.
        self.assertEqual(self._free_slots(), 0)
        for sock in idle:
            sock.close()
        self._wait_for_free_slots(self.LIMIT)
        status, _, _ = _http_request(self.port, "GET", "/api/health")
        self.assertEqual(status, 200)

    def test_every_finished_request_returns_its_slot(self) -> None:
        # Four times more requests than slots, one after another: a leak would run the server dry.
        for i in range(self.LIMIT * 4):
            self._wait_for_free_slots(self.LIMIT)
            status, _, _ = _http_request(self.port, "GET", "/api/health")
            self.assertEqual(status, 200, f"request {i} was refused")
        # Error responses and broken requests give their slot back as well.
        self._wait_for_free_slots(self.LIMIT)
        status, _, _ = _http_request(self.port, "GET", "/api/unknown")
        self.assertEqual(status, 404)
        self._wait_for_free_slots(self.LIMIT)
        with socket.create_connection(("127.0.0.1", self.port), timeout=30.0) as sock:
            sock.sendall(b"NOT-HTTP\r\n\r\n")
            self._read_all(sock)
        self._wait_for_free_slots(self.LIMIT)


if __name__ == "__main__":
    unittest.main()
