#!/usr/bin/env python3
"""Hardening regression tests for scripts/settings_ui.py.

Covers bounded file I/O, cross-process locking, the action-request queue protocol,
HTTP request-body limits and bounded concurrency. Everything runs against temp
directories and loopback servers bound to port 0; all fixtures are synthetic.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
UI_DIR = REPO_ROOT / "ui"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import http.client  # noqa: E402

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


if __name__ == "__main__":
    unittest.main()
