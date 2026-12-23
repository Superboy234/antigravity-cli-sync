#!/usr/bin/env python3
"""Which CLI databases a pass reads and how it treats their `-wal` files."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict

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
        self._tmp = tempfile.TemporaryDirectory(prefix="agy_scan_")
        self.gemini = Path(self._tmp.name)
        self.app_dir = self.gemini / "antigravity"
        self.cli_dir = self.gemini / "antigravity-cli"
        self.cfg = sync_mod.default_config()
        self._saved = {k: os.environ.pop(k, None) for k in _LS_ENV_KEYS}

    def tearDown(self) -> None:
        for k, v in self._saved.items():
            if v is not None:
                os.environ[k] = v
        self._tmp.cleanup()

    def sync(self, **kw: Any) -> Dict[str, int]:
        return sync_mod.run_sync_pass(
            gemini_dir=self.gemini, do_apply=True, wanted_ids=None, config=self.cfg, **kw
        )


class SourceWalTest(_Case):
    def test_empty_wal_is_not_an_active_session(self) -> None:
        _cid, db = _create_synthetic_cli_conv(self.gemini)
        wal = Path(str(db) + "-wal")
        wal.write_bytes(b"")
        stats = self.sync()
        self.assertEqual((stats["created"], stats["skipped_active"]), (1, 0))
        self.assertTrue(wal.exists(), "files next to a CLI database are not ours to delete")

    def test_wal_with_content_still_means_active(self) -> None:
        _cid, db = _create_synthetic_cli_conv(self.gemini)
        con = sqlite3.connect(str(db))
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("INSERT INTO steps VALUES (2, 15, 2, NULL, NULL, 0)")
            con.commit()
            self.assertEqual(self.sync()["skipped_active"], 1)
        finally:
            con.close()
        self.assertEqual(self.sync()["created"], 1)

    def test_steps_committed_to_the_wal_are_noticed_with_include_active(self) -> None:
        self.cfg["include_active"] = True
        cid, db = _create_synthetic_cli_conv(self.gemini)
        con = sqlite3.connect(str(db))
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA wal_autocheckpoint=0")
            self.assertEqual(self.sync()["created"], 1)
            con.execute("INSERT INTO steps VALUES (2, 15, 2, NULL, NULL, 0)")
            con.commit()
            self.assertEqual(self.sync()["updated"], 1, "step in the WAL was not noticed")
            self.assertEqual(self.sync()["skipped_unchanged"], 1)
        finally:
            con.close()
        data = json.loads((self.app_dir / sync_mod.IMPORT_MAP_FILENAME).read_text(encoding="utf-8"))
        self.assertEqual(data[cid]["steps"], 3)

    def test_compacted_source_is_neither_new_nor_updated(self) -> None:
        """`agy conversations compact` keeps mtime and steps, shrinks the file, uses `.compacting`."""
        cid, db = _create_synthetic_cli_conv(self.gemini)
        self.assertEqual(self.sync()["created"], 1)
        app_before = {p.name: p.read_bytes() for p in (self.app_dir / "conversations").iterdir()}
        st = db.stat()
        db.write_bytes(db.read_bytes() + b"\0" * 4096)
        os.utime(db, ns=(st.st_atime_ns, st.st_mtime_ns))
        shutil.copy2(db, db.with_name(f"{cid}.db.compacting"))
        stats = self.sync()
        self.assertEqual((stats["created"], stats["updated"], stats["skipped_unchanged"]), (0, 0, 1))
        self.assertEqual({p.name: p.read_bytes() for p in (self.app_dir / "conversations").iterdir()}, app_before)


if __name__ == "__main__":
    unittest.main()
