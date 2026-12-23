#!/usr/bin/env python3
"""App copies that hold (or may hold) unique content must survive sync, prune and remove."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, Tuple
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


def _add_step(db: Path, idx: int, body: bytes = b"") -> None:
    con = sqlite3.connect(str(db))
    try:
        con.execute("INSERT INTO steps VALUES (?, 15, 2, NULL, ?, 0)", (idx, body))
        con.commit()
    finally:
        con.close()


class ProtectionGuardTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agy_prot_")
        self.gemini = Path(self._tmp.name)
        self.app_dir = self.gemini / "antigravity"
        self.cfg = sync_mod.default_config()
        self._saved = {k: os.environ.pop(k, None) for k in _LS_ENV_KEYS}

    def tearDown(self) -> None:
        for k, v in self._saved.items():
            if v is not None:
                os.environ[k] = v
        self._tmp.cleanup()

    def sync(self) -> Dict[str, int]:
        return sync_mod.run_sync_pass(gemini_dir=self.gemini, do_apply=True, wanted_ids=None, config=self.cfg)

    def action(self, name: str, **params: Any) -> Dict[str, Any]:
        return sync_mod.run_batch_action(action=name, gemini_dir=self.gemini, cfg=self.cfg, params=params)

    def imported(self) -> Tuple[Path, Path]:
        cid, cli_db = _create_synthetic_cli_conv(self.gemini, step_count=2)
        self.assertEqual(self.sync()["created"], 1)
        data = json.loads((self.app_dir / sync_mod.IMPORT_MAP_FILENAME).read_text(encoding="utf-8"))
        return cli_db, self.app_dir / "conversations" / f"{data[cid]['app_uuid']}.db"

    def test_unknown_step_count_blocks_an_update(self) -> None:
        cli_db, app_db = self.imported()
        _add_step(app_db, 2, b"typed by the user in the App")
        before = app_db.read_bytes()
        for idx in (2, 3, 4):
            _add_step(cli_db, idx)
        with mock.patch.object(sync_mod, "count_steps_readonly", return_value=None):
            stats = self.sync()
        self.assertEqual((stats["updated"], stats["skipped_diverged"]), (0, 1))
        self.assertEqual(app_db.read_bytes(), before)

    def test_unknown_step_count_blocks_a_batch_rewrite(self) -> None:
        _cli_db, app_db = self.imported()
        before = app_db.read_bytes()
        with mock.patch.object(sync_mod, "count_steps_readonly", return_value=None):
            res = self.action("apply_sort_to_bottom", sort_to_bottom=True)
        self.assertEqual((res["stats"]["updated"], res["stats"]["skipped_diverged"]), (0, 1))
        self.assertEqual(app_db.read_bytes(), before)

    def test_unknown_step_count_blocks_removal(self) -> None:
        _cli_db, app_db = self.imported()
        with mock.patch.object(sync_mod, "_query_sqlite", side_effect=sqlite3.OperationalError("busy")):
            res = self.action("remove_imported")
        self.assertTrue(app_db.exists())
        self.assertEqual(res["stats"]["protected"], 1)

    def test_failed_temp_cleanup_does_not_discard_the_count(self) -> None:
        _cli_db, app_db = self.imported()
        app_con = sqlite3.connect(str(app_db))  # open in the App: read through a temp snapshot
        app_con.execute("PRAGMA journal_mode=WAL")
        app_con.execute("UPDATE steps SET status = 3")
        app_con.commit()
        real = tempfile.TemporaryDirectory.cleanup

        def scanner_holds_it(td: Any) -> None:
            real(td)
            if "agy_cnt_" in td.name:
                raise PermissionError(13, "used by another process")

        try:
            with mock.patch.object(tempfile.TemporaryDirectory, "cleanup", scanner_holds_it):
                self.assertEqual(sync_mod.count_steps_readonly(app_db), 2)
        finally:
            app_con.close()  # before tearDown removes the directory

    def test_last_remaining_copy_is_never_removed(self) -> None:
        self.cfg["filters"]["include_workspace_patterns"] = ["*/sample-app"]
        cli_db, app_db = self.imported()
        cli_db.unlink()
        self.assertEqual(self.action("preview_prune")["stats"]["protected_reasons"], {"source_missing": 1})
        self.action("prune_filtered")
        self.action("remove_imported")
        self.assertTrue(app_db.exists(), "the only copy of the conversation was deleted")
        self.action("remove_imported", include_protected=True)
        self.assertFalse(app_db.exists(), "the explicit override must keep working")

    def test_source_that_cannot_be_inspected_is_not_a_reason_to_prune(self) -> None:
        self.cfg["filters"]["include_workspace_patterns"] = ["*/sample-app"]
        _cli_db, app_db = self.imported()
        with mock.patch.object(sync_mod, "inspect_conv_db", side_effect=sqlite3.OperationalError("busy")):
            self.action("prune_filtered")
        self.assertTrue(app_db.exists())

    def test_unprotected_copies_are_still_removed(self) -> None:
        cli_db, app_db = self.imported()
        self.assertEqual(self.action("remove_imported")["stats"]["removed"], 1)
        self.assertFalse(app_db.exists())
        self.assertTrue(cli_db.exists())


if __name__ == "__main__":
    unittest.main()
