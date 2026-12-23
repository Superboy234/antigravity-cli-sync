#!/usr/bin/env python3
"""Cross-process behaviour of the daemon's OS file lock and the presence-lock probe."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from typing import List

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import cli_to_app_sync as sync_mod  # noqa: E402

_HOLDER = textwrap.dedent(
    """
    import sys, time
    sys.path.insert(0, sys.argv[1])
    import cli_to_app_sync as m
    lock = m.SingleInstanceLock(__import__("pathlib").Path(sys.argv[2]))
    got = lock.acquire()
    print("ACQUIRED" if got else "BUSY", flush=True)
    if got:
        sys.stdin.readline()   # hold until the parent closes stdin or kills us
    """
)


class SingleInstanceLockCrossProcessTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="agy_lock_")
        # A directory with a space and non-ASCII characters, like real Windows profiles.
        self.lock_path = Path(self._tmp.name) / "鎖 dir" / "cli_sync_watch.lock"
        self._procs: List[subprocess.Popen] = []

    def tearDown(self) -> None:
        for proc in self._procs:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=10)
            for stream in (proc.stdin, proc.stdout):
                if stream is not None:
                    stream.close()
        self._tmp.cleanup()

    def _spawn_holder(self) -> subprocess.Popen:
        proc = subprocess.Popen(
            [sys.executable, "-X", "utf8", "-c", _HOLDER, str(SCRIPTS_DIR), str(self.lock_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        self._procs.append(proc)
        return proc

    def test_second_process_is_excluded_until_the_holder_dies(self) -> None:
        holder = self._spawn_holder()
        assert holder.stdout is not None
        self.assertEqual(holder.stdout.readline().strip(), "ACQUIRED")

        # Same process, second handle: must be refused while the other process holds the lock.
        local = sync_mod.SingleInstanceLock(self.lock_path)
        self.assertFalse(local.acquire())
        self.assertTrue(sync_mod._is_lock_file_held(self.lock_path))

        contender = self._spawn_holder()
        assert contender.stdout is not None
        self.assertEqual(contender.stdout.readline().strip(), "BUSY")

        # A hard kill (how sidecars are stopped on Windows) must release the lock via the OS.
        holder.kill()
        holder.wait(timeout=10)
        self.assertTrue(local.acquire(wait_seconds=10.0, poll_interval=0.05))
        try:
            self.assertFalse(sync_mod.SingleInstanceLock(self.lock_path).acquire())
        finally:
            local.release()
        self.assertFalse(sync_mod._is_lock_file_held(self.lock_path))

    def test_probe_reports_free_for_missing_or_unlocked_files(self) -> None:
        self.assertFalse(sync_mod._is_lock_file_held(self.lock_path))
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self.lock_path.write_bytes(b"")
        self.assertFalse(sync_mod._is_lock_file_held(self.lock_path))
        # The probe must not leave a lock behind.
        lock = sync_mod.SingleInstanceLock(self.lock_path)
        self.assertTrue(lock.acquire())
        lock.release()

    def test_release_is_idempotent_and_lock_is_reacquirable(self) -> None:
        lock = sync_mod.SingleInstanceLock(self.lock_path)
        self.assertTrue(lock.acquire())
        lock.release()
        lock.release()
        self.assertTrue(lock.acquire())
        lock.release()

    def test_context_manager_acquires_and_releases(self) -> None:
        with sync_mod.SingleInstanceLock(self.lock_path):
            self.assertFalse(sync_mod.SingleInstanceLock(self.lock_path).acquire())
        other = sync_mod.SingleInstanceLock(self.lock_path)
        self.assertTrue(other.acquire())
        other.release()

    def test_context_manager_times_out_when_held_elsewhere(self) -> None:
        holder = self._spawn_holder()
        assert holder.stdout is not None
        self.assertEqual(holder.stdout.readline().strip(), "ACQUIRED")
        lock = sync_mod.SingleInstanceLock(self.lock_path)
        real_acquire = lock.acquire
        lock.acquire = lambda **_kw: real_acquire(wait_seconds=0.3, poll_interval=0.05)  # type: ignore[method-assign]
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            with lock:
                self.fail("lock must not be acquired while another process holds it")
        self.assertLess(time.monotonic() - started, 5.0)

    @unittest.skipUnless(os.name == "nt", "Win32 prototypes only exist on Windows")
    def test_win32_lock_apis_have_explicit_prototypes(self) -> None:
        from ctypes import wintypes

        k32 = sync_mod._get_win32_kernel32()
        self.assertIs(k32, sync_mod._get_win32_kernel32())
        for name in ("CreateFileW", "LockFileEx", "UnlockFileEx", "CloseHandle"):
            self.assertIsNotNone(getattr(k32, name).argtypes, name)
        self.assertIs(k32.CreateFileW.restype, wintypes.HANDLE)
        self.assertIs(k32.LockFileEx.argtypes[0], wintypes.HANDLE)
        self.assertIs(k32.CloseHandle.argtypes[0], wintypes.HANDLE)


if __name__ == "__main__":
    unittest.main()
