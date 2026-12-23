"""A manual run beside the daemon must wait for it instead of importing everything twice."""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, List
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT / "scripts", ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import cli_to_app_sync as sync_mod  # noqa: E402
from test_cli_to_app_sync import _create_synthetic_cli_conv  # noqa: E402


class SingleWriterTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.gemini = Path(tmp.name)
        self.app = self.gemini / "antigravity"
        _create_synthetic_cli_conv(self.gemini)
        self.cfg = sync_mod.default_config()

    def sync(self) -> Any:
        return sync_mod.run_sync_pass(
            gemini_dir=self.gemini, do_apply=True, wanted_ids=None, config=self.cfg, quiet_noop=True
        )

    def test_second_process_waits_for_the_running_pass(self) -> None:
        """The first pass is held in the middle until the other process had time to do its own."""
        others: List[subprocess.Popen] = []
        real = sync_mod.clone_or_update_conversation

        def clone(*args: Any, **kwargs: Any) -> Any:
            proc = subprocess.Popen(
                [sys.executable, str(ROOT / "scripts" / "cli_to_app_sync.py"), "--gemini-dir", str(self.gemini), "--apply"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            others.append(proc)
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                pass  # it waits, as it should
            return real(*args, **kwargs)

        with mock.patch.object(sync_mod, "clone_or_update_conversation", clone):
            self.sync()
        self.assertEqual(others[0].wait(timeout=60), 0)
        self.assertEqual(len(list((self.app / "conversations").glob("*.db"))), 1)

    def test_giving_up_is_an_error_and_changes_nothing(self) -> None:
        self.sync()
        held = sync_mod.SingleInstanceLock(self.app / "cli_sync_write.lock")
        self.assertTrue(held.acquire())
        self.addCleanup(held.release)
        with mock.patch.object(sync_mod, "WRITER_WAIT_SECONDS", 0.1):
            with self.assertRaises(sync_mod.SyncBusyError):
                self.sync()
            result = sync_mod.run_batch_action(action="remove_imported", gemini_dir=self.gemini, cfg=self.cfg)
            self.assertEqual(result["status"], "error")
            ignored = sync_mod.run_batch_action(
                action="hide_imported", gemini_dir=self.gemini, cfg=self.cfg, params={"dry_run": True}
            )
            self.assertEqual(ignored["status"], "error", "this action has no dry run, so it needs the lock")
            preview = sync_mod.run_batch_action(action="preview_prune", gemini_dir=self.gemini, cfg=self.cfg)
            self.assertEqual(preview["status"], "ok")
        self.assertEqual(len(list((self.app / "conversations").glob("*.db"))), 1)


if __name__ == "__main__":
    unittest.main()
