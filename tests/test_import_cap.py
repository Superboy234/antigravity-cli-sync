#!/usr/bin/env python3
"""`filters.max_imported_total` keeps the newest N without ever losing unique content."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional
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
DAY = 86400


class ImportCapTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agy_cap_")
        self.gemini = Path(self._tmp.name)
        self.app_dir = self.gemini / "antigravity"
        self.cli_convs = self.gemini / "antigravity-cli" / "conversations"
        self.now = int(time.time())
        self.cfg = sync_mod.default_config()
        self._saved = {k: os.environ.pop(k, None) for k in _LS_ENV_KEYS}

    def tearDown(self) -> None:
        for k, v in self._saved.items():
            if v is not None:
                os.environ[k] = v
        self._tmp.cleanup()

    # -- helpers ----------------------------------------------------------------------
    def conv(self, age_days: float, **kw: Any) -> str:
        """A CLI conversation whose content and file are `age_days` old."""
        ts = int(self.now - age_days * DAY)
        cid, db = _create_synthetic_cli_conv(self.gemini, created_sec=ts, **kw)
        os.utime(db, (ts + 30, ts + 30))
        return cid

    def cap(self, n: int, max_age_days: int = 0) -> None:
        self.cfg["filters"]["max_imported_total"] = n
        self.cfg["filters"]["max_age_days"] = max_age_days

    def sync(self, **kw: Any) -> Dict[str, int]:
        kw.setdefault("do_apply", True)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            stats = sync_mod.run_sync_pass(gemini_dir=self.gemini, wanted_ids=None, config=self.cfg, **kw)
        self.out = out.getvalue()
        return stats

    def map(self) -> Dict[str, Any]:
        return json.loads((self.app_dir / sync_mod.IMPORT_MAP_FILENAME).read_text(encoding="utf-8"))

    def app_db(self, cid: str) -> Path:
        return self.app_dir / "conversations" / f"{self.map()[cid]['app_uuid']}.db"

    def alive(self) -> List[str]:
        on_disk = {p.stem for p in (self.app_dir / "conversations").glob("*.db")}
        mapped = {r["app_uuid"]: cid for cid, r in self.map().items() if r["app_uuid"] in on_disk}
        self.assertEqual(set(mapped), on_disk, "an App copy without a map entry")
        return sorted(mapped.values())

    def continue_in_app(self, cid: str) -> None:
        con = sqlite3.connect(str(self.app_db(cid)))
        con.execute("INSERT INTO steps VALUES (99, 14, 2, NULL, NULL, 0)")
        con.commit()
        con.close()

    def annotate(self, cid: str, line: str) -> None:
        with open(self.app_dir / "annotations" / f"{self.map()[cid]['app_uuid']}.pbtxt", "a") as fh:
            fh.write(line + "\n")

    # -- rotation ---------------------------------------------------------------------
    def test_newer_conversation_replaces_the_oldest_copy(self) -> None:
        self.cap(2)
        old, mid = self.conv(9), self.conv(5)
        self.assertEqual(self.sync()["created"], 2)
        old_files = self.app_db(old)
        new = self.conv(1)
        stats = self.sync()
        self.assertEqual((stats["created"], stats["evicted"], stats["skipped_cap"]), (1, 1, 0))
        self.assertEqual(self.alive(), sorted([mid, new]))
        self.assertFalse(old_files.exists())
        self.assertTrue((self.cli_convs / f"{old}.db").exists(), "the CLI source must never be touched")
        self.assertNotIn(old, self.map(), "no tombstone: it may come back when the limit is raised")
        self.assertIn("[EVICTED]", self.out)

    def test_result_is_stable_and_older_conversations_do_not_push_in(self) -> None:
        self.cap(2)
        for age in (9, 7, 5, 3, 1):
            self.conv(age)
        self.assertEqual(self.sync()["created"], 2)
        kept = self.alive()
        for _ in range(3):
            stats = self.sync()
            self.assertEqual((stats["created"], stats["evicted"], stats["skipped_cap"]), (0, 0, 0))
        self.assertEqual(self.alive(), kept)

    def test_raising_the_limit_brings_older_ones_back(self) -> None:
        self.cap(1)
        self.conv(5), self.sync()
        self.conv(1), self.sync()
        self.assertEqual(len(self.alive()), 1)
        self.cap(2)
        self.assertEqual(self.sync()["created"], 1)
        self.assertEqual(len(self.alive()), 2)

    def test_copies_with_unique_or_marked_content_are_never_evicted(self) -> None:
        self.cap(5)
        gone, diverged, pinned, starred, unreadable = (self.conv(20 - i) for i in range(5))
        self.assertEqual(self.sync()["created"], 5)
        (self.cli_convs / f"{gone}.db").unlink()
        self.continue_in_app(diverged)
        self.annotate(pinned, "pinned: true")
        self.annotate(starred, "starred: true")
        self.app_db(unreadable).write_bytes(b"damaged" * 500)
        before = self.alive()
        newest = [self.conv(1), self.conv(2)]
        for _ in range(2):
            stats = self.sync()
            self.assertEqual((stats["created"], stats["evicted"], stats["skipped_cap"]), (0, 0, 2), stats)
        self.assertEqual(self.alive(), before)
        self.assertTrue(all(c not in self.map() for c in newest))

    def test_conversation_continued_in_the_cli_is_not_treated_as_old(self) -> None:
        """Its map entry still has the old date while an active session blocks the update."""
        self.cap(2)
        busy, other = self.conv(9), self.conv(5)
        self.sync()
        db = self.cli_convs / f"{busy}.db"
        con = sqlite3.connect(str(db))
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("INSERT INTO steps VALUES (2, 15, 2, NULL, NULL, 0)")
        con.commit()
        try:
            new = self.conv(1)
            self.assertEqual(self.sync()["evicted"], 1)
            self.assertEqual(self.alive(), sorted([busy, new]))
        finally:
            con.close()

    def test_failed_import_evicts_nothing(self) -> None:
        self.cap(1)
        old = self.conv(5)
        self.sync()
        self.conv(1)
        with mock.patch.object(sync_mod, "clone_or_update_conversation", side_effect=OSError("disk full")):
            for _ in range(2):
                stats = self.sync()
                self.assertEqual((stats["errors"], stats["evicted"]), (1, 0))
        self.assertEqual(self.alive(), [old])

    def test_copy_that_cannot_be_deleted_does_not_let_the_count_grow(self) -> None:
        self.cap(2)
        self.conv(9), self.conv(8)
        self.sync()
        for age in (3, 2, 1):
            self.conv(age)
        with mock.patch.object(sync_mod, "_remove_app_clone", return_value=(False, False)):
            for _ in range(3):
                self.sync()
                self.assertLessEqual(len(self.alive()), 3)
        for _ in range(3):
            self.sync()
        self.assertEqual(len(self.alive()), 2)

    def test_dry_run_changes_nothing(self) -> None:
        self.cap(1)
        old = self.conv(5)
        self.sync()
        self.conv(1)
        stats = self.sync(do_apply=False)
        self.assertEqual((stats["created"], stats["evicted"]), (1, 1))
        self.assertIn("[WOULD EVICT]", self.out)
        self.assertEqual(self.alive(), [old])

    def test_waiting_conversations_are_counted_only_if_they_would_be_imported(self) -> None:
        self.cap(1)
        self.cfg["filters"]["exclude_non_interactive"] = True
        self.conv(5)
        self.sync()
        self.annotate(self.alive()[0], "pinned: true")
        self.conv(1)
        self.conv(1, interaction_mode=2)
        stats = self.sync()
        self.assertEqual((stats["skipped_cap"], stats["skipped_filtered"]), (1, 1))

    def test_waiting_count_is_limited_to_the_places_protected_copies_hold(self) -> None:
        self.cap(3)
        self.conv(20)
        self.sync()
        self.annotate(self.alive()[0], "pinned: true")
        for age in (1, 2, 3, 4, 5):
            self.conv(age)
        stats = self.sync()
        self.assertEqual((stats["created"], stats["skipped_cap"], stats["skipped_filtered"]), (2, 1, 2))

    def test_full_and_unchanged_reads_no_database(self) -> None:
        self.cap(2)
        ids = [self.conv(a) for a in (9, 8)]
        cache = sync_mod.SyncCache()
        self.sync(cache=cache)
        for c in ids:
            self.annotate(c, "pinned: true")
        self.conv(1), self.conv(30)
        self.assertEqual(self.sync(cache=cache)["skipped_cap"], 1)
        with mock.patch.object(sqlite3, "connect", side_effect=AssertionError("opened a database")):
            self.assertEqual(self.sync(cache=cache)["skipped_cap"], 1)

    def test_prune_agrees_with_rotation(self) -> None:
        self.cap(2)
        for age in (9, 7, 5):
            self.conv(age), self.sync()
        res = sync_mod.run_batch_action(action="preview_prune", gemini_dir=self.gemini, cfg=self.cfg)
        self.assertEqual(res["stats"]["would_prune"], 0)

    # -- upgrade ----------------------------------------------------------------------
    def test_first_pass_after_upgrading_a_stalled_installation(self) -> None:
        """Limit 40 reached, five sources gone, every copy older than `max_age_days` = 7.

        Before 1.3.0 nothing was imported any more in this state, without any message.
        """
        self.cap(40, max_age_days=7)
        self.cfg["filters"]["min_steps"] = 2
        with mock.patch.object(sync_mod.time, "time", return_value=float(self.now - 7 * DAY)):
            imported = [self.conv(7.2 + i * 0.5) for i in range(40)]
            self.cfg["filters"]["max_age_days"] = 0
            self.assertEqual(self.sync()["created"], 40)
        self.cfg["filters"]["max_age_days"] = 7
        gone = imported[-5:]
        for c in gone:
            (self.cli_convs / f"{c}.db").unlink()
        waiting = [self.conv(0.5 + i * 0.2) for i in range(12)]
        too_old = [self.conv(10 + i) for i in range(3)]

        stats = self.sync()
        self.assertEqual((stats["created"], stats["evicted"], stats["skipped_cap"]), (12, 12, 0))
        alive = set(self.alive())
        self.assertEqual(len(alive), 40)
        self.assertLessEqual(set(waiting) | set(gone), alive)
        self.assertFalse(alive & set(too_old))
        # The 12 oldest copies that still have a CLI source made room, nothing else
        self.assertEqual(set(imported) - alive, set(imported[23:35]))
        again = self.sync()
        self.assertEqual((again["created"], again["evicted"]), (0, 0))


if __name__ == "__main__":
    unittest.main()
