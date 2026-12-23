#!/usr/bin/env python3
"""A step the CLI adds between counting and copying belongs to the copy, not to the user."""

from __future__ import annotations

import contextlib
import io
import sqlite3
import sys
import tempfile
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


class StepCountRaceTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agy_race_")
        self.gemini = Path(self._tmp.name)
        self.cid, self.db = _create_synthetic_cli_conv(self.gemini, step_count=3)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def add_step(self) -> None:
        con = sqlite3.connect(str(self.db))
        con.execute(
            "INSERT INTO steps SELECT MAX(idx) + 1, step_type, status, metadata, step_payload, step_format FROM steps"
        )
        con.commit()
        con.close()

    def late_step(self) -> Any:
        """The CLI adds a step just before the copy is made."""
        real = sync_mod.clone_or_update_conversation

        def clone(*args: Any, **kwargs: Any) -> Any:
            self.add_step()
            return real(*args, **kwargs)

        return mock.patch.object(sync_mod, "clone_or_update_conversation", clone)

    def sync(self) -> Dict[str, int]:
        with contextlib.redirect_stdout(io.StringIO()):
            return sync_mod.run_sync_pass(gemini_dir=self.gemini, do_apply=True, wanted_ids=None)

    def test_copy_is_still_updated_after_a_late_step_during_import(self) -> None:
        with self.late_step():
            self.assertEqual(self.sync()["created"], 1)
        self.add_step()
        stats = self.sync()
        self.assertEqual((stats["updated"], stats["skipped_diverged"]), (1, 0))

    def test_copy_is_still_updated_after_a_late_step_during_a_batch_action(self) -> None:
        self.sync()
        with self.late_step(), contextlib.redirect_stdout(io.StringIO()):
            res = sync_mod.run_batch_action(
                action="apply_sort_to_bottom", gemini_dir=self.gemini, cfg=sync_mod.default_config(),
                params={"sort_to_bottom": True},
            )
        self.assertEqual(res["stats"]["updated"], 1, res)
        self.add_step()
        stats = self.sync()
        self.assertEqual((stats["updated"], stats["skipped_diverged"]), (1, 0))


if __name__ == "__main__":
    unittest.main()
