"""An App copy may only be deleted or overwritten while that loses nothing. Synthetic data only."""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Callable, Dict, List, Tuple
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for _p in (ROOT / "scripts", ROOT / "tests"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import cli_to_app_sync as sync_mod  # noqa: E402
from test_cli_to_app_sync import _create_synthetic_cli_conv  # noqa: E402

TYPED = b"typed by the user"


def _add_step(db: Path, idx: int, payload: Any = None) -> None:
    con = sqlite3.connect(str(db))
    try:
        con.execute("INSERT INTO steps VALUES (?,15,2,NULL,?,0)", (idx, payload))
        con.commit()
    finally:
        con.close()


def _payloads(db: Path) -> List[Any]:
    con = sqlite3.connect(str(db))
    try:
        return [r[0] for r in con.execute("SELECT step_payload FROM steps ORDER BY rowid")]
    finally:
        con.close()


class CopyProtectionCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.gemini = Path(tmp.name)
        self.app = self.gemini / "antigravity"
        self.cfg = sync_mod.default_config()
        self.cfg["hot_reload"] = False

    def conv(self, steps: int = 3, **kw: Any) -> Tuple[str, Path]:
        return _create_synthetic_cli_conv(self.gemini, step_count=steps, **kw)

    def sync(self) -> Dict[str, int]:
        stats = sync_mod.run_sync_pass(
            gemini_dir=self.gemini, do_apply=True, wanted_ids=None, config=self.cfg, quiet_noop=True
        )
        return {k: v for k, v in stats.items() if v}

    def action(self, name: str, **params: Any) -> Dict[str, Any]:
        return sync_mod.run_batch_action(action=name, gemini_dir=self.gemini, cfg=self.cfg, params=params)["stats"]

    def import_map(self) -> Dict[str, Any]:
        return sync_mod.load_import_map(self.app / sync_mod.IMPORT_MAP_FILENAME)

    def copy_of(self, cid: str) -> Path:
        return self.app / "conversations" / f"{self.import_map()[cid]['app_uuid']}.db"

    def annotation_of(self, cid: str) -> Path:
        return self.app / "annotations" / f"{self.copy_of(cid).stem}.pbtxt"

    def during_copy(self, hook: Callable[[], None]) -> Any:
        """Run `hook` right after the CLI database was copied, before the copy takes its place."""
        real = sync_mod.sqlite_safe_backup

        def backup(src: Path, dst: Path) -> None:
            real(src, dst)
            if str(dst).endswith(".db.tmp"):
                hook()

        return mock.patch.object(sync_mod, "sqlite_safe_backup", backup)


class DamagedSourceTest(CopyProtectionCase):
    """A copy whose CLI original is damaged or shorter is the last good one."""

    def _damage(self, src: Path, kind: str) -> None:
        data = src.read_bytes()
        if kind == "zeroed":
            src.write_bytes(b"\0" * 4096)
        elif kind == "truncated":
            src.write_bytes(data[: len(data) // 2])
        else:
            con = sqlite3.connect(str(src))
            con.execute("DELETE FROM steps WHERE idx > 0")
            con.commit()
            con.close()

    def test_no_deletion_path_removes_the_copy(self) -> None:
        for kind in ("zeroed", "truncated", "shorter"):
            for action in ("remove_imported", "prune_filtered"):
                with self.subTest(kind=kind, action=action):
                    cid, src = self.conv()
                    self.sync()
                    copy = self.copy_of(cid)
                    self._damage(src, kind)
                    self.cfg["filters"]["min_steps"] = 99  # everything is unwanted for prune_filtered
                    stats = self.action(action, ids=[cid])
                    self.cfg["filters"]["min_steps"] = 1
                    self.assertTrue(copy.exists())
                    self.assertEqual((stats["removed"], stats["protected"], stats["errors"]), (0, 1, 0))
                    src.unlink()

    def test_the_import_cap_does_not_evict_the_copy(self) -> None:
        for kind in ("zeroed", "truncated", "shorter"):
            with self.subTest(kind=kind):
                cid, src = self.conv(created_sec=1_700_000_000)
                self.cfg["filters"]["max_imported_total"] = 1
                self.sync()
                copy = self.copy_of(cid)
                self._damage(src, kind)
                os.utime(src, (1_700_000_100, 1_700_000_100))
                newer, newer_src = self.conv(created_sec=1_790_000_000)
                stats = self.sync()
                self.assertTrue(copy.exists())
                self.assertEqual((stats.get("evicted"), stats.get("skipped_cap")), (None, 1))
                self.assertNotIn(newer, self.import_map())
                for leftover in (src, newer_src, self.app / sync_mod.IMPORT_MAP_FILENAME):
                    leftover.unlink()

    def test_damage_inside_a_still_countable_source_is_found_before_the_removal(self) -> None:
        cid, src = self.conv(steps=2)
        con = sqlite3.connect(str(src))
        con.execute("CREATE TABLE extra (body TEXT)")
        con.executemany("INSERT INTO extra VALUES (?)", [("x" * 500,)] * 200)
        page = con.execute("SELECT rootpage FROM sqlite_master WHERE name='extra'").fetchone()[0]
        size = con.execute("PRAGMA page_size").fetchone()[0]
        con.commit()
        con.close()
        self.sync()
        with open(src, "r+b") as fh:
            fh.seek((page - 1) * size)
            fh.write(b"\xff" * size)
        self.assertEqual(sync_mod.count_steps_readonly(src), 2)
        self.assertEqual(self.action("remove_imported")["protected"], 1)
        self.assertTrue(self.copy_of(cid).exists())

    def test_resorting_never_replaces_a_copy_by_a_shorter_source(self) -> None:
        cid, src = self.conv()
        self.sync()
        self._damage(src, "shorter")
        stats = self.action("apply_sort_to_bottom", sort_to_bottom=True)
        self.assertEqual((stats["updated"], stats["skipped_diverged"]), (0, 1))
        self.assertEqual(len(_payloads(self.copy_of(cid))), 3)


class ChangedMeanwhileTest(CopyProtectionCase):
    """What the user does between the decision and the deletion or replacement counts."""

    def test_bulk_removal_looks_at_each_copy_again(self) -> None:
        changes: Dict[str, Callable[[str], Any]] = {
            "message": lambda cid: _add_step(self.copy_of(cid), 77, TYPED),
            "pin": lambda cid: self.annotation_of(cid).write_text("pinned:true\n", encoding="utf-8"),
            "star": lambda cid: self.annotation_of(cid).write_text("starred:true\n", encoding="utf-8"),
        }
        for name, change in changes.items():
            with self.subTest(change=name):
                ids = [self.conv()[0] for _ in range(3)]
                self.sync()
                last = [cid for cid in self.import_map() if cid in ids][-1]
                copy = self.copy_of(last)
                real, done = sync_mod._remove_app_clone, []

                def remove(*args: Any, **kwargs: Any) -> Any:
                    if not done:
                        done.append(1)
                        change(last)
                    return real(*args, **kwargs)

                with mock.patch.object(sync_mod, "_remove_app_clone", remove):
                    stats = self.action("remove_imported", ids=ids)
                self.assertTrue(copy.exists())
                self.assertEqual((stats["removed"], stats["protected"], stats["kept"]), (2, 1, 1))

    def test_message_typed_during_an_in_place_update_survives(self) -> None:
        cid, src = self.conv()
        self.sync()
        _add_step(src, 3)
        copy = self.copy_of(cid)
        with self.during_copy(lambda: _add_step(copy, 77, TYPED)):
            stats = self.sync()
        self.assertEqual(stats, {"skipped_diverged": 1})
        self.assertIn(TYPED, _payloads(copy))
        self.assertEqual(list(copy.parent.glob("*.tmp*")), [])

    def test_message_typed_while_resorting_survives(self) -> None:
        cid, _src = self.conv()
        self.sync()
        copy = self.copy_of(cid)
        with self.during_copy(lambda: _add_step(copy, 77, TYPED)):
            stats = self.action("apply_sort_to_bottom", sort_to_bottom=True)
        self.assertEqual((stats["updated"], stats["skipped_diverged"], stats["errors"]), (0, 1, 0))
        self.assertIn(TYPED, _payloads(copy))

    def test_annotation_changed_during_an_in_place_update_is_kept(self) -> None:
        cid, src = self.conv()
        self.sync()
        ann = self.annotation_of(cid)
        for name, act in (
            ("update", self.sync),
            ("re-sort", lambda: self.action("apply_sort_to_bottom", sort_to_bottom=True)),
        ):
            with self.subTest(name):
                _add_step(src, 10 + len(_payloads(src)))
                text = f'title:"renamed before {name}"\npinned:true\narchived:true\n'
                with self.during_copy(lambda: ann.write_text(text, encoding="utf-8")):
                    act()
                got = sync_mod.read_pbtxt_metadata(ann)
                self.assertEqual(
                    (got.get("title"), got.get("pinned"), got.get("archived")),
                    (f"renamed before {name}", True, True),
                )
                ann.write_text('title:"plain"\n', encoding="utf-8")
                self.sync()

    def test_annotation_changed_during_a_hot_replace_keeps_the_old_copy(self) -> None:
        cid, src = self.conv()
        self.sync()
        _add_step(src, 3)
        copy, ann = self.copy_of(cid), self.annotation_of(cid)
        self.cfg["hot_reload"] = True
        with mock.patch.object(sync_mod, "has_inherited_ls_env", lambda: True), mock.patch.object(
            sync_mod, "call_conversation_rpc", lambda *_a: (True, {}, "ok")
        ), self.during_copy(lambda: ann.write_text("pinned:true\n", encoding="utf-8")):
            self.assertEqual(self.sync().get("skipped_diverged"), 1)
        self.assertEqual(self.copy_of(cid), copy)
        self.assertTrue(copy.exists())
        self.assertEqual(ann.read_text(encoding="utf-8"), "pinned:true\n")

    def test_archive_request_on_a_damaged_annotation_does_not_strand_the_copy(self) -> None:
        cid, src = self.conv()
        self.sync()
        _add_step(src, 3)
        self.annotation_of(cid).write_bytes(b'title:"\xe6\x9c"\n')
        self.cfg["sort_to_bottom"] = True
        self.assertEqual(self.action("apply_existing", sync_archive=True)["errors"], 0)
        _add_step(src, 4)
        self.assertEqual(self.sync(), {"updated": 1})


class LeftoverCopyTest(CopyProtectionCase):
    """A copy that cannot be deleted right now is remembered instead of piling up."""

    def setUp(self) -> None:
        super().setUp()
        self.cid, self.src = self.conv()
        self.sync()
        self.old = self.copy_of(self.cid)
        _add_step(self.src, 3)
        self.cfg["hot_reload"] = True
        self.answers = {"UpdateConversation": (True, {}, "ok"), "DeleteConversation": (True, {}, "ok")}
        self.busy: List[str] = []  # stems of databases that cannot be deleted; "new" is any but the old
        real_unlink = Path.unlink

        def unlink(path: Path, *args: Any, **kwargs: Any) -> None:
            if path.suffix == ".db" and path.parent.name == "conversations":
                if ("old" if path == self.old else "new") in self.busy:
                    raise PermissionError(13, "in use")
            real_unlink(path, *args, **kwargs)

        for patch in (
            mock.patch.object(sync_mod, "has_inherited_ls_env", lambda: True),
            mock.patch.object(
                sync_mod, "call_conversation_rpc", lambda m, _p: self.answers.get(m, (True, {}, "ok"))
            ),
            mock.patch.object(Path, "unlink", unlink),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def copies(self) -> List[Path]:
        return sorted((self.app / "conversations").glob("*.db"))

    def test_failed_rollback_leaves_one_copy_and_is_repeated(self) -> None:
        for name, act in (("sync", self.sync), ("batch", lambda: self.action("apply_sort_to_bottom", sort_to_bottom=True))):
            with self.subTest(name):
                self.answers["UpdateConversation"] = (False, None, "http_500")
                self.busy = ["new"]
                for _ in range(3):
                    self.assertEqual(act().get("errors"), 1)
                self.assertEqual(len(self.copies()), 2)
                self.busy = []
                act()
                self.assertEqual(self.copies(), [self.old])
                self.assertFalse((self.app / sync_mod.LEFTOVERS_FILENAME).exists())

    def test_leftover_the_user_continued_is_not_deleted(self) -> None:
        self.answers["UpdateConversation"] = (False, None, "http_500")
        self.busy = ["new"]
        self.sync()
        leftover = next(p for p in self.copies() if p != self.old)
        _add_step(leftover, 77, TYPED)
        self.busy = []
        self.sync()
        self.assertIn(TYPED, _payloads(leftover))

    def test_replaced_copy_that_could_not_be_deleted_goes_later(self) -> None:
        self.answers["DeleteConversation"] = (False, None, "http_500")
        self.busy = ["old"]
        brain = self.app / "brain" / self.old.stem
        brain.mkdir(parents=True)
        (brain / "own.md").write_text("App artifact", encoding="utf-8")
        self.assertEqual(self.sync().get("updated"), 1)
        self.assertEqual(len(self.copies()), 2)
        self.assertTrue((brain / "own.md").exists())
        self.busy = []
        self.sync()
        self.assertEqual(self.copies(), [self.copy_of(self.cid)])
        self.assertNotEqual(self.copies(), [self.old])
        self.assertFalse(brain.exists())


class UserContentTest(CopyProtectionCase):
    def test_removal_counts_once_the_database_is_gone(self) -> None:
        """Otherwise an evicted copy would look like one the user deleted, and never come back."""
        cid, _src = self.conv()
        self.sync()
        ann, real_unlink = self.annotation_of(cid), Path.unlink

        def unlink(path: Path, *args: Any, **kwargs: Any) -> None:
            if path == ann:
                raise PermissionError(13, "in use")
            real_unlink(path, *args, **kwargs)

        with mock.patch.object(Path, "unlink", unlink):
            stats = self.action("remove_imported")
        self.assertEqual((stats["removed"], stats["errors"]), (1, 0))

    def test_conversation_rewound_and_continued_in_the_app_is_kept(self) -> None:
        cid, src = self.conv(steps=6)
        self.sync()
        copy = self.copy_of(cid)
        con = sqlite3.connect(str(copy))
        con.execute("DELETE FROM steps WHERE idx >= 3")
        con.commit()
        con.close()
        _add_step(copy, 3, TYPED)
        _add_step(src, 6)
        self.assertEqual(self.sync(), {"skipped_diverged": 1})
        self.assertEqual(self.action("remove_imported")["protected"], 1)
        self.assertIn(TYPED, _payloads(copy))

    def test_artifact_edited_in_the_app_protects_the_copy(self) -> None:
        cid, _src = self.conv(brain_files={"plan.md": "from the CLI"})
        self.sync()
        brain = self.app / "brain" / self.copy_of(cid).stem
        self.assertEqual(self.action("preview_prune", remove_all=True)["protected"], 0)
        (brain / "plan.md.metadata.json").write_text("{}", encoding="utf-8")
        (brain / ".system_generated").mkdir()
        (brain / ".system_generated" / "log.txt").write_text("x", encoding="utf-8")
        self.assertEqual(self.action("preview_prune", remove_all=True)["protected"], 0)
        later = (brain / "plan.md").stat().st_mtime + 60
        (brain / "plan.md").write_text("edited in the App", encoding="utf-8")
        os.utime(brain / "plan.md", (later, later))
        self.assertEqual(self.action("remove_imported")["protected"], 1)
        self.assertEqual((brain / "plan.md").read_text(encoding="utf-8"), "edited in the App")


if __name__ == "__main__":
    unittest.main()
