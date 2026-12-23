#!/usr/bin/env python3
"""Replacing an App copy must not lose or roll back artifacts; workspace paths keep their root."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
TESTS_DIR = Path(__file__).resolve().parent
for _p in (SCRIPTS_DIR, TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import cli_to_app_sync as sync_mod  # noqa: E402
from test_cli_to_app_sync import _create_synthetic_cli_conv  # noqa: E402


def _write(path: Path, text: str, mtime: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    os.utime(path, (mtime, mtime))


class ReplacedCopyArtifactsTest(unittest.TestCase):
    OLD, NEW = 1_700_000_000, 1_700_000_500

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agy_brain_")
        self.gemini = Path(self._tmp.name)
        self.app_dir = self.gemini / "antigravity"
        self.cli_dir = self.gemini / "antigravity-cli"
        self.app_dir.mkdir()
        self.cid, self.db = _create_synthetic_cli_conv(self.gemini)
        self.cli_brain = self.cli_dir / "brain" / self.cid
        self.old_brain = self.app_dir / "brain" / "old-copy"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def replace_copy(self) -> Path:
        app_uuid = sync_mod.clone_or_update_conversation(
            self.cid, self.db, self.app_dir, self.cli_dir, None, copy_brain=True, auto_title=True,
            title_hint="t", uris=[], is_new_import=False, extra_src_brain=self.old_brain,
        )[0]
        return self.app_dir / "brain" / app_uuid

    def test_newest_version_of_each_file_wins(self) -> None:
        _write(self.cli_brain / "plan.md", "continued in the CLI", self.NEW)
        _write(self.old_brain / "plan.md", "first version", self.OLD)
        _write(self.cli_brain / "notes.md", "from the CLI", self.OLD)
        _write(self.old_brain / "notes.md", "edited in the App", self.NEW)
        _write(self.old_brain / "app-only.md", "only in the App", self.OLD)
        brain = self.replace_copy()
        got = {p.name: p.read_text(encoding="utf-8") for p in brain.iterdir()}
        self.assertEqual(got, {
            "plan.md": "continued in the CLI", "notes.md": "edited in the App", "app-only.md": "only in the App",
        })

    def test_app_artifact_that_cannot_be_copied_stops_the_replacement(self) -> None:
        _write(self.old_brain / "app-only.md", "only in the App", self.OLD)
        real_copy = sync_mod.shutil.copy2

        def flaky(src: Any, dst: Any, **kw: Any) -> Any:
            if str(self.old_brain) in str(src):
                raise PermissionError(13, "in use")
            return real_copy(src, dst, **kw)

        with mock.patch.object(sync_mod.shutil, "copy2", flaky), self.assertRaises(OSError):
            self.replace_copy()
        self.assertEqual([p.name for p in (self.app_dir / "brain").iterdir()], ["old-copy"])
        self.assertEqual(list((self.app_dir / "conversations").iterdir()), [])


class WorkspacePathTest(unittest.TestCase):
    def test_file_uris_and_plain_paths_normalize_alike(self) -> None:
        for uri, path in (
            ("file:///home/me/My%20Repo", "/home/me/my repo"),
            ("/home/me/My Repo/", "/home/me/my repo"),
            ("file:///c%3A/Work/Repo", "c:/work/repo"),
            ("file:///C:/Work/Repo", "c:/work/repo"),
            ("file://c:/Work/Repo", "c:/work/repo"),
            ("C:\\Work\\Repo", "c:/work/repo"),
        ):
            with self.subTest(uri):
                self.assertEqual(sync_mod.normalize_uri_to_path(uri), path)


class GlobCompatibilityTest(unittest.TestCase):
    def test_globs_match_with_and_without_the_leading_slash(self) -> None:
        path = sync_mod.normalize_uri_to_path("file:///home/me/secret-x")
        for pattern in ("home/me/secret*", "/home/me/secret*"):
            self.assertTrue(sync_mod._match_workspace_pattern(path, pattern), pattern)
        self.assertFalse(sync_mod._match_workspace_pattern(path, "me/secret*"))


if __name__ == "__main__":
    unittest.main()
