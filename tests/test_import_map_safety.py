#!/usr/bin/env python3
"""An unusable import map must stop the sync, not look like a first run."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
TESTS_DIR = Path(__file__).resolve().parent
for _p in (SCRIPTS_DIR, TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import cli_to_app_sync as sync_mod  # noqa: E402
from test_cli_to_app_sync import _create_synthetic_cli_conv  # noqa: E402

_LS_ENV_KEYS = ("ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CSRF_TOKEN", "ANTIGRAVITY_LS_CSRF_TOKEN")


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agy_map_")
        self.gemini = Path(self._tmp.name)
        self.app_dir = self.gemini / "antigravity"
        self.map_path = self.app_dir / sync_mod.IMPORT_MAP_FILENAME
        self.bak_path = self.app_dir / (sync_mod.IMPORT_MAP_FILENAME + ".bak")
        self._saved = {k: os.environ.pop(k, None) for k in _LS_ENV_KEYS}

    def tearDown(self) -> None:
        for k, v in self._saved.items():
            if v is not None:
                os.environ[k] = v
        self._tmp.cleanup()

    def sync(self, **kw: Any) -> Dict[str, int]:
        return sync_mod.run_sync_pass(gemini_dir=self.gemini, do_apply=True, wanted_ids=None, **kw)

    def action(self, name: str, **params: Any) -> Dict[str, Any]:
        return sync_mod.run_batch_action(
            action=name, gemini_dir=self.gemini, cfg=sync_mod.default_config(), params=params
        )

    def tree(self) -> Dict[str, bytes]:
        return {str(p.relative_to(self.gemini)): p.read_bytes() for p in self.gemini.rglob("*") if p.is_file()}

    def seed(self, n: int = 2) -> List[str]:
        ids = [_create_synthetic_cli_conv(self.gemini)[0] for _ in range(n)]
        self.assertEqual(self.sync()["created"], n)
        return ids


class UnusableMapTest(_Case):
    DAMAGE = {
        "zero-length": lambda raw: b"",
        "truncated": lambda raw: raw[: len(raw) // 2],
        "list root": lambda raw: b"[]",
        "null root": lambda raw: b"null",
        "not utf-8": lambda raw: b"\xff\xfe" + raw,
        "absurd nesting": lambda raw: b"[" * 200_000,
    }

    def _assert_nothing_happens(self) -> None:
        before = self.tree()
        with self.assertRaises(sync_mod.ImportMapError):
            self.sync()
        for name in ("remove_imported", "prune_filtered", "hide_imported", "apply_existing", "preview_prune"):
            self.assertEqual(self.action(name)["status"], "error", name)
        self.assertEqual(self.tree(), before)

    def test_damaged_map_without_backup_changes_nothing(self) -> None:
        self.seed()
        good = self.map_path.read_bytes()
        self.bak_path.unlink()
        for label, damage in self.DAMAGE.items():
            with self.subTest(label):
                self.map_path.write_bytes(damage(good))
                self._assert_nothing_happens()

    def test_oversized_map_changes_nothing(self) -> None:
        self.seed()
        with mock.patch.object(sync_mod, "MAX_IMPORT_MAP_BYTES", 64):
            self._assert_nothing_happens()

    def test_unreadable_map_waits_instead_of_using_the_backup(self) -> None:
        """A lock is temporary and the file behind it is fine, so nothing may be restored over it."""
        self.seed()
        real = sync_mod._read_text_bounded

        def locked(path: Path, **kw: Any) -> str:
            if Path(path) == self.map_path:
                raise PermissionError(13, "sharing violation")
            return real(path, **kw)

        with mock.patch.object(sync_mod, "_read_text_bounded", locked):
            self._assert_nothing_happens()
        self.assertEqual(self.sync()["skipped_unchanged"], 2)

    def test_missing_map_is_a_first_run(self) -> None:
        self.assertEqual(sync_mod.load_import_map(self.map_path), {})

    def test_one_shot_cli_reports_failure(self) -> None:
        self.seed()
        self.bak_path.unlink()
        self.map_path.write_bytes(b"{")
        with mock.patch("builtins.print") as out:
            self.assertEqual(sync_mod.main(["--gemini-dir", str(self.gemini), "--apply"]), 1)
        self.assertIn("damaged", str(out.call_args_list))


class BackupRecoveryTest(_Case):
    def test_damaged_map_is_restored_and_kept_aside(self) -> None:
        self.seed()
        good = json.loads(self.map_path.read_text(encoding="utf-8"))
        self.map_path.write_bytes(b'{"half')
        stats = self.sync()
        self.assertEqual((stats["created"], stats["skipped_unchanged"]), (0, 2))
        self.assertEqual(json.loads(self.map_path.read_text(encoding="utf-8")), good)
        aside = list(self.app_dir.glob("cli_import_map.json.damaged-*"))
        self.assertEqual([p.read_bytes() for p in aside], [b'{"half'])

    def test_dry_run_reads_the_backup_without_writing(self) -> None:
        self.seed()
        self.map_path.write_bytes(b'{"half')
        before = self.tree()
        stats = sync_mod.run_sync_pass(gemini_dir=self.gemini, do_apply=False, wanted_ids=None)
        self.assertEqual(stats["created"], 0)
        self.assertEqual(self.action("preview_prune")["status"], "ok")
        self.assertEqual(self.tree(), before)


class MalformedRecordTest(_Case):
    def test_bad_entries_neither_crash_nor_vanish(self) -> None:
        ids = self.seed(5)
        data = json.loads(self.map_path.read_text(encoding="utf-8"))
        bad = {ids[0]: "oops", ids[1]: None, ids[2]: {"steps": 3}, ids[3]: {"app_uuid": 7}}
        data.update(bad)
        self.map_path.write_text(json.dumps(data), encoding="utf-8")
        fresh, _ = _create_synthetic_cli_conv(self.gemini)
        stats = self.sync()
        self.assertEqual((stats["created"], stats["skipped_invalid_record"]), (1, 4), stats)
        self.action("hide_imported")
        after = json.loads(self.map_path.read_text(encoding="utf-8"))
        self.assertIn(fresh, after)
        self.assertEqual({k: after[k] for k in bad}, bad)

    def test_garbage_numbers_do_not_crash(self) -> None:
        cid = self.seed(1)[0]
        data = json.loads(self.map_path.read_text(encoding="utf-8"))
        data[cid].update(steps="many", source_mtime_ns=[], source_last_modified_sec="x", app_mtime_ns={})
        self.map_path.write_text(json.dumps(data), encoding="utf-8")
        self.sync()
        self.assertEqual(self.action("preview_prune")["status"], "ok")

    def test_path_like_id_can_never_reach_a_cli_source(self) -> None:
        cid, cli_db = _create_synthetic_cli_conv(self.gemini)
        self.app_dir.mkdir(parents=True, exist_ok=True)
        (self.app_dir / "conversations").mkdir()
        self.map_path.write_text(
            json.dumps({cid: {"app_uuid": f"../../antigravity-cli/conversations/{cid}", "steps": 99}}),
            encoding="utf-8",
        )
        self.action("remove_imported", include_protected=True)
        self.action("prune_filtered", include_protected=True)
        self.assertTrue(cli_db.exists())

    def test_unhashable_ids_in_a_request_are_harmless(self) -> None:
        self.seed(1)
        self.assertEqual(self.action("hide_imported", ids=[["x"], {"a": 1}])["stats"]["updated"], 0)


class WatchDaemonErrorTest(_Case):
    def _status(self, want: Any, seconds: float = 40.0) -> Dict[str, Any]:
        path, st = self.app_dir / sync_mod.STATUS_FILENAME, {}
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                st = json.loads(path.read_text(encoding="utf-8"))
                if want(st):
                    return st
            except (OSError, ValueError):
                pass
            time.sleep(0.1)
        self.fail(f"status never matched: {st}")

    def test_daemon_survives_reports_once_and_recovers(self) -> None:
        self.seed()
        good = self.map_path.read_bytes()
        self.bak_path.unlink()
        self.map_path.write_bytes(b"{")
        log = self.gemini / "daemon.log"
        with open(log, "wb") as fh:
            proc = subprocess.Popen(
                [sys.executable, "-u", str(SCRIPTS_DIR / "cli_to_app_sync.py"),
                 "--gemini-dir", str(self.gemini), "--watch", "--interval", "1"],
                stdout=fh, stderr=subprocess.STDOUT,
            )
            try:
                self._status(lambda s: s.get("sync_error"))
                time.sleep(3.0)  # several failing ticks
                self.assertIsNone(proc.poll())
                self.map_path.write_bytes(good)
                self._status(lambda s: "sync_error" in s and s["sync_error"] is None and s.get("last_sync_at"))
            finally:
                proc.kill()
                proc.wait(timeout=10)
        self.assertEqual(log.read_text(encoding="utf-8").count("[ERROR] Sync stopped"), 1)


if __name__ == "__main__":
    unittest.main()
