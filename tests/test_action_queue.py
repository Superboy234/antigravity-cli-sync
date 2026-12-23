#!/usr/bin/env python3
"""Requests that find the single request file taken wait in a queue directory, in order."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Dict

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import cli_to_app_sync as sync_mod  # noqa: E402


class ActionQueueTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agy_queue_")
        self.gemini = Path(self._tmp.name)
        self.app_dir = self.gemini / "antigravity"
        self.queue = self.app_dir / "cli_sync_action_queue"
        self.queue.mkdir(parents=True)
        self.req_path = self.app_dir / sync_mod.ACTION_REQUEST_FILENAME

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def put(self, path: Path, request_id: str) -> None:
        path.write_text(json.dumps({"action": "sync_now", "request_id": request_id}), encoding="utf-8")

    def put_queued(self, n: int) -> None:
        self.put(self.queue / f"{n:020d}_q{n}.json", f"q{n}")

    def test_requests_are_taken_oldest_first_and_only_once(self) -> None:
        for n in (10, 9, 11):
            self.put_queued(n)
        self.put(self.req_path, "single")
        (self.queue / f"{10:020d}_q10.json").write_bytes(b"\xff{")
        (self.queue / ".half-written.json.tmp").write_bytes(b"{")
        got = []
        for _ in range(4):
            taken = sync_mod.consume_action_request(self.req_path)
            assert taken is not None
            got.append(taken[0]["request_id"] if taken[0] else "error")
        self.assertEqual(got, ["single", "q9", "error", "q11"])
        self.assertIsNone(sync_mod.consume_action_request(self.req_path))
        self.assertEqual([p.name for p in self.queue.iterdir()], [".half-written.json.tmp"])

    def test_daemon_drains_the_queue_without_waiting_for_the_interval(self) -> None:
        """Every result stays findable, although only the last one is `last_action`."""
        wanted = [f"q{n}" for n in range(1, 6)]
        for n in range(1, 6):
            self.put_queued(n)
        with open(self.gemini / "daemon.log", "wb") as log:
            proc = subprocess.Popen(
                [sys.executable, "-u", str(SCRIPTS_DIR / "cli_to_app_sync.py"),
                 "--gemini-dir", str(self.gemini), "--watch", "--interval", "600"],
                stdout=log, stderr=subprocess.STDOUT,
            )
            try:
                status: Dict[str, Any] = {}
                deadline = time.monotonic() + 60
                while time.monotonic() < deadline:
                    try:
                        status = json.loads((self.app_dir / sync_mod.STATUS_FILENAME).read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        pass
                    if (status.get("last_action") or {}).get("request_id") == wanted[-1]:
                        break
                    time.sleep(0.1)
            finally:
                proc.kill()
                proc.wait(timeout=10)
        self.assertEqual([a["request_id"] for a in status.get("recent_actions", [])], wanted)
        self.assertEqual({a["status"] for a in status["recent_actions"]}, {"ok"})


if __name__ == "__main__":
    unittest.main()
