#!/usr/bin/env python3
"""Broken config files, action requests and annotations must not take the daemon with them."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Dict
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
TESTS_DIR = Path(__file__).resolve().parent
for _p in (SCRIPTS_DIR, TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import cli_to_app_sync as sync_mod  # noqa: E402
from test_cli_to_app_sync import _create_synthetic_cli_conv  # noqa: E402


class BadInputTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agy_bad_")
        self.gemini = Path(self._tmp.name)
        self.app_dir = self.gemini / "antigravity"
        self.app_dir.mkdir()
        self.cfg_path = self.app_dir / sync_mod.CONFIG_FILENAME
        self.req_path = self.app_dir / sync_mod.ACTION_REQUEST_FILENAME

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # -- config -----------------------------------------------------------------------
    def test_broken_config_at_start_pauses_the_sync(self) -> None:
        _create_synthetic_cli_conv(self.gemini)
        for raw in ('{"enabled": false,, }', "[]", ""):
            with self.subTest(raw):
                self.cfg_path.write_text(raw, encoding="utf-8")
                loader = sync_mod.HotConfigLoader(self.cfg_path)
                cfg, _changed, err = loader.load_if_changed(quiet=True)
                self.assertTrue(err)
                self.assertFalse(cfg["enabled"])
                with contextlib.redirect_stdout(io.StringIO()):
                    sync_mod.main(["--gemini-dir", str(self.gemini), "--apply"])
                self.assertFalse((self.app_dir / "conversations").exists(), "imported in spite of the typo")
                self.cfg_path.write_text('{"auto_title": false}', encoding="utf-8")
                cfg, _changed, err = loader.load_if_changed(quiet=True)
                self.assertEqual((cfg["enabled"], cfg["auto_title"], err), (True, False, None))

    def test_broken_edit_keeps_the_running_configuration(self) -> None:
        self.cfg_path.write_text('{"auto_title": false}', encoding="utf-8")
        loader = sync_mod.HotConfigLoader(self.cfg_path)
        loader.load_if_changed(quiet=True)
        self.cfg_path.write_text('{"auto_title": tru', encoding="utf-8")
        cfg, _changed, err = loader.load_if_changed(quiet=True)
        self.assertTrue(err)
        self.assertEqual((cfg["enabled"], cfg["auto_title"]), (True, False))

    def test_broken_config_at_start_refuses_actions_that_need_it(self) -> None:
        _create_synthetic_cli_conv(self.gemini)
        self.cfg_path.write_text('{"enabled": false,, }', encoding="utf-8")
        for flags in (["--apply", "--force"], ["--apply-existing"], ["--prune-filtered"]):
            with self.subTest(flags), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(sync_mod.main(["--gemini-dir", str(self.gemini), *flags]), 1)
                self.assertFalse((self.app_dir / "conversations").exists())

        for action, request_id in (("sync_now", "r1"), ("hide_imported", "r2")):
            status = self.run_daemon_action(action, request_id)
            with self.subTest(action):
                self.assertEqual(status["last_action"]["status"], "error" if action == "sync_now" else "ok")
                self.assertFalse((self.app_dir / "conversations").exists())

    def run_daemon_action(self, action: str, request_id: str) -> Dict[str, Any]:
        self.req_path.write_text(json.dumps({"action": action, "request_id": request_id}), encoding="utf-8")
        with open(self.gemini / "daemon.log", "wb") as log:
            proc = subprocess.Popen(
                [sys.executable, "-u", str(SCRIPTS_DIR / "cli_to_app_sync.py"),
                 "--gemini-dir", str(self.gemini), "--watch", "--interval", "600"],
                stdout=log, stderr=subprocess.STDOUT,
            )
            try:
                deadline = time.monotonic() + 60
                while time.monotonic() < deadline and proc.poll() is None:
                    try:
                        status = json.loads((self.app_dir / sync_mod.STATUS_FILENAME).read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        status = {}
                    if (status.get("last_action") or {}).get("request_id") == request_id:
                        return status
                    time.sleep(0.1)
            finally:
                proc.kill()
                proc.wait(timeout=10)
        self.fail("no answer: " + (self.gemini / "daemon.log").read_text(encoding="utf-8")[-500:])

    def test_half_an_emoji_does_not_stop_the_daemon(self) -> None:
        self.cfg_path.write_text('{"import_tags": ["\\ud83d"]}', encoding="utf-8")
        self.assertEqual(self.run_daemon_action("sync_now", "r\ud83d")["last_action"]["status"], "ok")

    def test_config_that_is_away_for_a_moment_keeps_the_running_configuration(self) -> None:
        self.cfg_path.write_text('{"enabled": false}', encoding="utf-8")
        loader = sync_mod.HotConfigLoader(self.cfg_path)
        loader.load_if_changed(quiet=True)

        self.cfg_path.unlink()
        with mock.patch.object(
            sync_mod.time, "sleep", lambda _s: self.cfg_path.write_text('{"enabled":  false}', encoding="utf-8")
        ):
            self.assertFalse(loader.load_if_changed(quiet=True)[0]["enabled"], "saved by delete and rename")

        denied = PermissionError(13, "in use")
        with mock.patch.object(Path, "stat", side_effect=denied), mock.patch("builtins.open", side_effect=denied):
            self.assertFalse(loader.load_if_changed(quiet=True)[0]["enabled"], "not accessible")

        self.cfg_path.unlink()
        self.assertTrue(loader.load_if_changed(quiet=True)[0]["enabled"], "really removed")

    def test_missing_config_still_means_defaults(self) -> None:
        cfg, _changed, err = sync_mod.HotConfigLoader(self.cfg_path).load_if_changed(quiet=True)
        self.assertEqual((cfg, err), (sync_mod.default_config(), None))

    # -- action requests --------------------------------------------------------------
    def test_unusable_action_request_is_reported_and_gone(self) -> None:
        for label, raw in (
            ("not utf-8", b'{"action": "\xff\xfe"}'),
            ("oversized", b'{"action": "sync_now", "x": "' + b"a" * (2 * 1024 * 1024) + b'"}'),
            ("nested", b"[" * 200_000),
            ("no object", b"3"),
        ):
            with self.subTest(label):
                self.req_path.write_bytes(raw)
                req, err = sync_mod.consume_action_request(self.req_path)
                self.assertIsNone(req)
                self.assertTrue(err)
                self.assertEqual(list(self.app_dir.iterdir()), [])
        self.assertIsNone(sync_mod.consume_action_request(self.req_path))

    def test_valid_action_request_is_taken_once(self) -> None:
        self.req_path.write_text(json.dumps({"action": "sync_now", "request_id": "r1"}), encoding="utf-8")
        self.assertEqual(
            sync_mod.consume_action_request(self.req_path), ({"action": "sync_now", "request_id": "r1"}, None)
        )
        self.assertEqual(list(self.app_dir.iterdir()), [])

    # -- annotations ------------------------------------------------------------------
    def test_annotation_scan_time_grows_linearly(self) -> None:
        """Slicing the rest of the text for every token took minutes just below the size limit."""

        def seconds(size: int) -> float:
            start = time.perf_counter()
            sync_mod._scan_pbtxt_entries("a:1\n" * (size // 4))
            return time.perf_counter() - start

        self.assertLess(seconds(sync_mod.MAX_PBTXT_BYTES), 30.0)


if __name__ == "__main__":
    unittest.main()
