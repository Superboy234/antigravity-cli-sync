#!/usr/bin/env python3
"""Hardening regression tests for scripts/settings_ui.py.

Covers bounded file I/O, cross-process locking, the action-request queue protocol,
HTTP request-body limits and bounded concurrency. Everything runs against temp
directories and loopback servers bound to port 0; all fixtures are synthetic.
"""

from __future__ import annotations

import functools
import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
UI_DIR = REPO_ROOT / "ui"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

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

lock = settings_ui.CrossProcessFileLock(Path(sys.argv[2]), wait_seconds=30.0)
if not lock.acquire():
    print("timeout", flush=True)
    sys.exit(3)
print("locked", flush=True)
sys.stdin.readline()
lock.release()
print("released", flush=True)
sys.stdin.readline()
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
            [sys.executable, "-X", "utf8", "-c", _LOCK_HOLDER_CHILD, str(SCRIPTS_DIR), str(self.lock_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

        def _reap() -> None:
            if proc.poll() is None:
                proc.kill()
            try:
                proc.communicate(timeout=30)
            except Exception:
                pass

        self.addCleanup(_reap)
        self.assertEqual(self._read_line(proc), "locked")
        return proc

    def _read_line(self, proc: "subprocess.Popen[str]", timeout: float = 90.0) -> str:
        box: Dict[str, str] = {}

        def _reader() -> None:
            assert proc.stdout is not None
            box["line"] = proc.stdout.readline()

        t = threading.Thread(target=_reader, daemon=True)
        t.start()
        t.join(timeout=timeout)
        if t.is_alive():
            self.fail("lock holder child did not answer in time")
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

    def test_lock_excludes_other_processes_until_released(self) -> None:
        proc = self._spawn_holder()
        self.assertFalse(settings_ui.CrossProcessFileLock(self.lock_path, wait_seconds=0).acquire())
        with self.assertRaises(TimeoutError):
            with settings_ui.CrossProcessFileLock(self.lock_path, wait_seconds=0.3):
                self.fail("entered the lock while another process still owned it")

        assert proc.stdin is not None
        proc.stdin.write("\n")
        proc.stdin.flush()
        self.assertEqual(self._read_line(proc), "released")
        mine = settings_ui.CrossProcessFileLock(self.lock_path, wait_seconds=30.0)
        self.assertTrue(mine.acquire())
        mine.release()
        proc.stdin.write("\n")
        proc.stdin.flush()
        self.assertEqual(proc.wait(timeout=30), 0)

    def test_lock_is_released_by_the_os_when_its_holder_dies(self) -> None:
        # Unlike an "exists on disk" lock file, a crashed holder must never leave a stale lock behind.
        proc = self._spawn_holder()
        self.assertFalse(settings_ui.CrossProcessFileLock(self.lock_path, wait_seconds=0).acquire())
        proc.kill()
        proc.wait(timeout=30)
        mine = settings_ui.CrossProcessFileLock(self.lock_path, wait_seconds=30.0)
        self.assertTrue(mine.acquire())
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

    def test_atomic_write_survives_five_consecutive_sharing_violations(self) -> None:
        target = self.app_dir / "retry.json"
        real_replace = os.replace
        calls = {"n": 0}

        def _flaky_replace(src: Any, dst: Any) -> None:
            calls["n"] += 1
            if calls["n"] <= 5:
                raise PermissionError(13, "simulated sharing violation")
            real_replace(src, dst)

        with mock.patch.object(settings_ui.os, "replace", _flaky_replace), mock.patch.object(
            settings_ui.time, "sleep", lambda _s: None
        ):
            settings_ui.atomic_write_json(target, {"ok": True})
        self.assertEqual(calls["n"], 6)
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


if __name__ == "__main__":
    unittest.main()
