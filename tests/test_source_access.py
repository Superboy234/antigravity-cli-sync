#!/usr/bin/env python3
"""Read-only, locked and busy CLI databases: no leaks, no hangs, no lost steps."""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import sqlite3
import stat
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

_LS_ENV_KEYS = ("ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CSRF_TOKEN", "ANTIGRAVITY_LS_CSRF_TOKEN")


class SourceAccessTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agy_src_")
        self.gemini = Path(self._tmp.name)
        self.app_convs = self.gemini / "antigravity" / "conversations"
        self.cfg = sync_mod.default_config()
        self._saved = {k: os.environ.pop(k, None) for k in _LS_ENV_KEYS}

    def tearDown(self) -> None:
        for k, v in self._saved.items():
            if v is not None:
                os.environ[k] = v
        self._tmp.cleanup()

    def sync(self) -> Dict[str, int]:
        with contextlib.redirect_stdout(io.StringIO()):
            return sync_mod.run_sync_pass(
                gemini_dir=self.gemini, do_apply=True, wanted_ids=None, config=self.cfg
            )

    def test_read_only_source_is_imported_without_leftovers(self) -> None:
        _cid, db = _create_synthetic_cli_conv(self.gemini)
        db.chmod(stat.S_IREAD)
        try:
            stats = [self.sync() for _ in range(2)]
            self.assertFalse(db.stat().st_mode & stat.S_IWRITE, "the source must stay as it was")
        finally:
            db.chmod(stat.S_IREAD | stat.S_IWRITE)
        self.assertEqual([(s["created"], s["errors"]) for s in stats], [(1, 0), (0, 0)])
        files = list(self.app_convs.iterdir())
        self.assertEqual([p.suffix for p in files], [".db"])
        self.assertTrue(os.access(files[0], os.W_OK), "the App must be able to write its copy")

    def test_locked_source_is_answered_within_seconds(self) -> None:
        for journal_mode in ("WAL", "DELETE"):
            with self.subTest(journal_mode):
                _cid, db = _create_synthetic_cli_conv(self.gemini)
                con = sqlite3.connect(str(db), isolation_level=None)
                con.execute(f"PRAGMA journal_mode={journal_mode}")
                con.execute("PRAGMA locking_mode=EXCLUSIVE")
                con.execute("BEGIN EXCLUSIVE")
                con.execute("INSERT INTO steps VALUES (2, 15, 2, NULL, NULL, 0)")
                try:
                    start = time.monotonic()
                    with mock.patch.object(sync_mod, "SQLITE_BACKUP_SECONDS", 0.3):
                        try:
                            steps = sync_mod.inspect_conv_db(db)[0]
                            self.assertEqual(steps, 2, "an uncommitted step was read")
                        except sqlite3.OperationalError:
                            pass
                    self.assertLess(time.monotonic() - start, 15.0)
                finally:
                    con.execute("ROLLBACK")
                    con.close()

    def test_probing_never_keeps_the_cli_from_checkpointing(self) -> None:
        """If we were the last reader, the CLI's final steps would stay behind in the WAL."""
        _cid, db = _create_synthetic_cli_conv(self.gemini)
        con = sqlite3.connect(str(db))
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("INSERT INTO steps VALUES (2, 15, 2, NULL, NULL, 0)")
        con.commit()
        opened = []
        real = sqlite3.connect

        def connect(target: Any, *a: Any, **k: Any) -> Any:
            opened.append(str(target))
            return real(target, *a, **k)

        try:
            with mock.patch.object(sqlite3, "connect", connect):
                self.assertEqual(sync_mod.inspect_conv_db(db)[0], 3)
        finally:
            con.close()
        self.assertEqual([t for t in opened if db.name in t], [])

    def test_source_that_never_settles_is_still_read(self) -> None:
        _cid, db = _create_synthetic_cli_conv(self.gemini)
        con = sqlite3.connect(str(db))
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("INSERT INTO steps VALUES (2, 15, 2, NULL, NULL, 0)")
        con.commit()
        dst = self.gemini / "snap.db"
        try:
            with mock.patch.object(
                sync_mod, "_copy_sqlite_stable", side_effect=sqlite3.OperationalError("kept changing")
            ):
                sync_mod.sqlite_safe_backup(db, dst)
        finally:
            con.close()
        snap = sqlite3.connect(str(dst))
        try:
            self.assertEqual(snap.execute("SELECT COUNT(*) FROM steps").fetchone()[0], 3)
        finally:
            snap.close()

    def test_read_only_temp_file_can_be_removed(self) -> None:
        path = self.gemini / "x.db"
        shutil.copyfile(__file__, path)
        path.chmod(stat.S_IREAD)
        sync_mod._remove_sqlite_files(path)
        self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
