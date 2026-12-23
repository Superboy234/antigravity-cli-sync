#!/usr/bin/env python3
"""Snapshot consistency and "never touch the source directory" tests for SQLite conversation DBs."""

from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import List, Optional, Set
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
TESTS_DIR = Path(__file__).resolve().parent
for _p in (SCRIPTS_DIR, TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import cli_to_app_sync as sync_mod  # noqa: E402
from test_cli_to_app_sync import _create_synthetic_cli_conv  # noqa: E402


def _make_wal_db(path: Path, rows: int = 50, payload: int = 2000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE steps (idx INTEGER, metadata BLOB, step_payload BLOB)")
        con.executemany(
            "INSERT INTO steps VALUES (?, NULL, ?)", [(i, b"p" * payload) for i in range(rows)]
        )
        con.commit()
    finally:
        con.close()


def _names(directory: Path) -> Set[str]:
    return {p.name for p in directory.iterdir()}


def _count(db: Path) -> int:
    con = sqlite3.connect(str(db))
    try:
        return int(con.execute("SELECT COUNT(*) FROM steps").fetchone()[0])
    finally:
        con.close()


def _integrity(db: Path) -> str:
    con = sqlite3.connect(str(db))
    try:
        return str(con.execute("PRAGMA integrity_check").fetchone()[0])
    finally:
        con.close()


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agy_snap_")
        self.root = Path(self._tmp.name)
        self.src_dir = self.root / "src"
        self.out_dir = self.root / "out"
        self.out_dir.mkdir(parents=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()


class ReadOnlyUriTest(_Case):
    def test_uri_percent_encodes_reserved_characters(self) -> None:
        uri = sync_mod._sqlite_ro_uri(self.root / "we#ird %41 dir" / "名 稱?.db")
        self.assertTrue(uri.startswith("file:/"))
        self.assertTrue(uri.endswith("?mode=ro"))
        body = uri[len("file:") : -len("?mode=ro")]
        for ch in ("#", "?", " "):
            self.assertNotIn(ch, body)
        self.assertIn("%23", body)
        self.assertIn("%2541", body)

    @unittest.skipUnless(os.name == "nt", "UNC paths are a Windows concept")
    def test_unc_paths_keep_an_empty_authority(self) -> None:
        uri = sync_mod._sqlite_ro_uri(Path(r"\\server\share\dir name\conv.db"))
        self.assertEqual(uri, "file:////server/share/dir%20name/conv.db?mode=ro")

    @unittest.skipUnless(os.name == "nt", "drive letters are a Windows concept")
    def test_mapped_drive_letters_are_not_resolved_to_unc(self) -> None:
        uri = sync_mod._sqlite_ro_uri(Path(r"Z:\some dir\conv.db"))
        self.assertEqual(uri, "file:/Z:/some%20dir/conv.db?mode=ro")

    def test_active_source_under_a_path_with_reserved_characters_is_snapshotted(self) -> None:
        """`#` or `%41` in a profile path used to truncate / rewrite the file: URI."""
        src = self.root / "we#ird %41 dir 名稱" / "conv.db"
        _make_wal_db(src, rows=10)
        writer = sqlite3.connect(str(src))
        try:
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.executemany("INSERT INTO steps VALUES (?, NULL, ?)", [(100 + i, b"w") for i in range(7)])
            writer.commit()  # these rows live only in the -wal file
            self.assertGreater(Path(str(src) + "-wal").stat().st_size, 0)
            dst = self.out_dir / "snap.db"
            sync_mod.sqlite_safe_backup(src, dst)
            self.assertEqual(_count(dst), 17)
            self.assertEqual(_integrity(dst), "ok")
        finally:
            writer.close()


class QuiescentSourceTest(_Case):
    def test_clone_snapshot_creates_nothing_next_to_an_idle_wal_mode_source(self) -> None:
        """A read-only SQLite connection leaves `-wal`/`-shm` behind; the sync then sees the
        conversation as "active" forever. Idle sources must be snapshotted without opening them."""
        src = self.src_dir / "conv.db"
        _make_wal_db(src)
        before = _names(self.src_dir)
        self.assertEqual(before, {"conv.db"})
        src_bytes = src.read_bytes()

        dst = self.out_dir / "snap.db"
        sync_mod.sqlite_safe_backup(src, dst)

        self.assertEqual(_names(self.src_dir), before)
        self.assertEqual(src.read_bytes(), src_bytes)
        self.assertEqual(_count(dst), 50)
        self.assertEqual(_integrity(dst), "ok")

    def test_full_sync_pass_leaves_the_cli_conversations_dir_untouched(self) -> None:
        gemini = self.root / "gemini"
        cid, cli_db = _create_synthetic_cli_conv(gemini, step_count=3)
        con = sqlite3.connect(str(cli_db))
        try:
            con.execute("PRAGMA journal_mode=WAL")
        finally:
            con.close()
        convs = cli_db.parent
        before = _names(convs)
        stats = sync_mod.run_sync_pass(gemini_dir=gemini, do_apply=True, wanted_ids=None)
        self.assertEqual(stats["created"], 1)
        self.assertEqual(_names(convs), before)
        # ...so a second pass still sees an idle, already-imported conversation.
        stats2 = sync_mod.run_sync_pass(gemini_dir=gemini, do_apply=True, wanted_ids=None)
        self.assertEqual(stats2["skipped_active"], 0)
        self.assertEqual(stats2["skipped_unchanged"], 1)

    def test_probes_never_create_files_next_to_the_database(self) -> None:
        src = self.src_dir / "conv.db"
        _make_wal_db(src)
        # An idle connection of another process typically leaves a zero-byte -wal behind.
        Path(str(src) + "-wal").write_bytes(b"")
        before = _names(self.src_dir)
        self.assertEqual(sync_mod.count_steps_readonly(src), 50)
        self.assertEqual(sync_mod.read_db_max_timestamp(src), 0)
        dst = self.out_dir / "snap.db"
        sync_mod.sqlite_safe_backup(src, dst)
        self.assertEqual(_count(dst), 50)
        self.assertEqual(_names(self.src_dir), before)


class StableCopyTest(_Case):
    def test_copy_is_retried_when_the_source_changes_underneath(self) -> None:
        src = self.src_dir / "conv.db"
        _make_wal_db(src, rows=5)
        real_copyfile = shutil.copyfile
        state = {"copies": 0}

        def racing_copyfile(a: object, b: object, **kw: object) -> object:
            result = real_copyfile(a, b, **kw)  # type: ignore[arg-type]
            state["copies"] += 1
            if state["copies"] == 1:
                # A writer commits right after our first copy finished reading.
                con = sqlite3.connect(str(src))
                try:
                    con.execute("PRAGMA journal_mode=DELETE")
                    con.executemany(
                        "INSERT INTO steps VALUES (?, NULL, ?)", [(50 + i, b"n" * 3000) for i in range(40)]
                    )
                    con.commit()
                finally:
                    con.close()
            return result

        dst = self.out_dir / "snap.db"
        with mock.patch.object(sync_mod.shutil, "copyfile", racing_copyfile):
            sync_mod._copy_sqlite_stable(src, dst)
        self.assertGreaterEqual(state["copies"], 2)
        self.assertEqual(_count(dst), 45)
        self.assertEqual(_integrity(dst), "ok")

    def test_gives_up_cleanly_when_the_source_never_settles(self) -> None:
        src = self.src_dir / "conv.db"
        _make_wal_db(src, rows=5)
        real_copyfile = shutil.copyfile

        def always_racing(a: object, b: object, **kw: object) -> object:
            result = real_copyfile(a, b, **kw)  # type: ignore[arg-type]
            with open(src, "ab") as fh:
                fh.write(b"\0" * 4096)
            return result

        dst = self.out_dir / "snap.db"
        with mock.patch.object(sync_mod.shutil, "copyfile", always_racing), mock.patch.object(
            sync_mod.time, "sleep", lambda _s: None
        ):
            with self.assertRaises(sqlite3.OperationalError):
                sync_mod._copy_sqlite_stable(src, dst)
            self.assertFalse(dst.exists(), "a torn copy must not be left for the caller to open")

        ticks = iter(range(1000))
        with mock.patch.object(
            sync_mod, "_sqlite_source_signature", lambda _p: ((next(ticks), 1), None, None)
        ), mock.patch.object(sync_mod.time, "sleep", lambda _s: None):
            self.assertIsNone(sync_mod.count_steps_readonly(src))

    def test_stale_destination_sidecars_are_not_reused(self) -> None:
        src = self.src_dir / "conv.db"
        _make_wal_db(src, rows=5)
        dst = self.out_dir / "snap.db"
        Path(str(dst) + "-wal").write_bytes(b"stale wal from an earlier crash")
        Path(str(dst) + "-shm").write_bytes(b"stale shm")
        sync_mod._copy_sqlite_stable(src, dst)
        self.assertFalse(Path(str(dst) + "-wal").exists())
        self.assertFalse(Path(str(dst) + "-shm").exists())
        self.assertEqual(_count(dst), 5)


class ActiveSourceTest(_Case):
    def test_snapshots_stay_consistent_while_a_writer_commits(self) -> None:
        src = self.src_dir / "conv.db"
        _make_wal_db(src, rows=20, payload=4000)
        stop = threading.Event()
        errors: List[BaseException] = []

        def writer() -> None:
            con = sqlite3.connect(str(src), timeout=10.0)
            try:
                idx = 1000
                while not stop.is_set():
                    con.execute("INSERT INTO steps VALUES (?, NULL, ?)", (idx, b"w" * 4000))
                    con.commit()
                    idx += 1
                    time.sleep(0.001)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                con.close()

        thread = threading.Thread(target=writer)
        thread.start()
        try:
            # Wait until the writer has really produced WAL frames.
            deadline = time.monotonic() + 10
            wal = Path(str(src) + "-wal")
            while time.monotonic() < deadline and not (wal.exists() and wal.stat().st_size > 0):
                time.sleep(0.01)
            last = 0
            for i in range(12):
                dst = self.out_dir / f"snap_{i}.db"
                sync_mod.sqlite_safe_backup(src, dst)
                self.assertEqual(_integrity(dst), "ok")
                n = _count(dst)
                self.assertGreaterEqual(n, last)
                self.assertGreaterEqual(n, 20)
                last = n
            steps, _proj, _uris, _mode, _traj = _inspect(src)
            self.assertGreaterEqual(steps, last)
        finally:
            stop.set()
            thread.join(timeout=20)
        self.assertEqual(errors, [])


def _inspect(src: Path):  # type: ignore[no-untyped-def]
    con = sqlite3.connect(str(src), timeout=10.0)
    try:
        con.execute("CREATE TABLE IF NOT EXISTS trajectory_meta (trajectory_id TEXT, cascade_id TEXT, source INTEGER)")
        con.execute("CREATE TABLE IF NOT EXISTS trajectory_metadata_blob (id INTEGER PRIMARY KEY, data BLOB)")
        con.commit()
    finally:
        con.close()
    return sync_mod.inspect_conv_db(src)


if __name__ == "__main__":
    unittest.main()
