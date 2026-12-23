#!/usr/bin/env python3
"""--self-check: tells what is wrong, changes nothing, names no conversation."""

from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Dict, Tuple

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
TESTS_DIR = Path(__file__).resolve().parent
for _p in (SCRIPTS_DIR, TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import cli_to_app_sync as sync_mod  # noqa: E402
from test_cli_to_app_sync import _create_synthetic_cli_conv  # noqa: E402


class SelfCheckTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agy_check_")
        self.gemini = Path(self._tmp.name)
        self.app_dir = self.gemini / "antigravity"
        self.cid, self.db = _create_synthetic_cli_conv(self.gemini)
        with contextlib.redirect_stdout(io.StringIO()):
            sync_mod.main(["--gemini-dir", str(self.gemini), "--apply"])

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def check(self) -> Tuple[int, str]:
        """Run the check; whatever it finds, no file may change."""

        def tree() -> Dict[str, Tuple[int, bytes]]:
            return {
                str(p): (p.stat().st_mtime_ns, p.read_bytes()) for p in self.gemini.rglob("*") if p.is_file()
            }

        before = tree()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = sync_mod.main(["--gemini-dir", str(self.gemini), "--self-check"])
        self.assertEqual(tree(), before)
        return code, out.getvalue()

    def test_healthy_setup_without_private_details(self) -> None:
        code, out = self.check()
        self.assertEqual(code, 0, out)
        self.assertIn("1 App copies (limit none), 0 of them without a CLI original, 0 removed", out)
        self.assertIn("newest 1: 1 known, 0 unknown, 0 unreadable now", out)
        rec = json.loads((self.app_dir / sync_mod.IMPORT_MAP_FILENAME).read_text(encoding="utf-8"))[self.cid]
        for private in (self.cid, rec["app_uuid"], rec["title"], str(self.gemini)):
            self.assertNotIn(private, out)

    def test_each_problem_is_reported(self) -> None:
        def changed_format() -> None:
            con = sqlite3.connect(str(self.db))
            con.execute("ALTER TABLE steps RENAME COLUMN step_payload TO payload_v2")
            con.commit()
            con.close()

        def broken_map() -> None:
            (self.app_dir / sync_mod.IMPORT_MAP_FILENAME).write_text("{", encoding="utf-8")
            (self.app_dir / (sync_mod.IMPORT_MAP_FILENAME + ".bak")).unlink()

        def broken_config() -> None:
            (self.app_dir / sync_mod.CONFIG_FILENAME).write_text("{", encoding="utf-8")

        def failing_daemon() -> None:
            (self.app_dir / sync_mod.STATUS_FILENAME).write_text(
                json.dumps({"watching": True, "sync_error": f"cannot open {self.gemini}"}), encoding="utf-8"
            )

        for damage, name in (
            (changed_format, "cli format"), (broken_map, "import map"),
            (broken_config, "config"), (failing_daemon, "daemon"),
        ):
            with self.subTest(name):
                damage()
                code, out = self.check()
                self.assertEqual(code, 1)
                self.assertIn(f"[PROBLEM] {name}:", out)
                self.assertNotIn(str(self.gemini), out)


if __name__ == "__main__":
    unittest.main()
