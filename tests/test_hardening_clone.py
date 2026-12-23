#!/usr/bin/env python3
"""Clone/update hardening: bounded step rewriting, stale WAL handling, temp-file hygiene."""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import tracemalloc
import unittest
from pathlib import Path
from typing import Any, Dict, List, Tuple
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
TESTS_DIR = Path(__file__).resolve().parent
for _p in (SCRIPTS_DIR, TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import cli_to_app_sync as sync_mod  # noqa: E402
import decode_proto_wire as wire_mod  # noqa: E402
from test_cli_to_app_sync import (  # noqa: E402
    _build_step_metadata,
    _build_step_payload,
    _create_synthetic_cli_conv,
)

_LS_ENV_KEYS = ("ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CSRF_TOKEN", "ANTIGRAVITY_LS_CSRF_TOKEN")
YEAR = 365 * 86400


class _GeminiCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agy_clone_")
        self.gemini = Path(self._tmp.name)
        self.app_dir = self.gemini / "antigravity"
        self.cli_dir = self.gemini / "antigravity-cli"
        self.app_dir.mkdir(parents=True)
        self.cli_dir.mkdir(parents=True)
        self._saved_env = {k: os.environ.pop(k, None) for k in _LS_ENV_KEYS}

    def tearDown(self) -> None:
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._tmp.cleanup()

    def _config(self, **overrides: Any) -> Dict[str, Any]:
        cfg = sync_mod.default_config()
        cfg.update(overrides)
        return cfg

    def _import_map(self) -> Dict[str, dict]:
        return sync_mod.load_import_map(self.app_dir / sync_mod.IMPORT_MAP_FILENAME)

    def _app_db(self, cli_uuid: str) -> Path:
        return self.app_dir / "conversations" / f"{self._import_map()[cli_uuid]['app_uuid']}.db"


def _step_first_ts(db: Path) -> List[Tuple[int, int, int]]:
    """[(rowid, metadata field-1 seconds, payload field-5/field-1 seconds)] ordered by rowid."""
    out: List[Tuple[int, int, int]] = []
    con = sqlite3.connect(str(db))
    try:
        for rowid, meta, payload in con.execute("SELECT rowid, metadata, step_payload FROM steps ORDER BY rowid"):
            m_sec = p_sec = 0
            for fn, wt, val in wire_mod.parse_wire_fields(bytes(meta)):
                if fn == 1 and wt == 2:
                    m_sec = wire_mod.parse_protobuf_timestamp(val)[0]  # type: ignore[index]
            for fn, wt, val in wire_mod.parse_wire_fields(bytes(payload)):
                if fn == 5 and wt == 2:
                    for sfn, swt, sval in wire_mod.parse_wire_fields(val):
                        if sfn == 1 and swt == 2:
                            p_sec = wire_mod.parse_protobuf_timestamp(sval)[0]  # type: ignore[index]
            out.append((rowid, m_sec, p_sec))
    finally:
        con.close()
    return out


class StreamingStepRewriteTest(_GeminiCase):
    def test_every_step_is_shifted_exactly_once_across_tiny_batches_and_odd_rowids(self) -> None:
        cid, cli_db = _create_synthetic_cli_conv(self.gemini, created_sec=1_796_000_000, step_count=23)
        con = sqlite3.connect(str(cli_db))
        try:
            # Gaps, a negative rowid and a huge one: keyset paging must not skip or repeat rows.
            con.execute("DELETE FROM steps WHERE idx IN (3, 4, 11)")
            sm = _build_step_metadata(1_796_000_500)
            con.execute(
                "INSERT INTO steps (rowid, idx, step_type, status, metadata, step_payload, step_format) "
                "VALUES (-5, 90, 15, 2, ?, ?, 0)",
                (sm, _build_step_payload(15, sm)),
            )
            sm2 = _build_step_metadata(1_796_000_600)
            con.execute(
                "INSERT INTO steps (rowid, idx, step_type, status, metadata, step_payload, step_format) "
                "VALUES (9000000000000, 91, 15, 2, ?, ?, 0)",
                (sm2, _build_step_payload(15, sm2)),
            )
            con.commit()
        finally:
            con.close()
        source = _step_first_ts(cli_db)
        self.assertEqual(len(source), 22)

        cfg = self._config(sort_to_bottom=True, sort_to_bottom_years=10)
        with mock.patch.object(sync_mod, "STEP_UPDATE_BATCH_ROWS", 3):
            stats = sync_mod.run_sync_pass(gemini_dir=self.gemini, do_apply=True, wanted_ids=None, config=cfg)
        self.assertEqual(stats["created"], 1)
        self.assertEqual(stats["errors"], 0)

        cloned = _step_first_ts(self._app_db(cid))
        self.assertEqual([r for r, _m, _p in cloned], [r for r, _m, _p in source])
        for (rowid, m_src, p_src), (_rowid2, m_dst, p_dst) in zip(source, cloned):
            self.assertEqual(m_src - m_dst, 10 * YEAR, rowid)
            self.assertEqual(p_src - p_dst, 10 * YEAR, rowid)
        # The CLI original is never modified.
        self.assertEqual(_step_first_ts(cli_db), source)

    def test_byte_budget_bounds_memory_for_large_conversations(self) -> None:
        cid, cli_db = _create_synthetic_cli_conv(self.gemini, created_sec=1_796_000_000, step_count=1)
        steps, body = 96, os.urandom(160 * 1024)
        con = sqlite3.connect(str(cli_db))
        try:
            for idx in range(1, steps):
                sm = _build_step_metadata(1_796_000_000 + 10 * idx)
                payload = wire_mod.encode_wire_fields([(1, 0, 15), (5, 2, sm), (14, 2, body)])
                con.execute("INSERT INTO steps VALUES (?, ?, ?, ?, ?, ?)", (idx, 15, 2, sm, payload, 0))
            con.commit()
        finally:
            con.close()
        total_payload = (steps - 1) * len(body)  # ~15 MiB that must be rewritten

        cfg = self._config(sort_to_bottom=True, sort_to_bottom_years=10)
        with mock.patch.object(sync_mod, "STEP_UPDATE_BATCH_BYTES", 1024 * 1024):
            tracemalloc.start()
            try:
                stats = sync_mod.run_sync_pass(gemini_dir=self.gemini, do_apply=True, wanted_ids=None, config=cfg)
                _cur, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
        self.assertEqual(stats["created"], 1)
        self.assertLess(
            peak,
            total_payload // 3,
            f"peak Python heap {peak / 1048576:.1f} MiB for {total_payload / 1048576:.1f} MiB of payloads",
        )
        cloned = _step_first_ts(self._app_db(cid))
        self.assertEqual(len(cloned), steps)
        self.assertTrue(all(m < 1_796_000_000 - 9 * YEAR for _r, m, _p in cloned))

    def test_scan_without_shift_writes_nothing_and_reports_max_timestamp(self) -> None:
        cid, cli_db = _create_synthetic_cli_conv(self.gemini, created_sec=1_796_000_000, step_count=5)
        with mock.patch.object(sync_mod, "STEP_UPDATE_BATCH_ROWS", 2):
            stats = sync_mod.run_sync_pass(
                gemini_dir=self.gemini, do_apply=True, wanted_ids=None, config=self._config(sort_to_bottom=False)
            )
        self.assertEqual(stats["created"], 1)
        self.assertEqual(_step_first_ts(self._app_db(cid)), _step_first_ts(cli_db))


class StaleWalOnInPlaceUpdateTest(_GeminiCase):
    def test_in_place_update_does_not_replay_the_old_clones_wal(self) -> None:
        cid, cli_db = _create_synthetic_cli_conv(self.gemini, created_sec=1_796_000_000, step_count=3)
        cfg = self._config()
        self.assertEqual(
            sync_mod.run_sync_pass(gemini_dir=self.gemini, do_apply=True, wanted_ids=None, config=cfg)["created"], 1
        )
        app_db = self._app_db(cid)
        wal = Path(str(app_db) + "-wal")

        # The App wrote to the clone in WAL mode and died before a checkpoint: a -wal holding
        # valid frames for the *old* database is left behind (no step was added, so the
        # divergence guard has nothing to object to).
        con = sqlite3.connect(str(app_db))
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA wal_autocheckpoint=0")
            con.execute("UPDATE steps SET step_format = 7")
            con.commit()
            stale = wal.read_bytes()
            self.assertGreater(len(stale), 0)
        finally:
            con.close()
        wal.write_bytes(stale)

        # The CLI conversation continues with a lot more content.
        con = sqlite3.connect(str(cli_db))
        try:
            for idx in range(3, 40):
                sm = _build_step_metadata(1_796_000_000 + 10 * (idx + 1))
                payload = wire_mod.encode_wire_fields([(1, 0, 15), (5, 2, sm), (14, 2, b"n" * 3000)])
                con.execute("INSERT INTO steps VALUES (?, ?, ?, ?, ?, ?)", (idx, 15, 2, sm, payload, 0))
            con.commit()
        finally:
            con.close()

        stats = sync_mod.run_sync_pass(gemini_dir=self.gemini, do_apply=True, wanted_ids=None, config=cfg)
        self.assertEqual(stats["updated"], 1, stats)
        self.assertEqual(self._app_db(cid), app_db, "without LS env the clone is updated in place")
        self.assertFalse(wal.exists() and wal.stat().st_size > 0, "stale WAL frames must not survive the swap")

        con = sqlite3.connect(str(app_db))
        try:
            self.assertEqual(con.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(con.execute("SELECT COUNT(*) FROM steps").fetchone()[0], 40)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM steps WHERE step_format = 7").fetchone()[0], 0)
        finally:
            con.close()


class FailedSwapTest(unittest.TestCase):
    def test_old_wal_is_put_back_when_the_swap_fails(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agy_swap_") as td:
            final, new = Path(td) / "a.db", Path(td) / ".a.db.tmp"
            wal = Path(f"{final}-wal")
            for path, content in ((final, b"old"), (new, b"new"), (wal, b"wal of old")):
                path.write_bytes(content)
            real_replace = os.replace

            def denied(src: Any, dst: Any) -> None:
                if str(dst) == str(final):
                    raise PermissionError(13, "sharing violation")
                real_replace(src, dst)

            with mock.patch.object(sync_mod.os, "replace", denied), mock.patch.object(
                sync_mod.time, "sleep", lambda _s: None
            ), self.assertRaises(PermissionError):
                sync_mod._replace_app_db(new, final)
            self.assertEqual((final.read_bytes(), wal.read_bytes()), (b"old", b"wal of old"))


class CloneTempFileTest(_GeminiCase):
    def _tmp_leftovers(self) -> List[str]:
        convs = self.app_dir / "conversations"
        return sorted(p.name for p in convs.iterdir() if ".tmp" in p.name) if convs.exists() else []

    def test_temp_clone_names_are_unique_per_attempt(self) -> None:
        cid, cli_db = _create_synthetic_cli_conv(self.gemini, step_count=2)
        seen: List[str] = []
        real_backup = sync_mod.sqlite_safe_backup

        def spy(src: Path, dst: Path) -> None:
            if dst.parent == self.app_dir / "conversations":
                seen.append(dst.name)
            real_backup(src, dst)

        with mock.patch.object(sync_mod, "sqlite_safe_backup", spy):
            for _ in range(2):
                sync_mod.clone_or_update_conversation(
                    cid,
                    cli_db,
                    self.app_dir,
                    self.cli_dir,
                    None,
                    existing_app_uuid="11111111-2222-3333-4444-555555555555",
                    copy_brain=False,
                    auto_title=True,
                    title_hint="t",
                    uris=[],
                )
        self.assertEqual(len(seen), 2)
        self.assertNotEqual(seen[0], seen[1], "same pid + same uuid must not reuse one temp file")
        self.assertTrue(all(name.startswith(".") and name.endswith(".db.tmp") for name in seen))
        self.assertEqual(self._tmp_leftovers(), [])

    def test_final_swap_retries_transient_sharing_violations(self) -> None:
        cid, _cli_db = _create_synthetic_cli_conv(self.gemini, step_count=2)
        real_replace = os.replace
        state = {"denied": 0}

        def flaky(src: Any, dst: Any) -> None:
            if str(dst).endswith(".db") and state["denied"] < 3:
                state["denied"] += 1
                raise PermissionError(13, "sharing violation")
            real_replace(src, dst)

        with mock.patch.object(sync_mod.os, "replace", flaky), mock.patch.object(
            sync_mod.time, "sleep", lambda _s: None
        ):
            stats = sync_mod.run_sync_pass(gemini_dir=self.gemini, do_apply=True, wanted_ids=None)
        self.assertEqual(state["denied"], 3)
        self.assertEqual(stats["created"], 1, stats)
        self.assertEqual(stats["errors"], 0)
        self.assertTrue(self._app_db(cid).exists())
        self.assertEqual(self._tmp_leftovers(), [])

    def test_persistent_swap_failure_is_reported_and_leaves_no_temp_files(self) -> None:
        _cid, _cli_db = _create_synthetic_cli_conv(self.gemini, step_count=2)
        real_replace = os.replace

        def denied(src: Any, dst: Any) -> None:
            if str(dst).endswith(".db"):
                raise PermissionError(13, "sharing violation")
            real_replace(src, dst)

        with mock.patch.object(sync_mod.os, "replace", denied), mock.patch.object(
            sync_mod.time, "sleep", lambda _s: None
        ):
            stats = sync_mod.run_sync_pass(gemini_dir=self.gemini, do_apply=True, wanted_ids=None)
        self.assertEqual(stats["created"], 0)
        self.assertEqual(stats["errors"], 1)
        self.assertEqual(self._tmp_leftovers(), [])
        self.assertEqual(self._import_map(), {})


if __name__ == "__main__":
    unittest.main()
