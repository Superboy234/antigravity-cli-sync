#!/usr/bin/env python3
"""Which CLI databases a pass reads: `-wal` handling, facts cache and stat-only skips."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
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


class RepeatedPassCostTest(_Case):
    def setUp(self) -> None:
        super().setUp()
        self.cache = sync_mod.SyncCache()
        self.opened: List[str] = []

    def counted_sync(self) -> Dict[str, int]:
        """One pass; `self.opened` lists every database it opened or copied."""
        self.opened = []
        real_connect, real_copy = sqlite3.connect, shutil.copyfile

        def connect(target: Any, *a: Any, **k: Any) -> Any:
            self.opened.append(str(target))
            return real_connect(target, *a, **k)

        def copyfile(src: Any, dst: Any, *a: Any, **k: Any) -> Any:
            self.opened.append(str(src))
            return real_copy(src, dst, *a, **k)

        with mock.patch.object(sqlite3, "connect", connect), mock.patch.object(shutil, "copyfile", copyfile):
            return self.sync(cache=self.cache)

    def test_second_unchanged_pass_opens_no_database(self) -> None:
        """One conversation per way of being skipped after its database was read."""
        now = int(time.time())
        f = self.cfg["filters"]
        f["min_steps"], f["max_age_days"], f["exclude_non_interactive"] = 2, 7, True
        f["exclude_title_regex"], f["exclude_workspace_patterns"] = ["^secret"], ["*/private"]
        _create_synthetic_cli_conv(self.gemini, created_sec=now)
        _create_synthetic_cli_conv(self.gemini, created_sec=now, step_count=1)
        _create_synthetic_cli_conv(self.gemini, created_sec=now, interaction_mode=2)
        _create_synthetic_cli_conv(self.gemini, created_sec=now, title="secret plan")
        _create_synthetic_cli_conv(self.gemini, created_sec=now, workspace_uri="file:///C:/x/private")
        _create_synthetic_cli_conv(self.gemini, created_sec=now - 30 * 86400)
        first = self.counted_sync()
        self.assertEqual((first["created"], first["skipped_filtered"], first["skipped_min_steps"]), (1, 4, 1))
        self.assertTrue(self.opened)
        second = self.counted_sync()
        self.assertEqual(self.opened, [])
        self.assertEqual(
            (second["skipped_unchanged"], second["skipped_filtered"], second["skipped_min_steps"]), (1, 4, 1)
        )

    def test_only_the_changed_conversation_is_read_again(self) -> None:
        self.cfg["filters"]["min_steps"] = 3
        ids = [_create_synthetic_cli_conv(self.gemini) for _ in range(3)]
        self.assertEqual(self.counted_sync()["skipped_min_steps"], 3)
        cid, db = ids[1]
        con = sqlite3.connect(str(db))
        con.execute("INSERT INTO steps VALUES (2, 15, 2, NULL, NULL, 0)")
        con.commit()
        con.close()
        self.assertEqual(self.counted_sync()["created"], 1)
        others = [p for p in self.opened if any(o in p for o, _ in ids if o != cid)]
        self.assertEqual(others, [])

    def test_config_edit_applies_at_once_without_rereading(self) -> None:
        self.cfg["filters"]["exclude_title_regex"] = ["^secret"]
        _create_synthetic_cli_conv(self.gemini, title="secret plan")
        self.assertEqual(self.counted_sync()["skipped_filtered"], 1)
        self.cfg["filters"]["exclude_title_regex"] = []
        self.assertEqual(self.counted_sync()["created"], 1)

    def test_idle_database_is_read_without_a_temporary_copy(self) -> None:
        _cid, db = _create_synthetic_cli_conv(self.gemini)
        con = sqlite3.connect(str(db))
        con.execute("PRAGMA journal_mode=WAL")
        con.close()
        before = sorted(p.name for p in db.parent.iterdir())
        with mock.patch.object(shutil, "copyfile", side_effect=AssertionError("copied")):
            self.assertEqual(sync_mod.inspect_conv_db(db)[0], 2)
            self.assertEqual(sync_mod.count_steps_readonly(db), 2)
            self.assertGreater(sync_mod.read_db_max_timestamp(db), 0)
        self.assertEqual(sorted(p.name for p in db.parent.iterdir()), before)

    def test_result_read_while_the_file_changed_is_discarded(self) -> None:
        _cid, db = _create_synthetic_cli_conv(self.gemini)
        calls: List[int] = []

        def query(con: sqlite3.Connection) -> int:
            n = con.execute("SELECT COUNT(*) FROM steps").fetchone()[0]
            calls.append(n)
            if len(calls) == 1:
                w = sqlite3.connect(str(db))
                w.execute("INSERT INTO steps VALUES (2, 15, 2, NULL, NULL, 0)")
                w.commit()
                w.close()
                os.utime(db, (time.time() + 5, time.time() + 5))
            return n

        self.assertEqual(sync_mod._query_sqlite(db, query, prefix="agy_t_"), 3)
        self.assertEqual(calls, [2, 3])

    def test_too_old_by_mtime_is_skipped_without_reading(self) -> None:
        self.cfg["filters"]["max_age_days"] = 7
        old = time.time() - 30 * 86400
        _cid, db = _create_synthetic_cli_conv(self.gemini, created_sec=int(old))
        os.utime(db, (old, old))
        self.assertEqual(self.counted_sync()["skipped_filtered"], 1)
        self.assertEqual(self.opened, [])

    def test_damaged_database_is_reported_once_and_retried_when_it_changes(self) -> None:
        _cid, db = _create_synthetic_cli_conv(self.gemini)
        good = db.read_bytes()
        db.write_bytes(b"not a database" * 100)
        self.assertEqual(self.counted_sync()["errors"], 1)
        stats = self.counted_sync()
        self.assertEqual((stats["errors"], stats["skipped_unreadable"], self.opened), (0, 1, []))
        db.write_bytes(good)
        self.assertEqual(self.counted_sync()["created"], 1)

    def test_temporary_failures_are_never_remembered(self) -> None:
        self.cfg["filters"]["exclude_title_regex"] = ["^secret"]
        _create_synthetic_cli_conv(self.gemini, title="secret plan")
        real = sync_mod._query_sqlite

        def fail(db_path: Path, *a: Any, **k: Any) -> Any:
            raise sqlite3.OperationalError("database is locked")

        with mock.patch.object(sync_mod, "_query_sqlite", fail):
            self.assertEqual(self.sync(cache=self.cache)["errors"], 1)

        def fail_summaries(db_path: Path, *a: Any, **k: Any) -> Any:
            return (fail if db_path.name == "conversation_summaries.db" else real)(db_path, *a, **k)

        with mock.patch.object(sync_mod, "_query_sqlite", fail_summaries):
            sync_mod.run_sync_pass(
                gemini_dir=self.gemini, do_apply=False, wanted_ids=None, config=self.cfg, cache=self.cache
            )
        self.assertEqual(self.sync(cache=self.cache)["skipped_filtered"], 1, "titles stayed empty")

    def test_cache_forgets_deleted_conversations(self) -> None:
        self.cfg["filters"]["min_steps"] = 9
        _cid, db = _create_synthetic_cli_conv(self.gemini)
        self.sync(cache=self.cache)
        self.assertTrue(self.cache._entries)
        db.unlink()
        self.sync(cache=self.cache)
        self.assertEqual(self.cache._entries, {})


if __name__ == "__main__":
    unittest.main()
