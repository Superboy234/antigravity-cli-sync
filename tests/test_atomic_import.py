#!/usr/bin/env python3
"""Importing or updating one conversation either happens completely or leaves nothing behind."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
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
from test_cli_to_app_sync import _create_synthetic_cli_conv  # noqa: E402

_LS_ENV_KEYS = ("ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CSRF_TOKEN", "ANTIGRAVITY_LS_CSRF_TOKEN")


class AtomicImportTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agy_atom_")
        self.gemini = Path(self._tmp.name)
        self.app_dir = self.gemini / "antigravity"
        self.cli_dir = self.gemini / "antigravity-cli"
        self._saved = {k: os.environ.pop(k, None) for k in _LS_ENV_KEYS}

    def tearDown(self) -> None:
        for k, v in self._saved.items():
            if v is not None:
                os.environ[k] = v
        self._tmp.cleanup()

    def sync(self) -> Dict[str, int]:
        with contextlib.redirect_stdout(io.StringIO()):
            return sync_mod.run_sync_pass(
                gemini_dir=self.gemini,
                do_apply=True,
                wanted_ids=None,
                config=sync_mod.default_config(),
                pending_hot_reload={},
            )

    def map(self) -> Dict[str, Any]:
        path = self.app_dir / sync_mod.IMPORT_MAP_FILENAME
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def app_files(self) -> List[str]:
        """Every conversation, annotation and brain file in the App store."""
        return sorted(
            str(p.relative_to(self.app_dir))
            for sub in ("conversations", "annotations", "brain")
            for p in (self.app_dir / sub).rglob("*")
            if p.is_file()
        )

    def app_dbs(self) -> List[str]:
        return [f for f in self.app_files() if f.endswith(".db")]

    def cli_annotation(self, cid: str, raw: bytes) -> None:
        path = self.cli_dir / "annotations" / f"{cid}.pbtxt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)

    def continue_in_cli(self, db: Path, idx: int) -> None:
        con = sqlite3.connect(str(db))
        con.execute("INSERT INTO steps VALUES (?, 15, 2, NULL, NULL, 0)", (idx,))
        con.commit()
        con.close()

    def imported(self) -> Tuple[str, Path, Path, Path]:
        cid, cli_db = _create_synthetic_cli_conv(self.gemini, step_count=2)
        self.assertEqual(self.sync()["created"], 1)
        app_uuid = self.map()[cid]["app_uuid"]
        return (
            cid,
            cli_db,
            self.app_dir / "conversations" / f"{app_uuid}.db",
            self.app_dir / "annotations" / f"{app_uuid}.pbtxt",
        )

    def attach_ls(self) -> List[str]:
        """A fake App server; DeleteConversation removes the database like the App does."""
        deleted: List[str] = []

        def rpc(method: str, payload: Dict[str, Any]) -> Tuple[bool, Any, str]:
            if method == "DeleteConversation":
                deleted.append(payload["conversationId"])
                (self.app_dir / "conversations" / f"{payload['conversationId']}.db").unlink()
            return True, {}, "ok"

        for name, value in (("call_conversation_rpc", rpc), ("has_inherited_ls_env", lambda: True)):
            patcher = mock.patch.object(sync_mod, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        return deleted

    # -- new import -------------------------------------------------------------------
    def test_damaged_cli_annotation_imports_the_conversation_exactly_once(self) -> None:
        damaged = {
            "cut multi-byte character": 'title:"會議'.encode("utf-8")[:-1],
            "oversized": b'title:"x"\n' + b"#" * (sync_mod.MAX_PBTXT_BYTES + 1),
        }
        for n, (label, raw) in enumerate(damaged.items(), start=1):
            with self.subTest(label):
                cid, _db = _create_synthetic_cli_conv(self.gemini)
                self.cli_annotation(cid, raw)
                stats = [self.sync() for _ in range(3)]
                self.assertEqual([s["created"] for s in stats], [1, 0, 0])
                self.assertEqual([s["errors"] for s in stats], [0, 0, 0])
                self.assertEqual((len(self.app_dbs()), len(self.map())), (n, n))

    def test_failed_import_leaves_nothing_behind(self) -> None:
        cid, _db = _create_synthetic_cli_conv(self.gemini, brain_files={"task.md": "v1"})
        self.cli_annotation(cid, b'title:"t"\n')
        real_write = sync_mod._atomic_write_text
        real_read = sync_mod._read_text_bounded

        def no_annotation_write(path: Path, *a: Any, **k: Any) -> None:
            if path.suffix == ".pbtxt":
                raise PermissionError(13, "locked")
            real_write(path, *a, **k)

        def no_annotation_read(path: Path, **k: Any) -> str:
            if path.suffix == ".pbtxt":
                raise PermissionError(13, "locked")
            return real_read(path, **k)

        for name, fail in (
            ("_atomic_write_text", no_annotation_write),
            ("_read_text_bounded", no_annotation_read),
            ("sync_brain_incremental", mock.Mock(side_effect=OSError("disk full"))),
            ("save_import_map", mock.Mock(side_effect=PermissionError(13, "locked"))),
        ):
            with self.subTest(name), mock.patch.object(sync_mod, name, fail):
                for _ in range(2):
                    self.assertEqual(self.sync()["errors"], 1)
                    self.assertEqual(self.app_files(), [])
        self.assertEqual(self.sync()["created"], 1)
        self.assertEqual(len(self.app_dbs()), 1)

    # -- in-place update --------------------------------------------------------------
    def test_one_failing_tick_does_not_freeze_an_update(self) -> None:
        """The App copy must never be ahead of the map: that looks like the user continued it."""
        real_write = sync_mod._atomic_write_text
        real_read = sync_mod._read_text_bounded
        for name, real in (("_read_text_bounded", real_read), ("_atomic_write_text", real_write)):
            with self.subTest(name):
                cid, cli_db, app_db, ann = self.imported()

                def locked(path: Path, *a: Any, _real: Any = real, _ann: Path = ann, **k: Any) -> Any:
                    if path == _ann:
                        raise PermissionError(13, "sharing violation")
                    return _real(path, *a, **k)

                self.continue_in_cli(cli_db, 2)
                with mock.patch.object(sync_mod, name, locked):
                    self.sync()
                self.assertEqual(self.sync()["skipped_diverged"], 0)
                self.assertEqual((self.map()[cid]["steps"], sync_mod.count_steps_readonly(app_db)), (3, 3))
                self.continue_in_cli(cli_db, 3)
                self.assertEqual(self.sync()["updated"], 1)

    def test_damaged_app_annotation_is_kept_and_does_not_block_updates(self) -> None:
        cid, cli_db, _app_db, ann = self.imported()
        raw = 'title:"會議'.encode("utf-8")[:-1]
        ann.write_bytes(raw)
        self.continue_in_cli(cli_db, 2)
        self.assertEqual((self.sync()["updated"], self.map()[cid]["steps"]), (1, 3))
        self.assertEqual(ann.read_bytes(), raw)

    def test_user_title_survives_an_update(self) -> None:
        _cid, cli_db, _app_db, ann = self.imported()
        ann.write_text('title:"renamed by the user"\npinned:true\n', encoding="utf-8")
        self.continue_in_cli(cli_db, 2)
        self.sync()
        text = ann.read_text(encoding="utf-8")
        self.assertIn("renamed by the user", text)
        self.assertIn("pinned:true", text)

    # -- Hot-Replace ------------------------------------------------------------------
    def test_hot_replace_keeps_the_old_copy_until_the_map_is_saved(self) -> None:
        cid, cli_db, app_db, _ann = self.imported()
        deleted = self.attach_ls()
        self.continue_in_cli(cli_db, 2)
        with mock.patch.object(sync_mod, "save_import_map", side_effect=PermissionError(13, "locked")):
            self.assertEqual(self.sync()["errors"], 1)
        self.assertNotIn(app_db.stem, deleted)
        self.assertEqual(self.app_dbs(), [str(app_db.relative_to(self.app_dir))])
        self.assertEqual(self.sync()["updated"], 1)
        self.assertEqual(deleted[-1], app_db.stem)
        self.assertEqual([Path(f).stem for f in self.app_dbs()], [self.map()[cid]["app_uuid"]])

    def test_message_typed_in_the_app_during_a_hot_replace_is_not_deleted(self) -> None:
        for batch in (False, True):
            with self.subTest(batch=batch):
                cid, cli_db, app_db, _ann = self.imported()
                deleted = self.attach_ls()
                real_clone = sync_mod.clone_or_update_conversation

                def slow_clone(*a: Any, _db: Path = app_db, **k: Any) -> Any:
                    self.continue_in_cli(_db, 77)  # the user sends a message meanwhile
                    return real_clone(*a, **k)

                with mock.patch.object(sync_mod, "clone_or_update_conversation", slow_clone):
                    if batch:
                        with contextlib.redirect_stdout(io.StringIO()):
                            stats = sync_mod.run_batch_action(
                                action="apply_sort_to_bottom",
                                gemini_dir=self.gemini,
                                cfg=sync_mod.default_config(),
                                params={"sort_to_bottom": True, "ids": [cid]},
                            )["stats"]
                    else:
                        self.continue_in_cli(cli_db, 2)
                        stats = self.sync()
                self.assertEqual((stats["updated"], stats["skipped_diverged"]), (0, 1))
                self.assertNotIn(app_db.stem, deleted)
                self.assertTrue(app_db.exists())
                self.assertEqual(self.map()[cid]["app_uuid"], app_db.stem)


if __name__ == "__main__":
    unittest.main()
