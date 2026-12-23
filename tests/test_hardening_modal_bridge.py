#!/usr/bin/env python3
"""Hardening regression tests for scripts/settings_modal_bridge.py.

Everything talks to in-process fake loopback peers bound to port 0 (never to a real
Antigravity instance); the bridge is always created with an explicit port and without
fallback-port scanning. All fixtures are synthetic.
"""

from __future__ import annotations

import functools
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
UI_DIR = REPO_ROOT / "ui"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import settings_modal_bridge as bridge_mod  # noqa: E402
import settings_ui  # noqa: E402


class BridgeRpcLockTimeoutTests(unittest.TestCase):
    """A busy cross-process config lock must reach the Settings modal as a retryable 503."""

    def test_save_and_reset_report_busy_config_lock_as_503(self) -> None:
        with tempfile.TemporaryDirectory(prefix="agy_bridge_hard_") as td:
            gemini_dir = Path(td) / ".gemini"
            app_dir = gemini_dir / "antigravity"
            app_dir.mkdir(parents=True)
            store = settings_ui.SettingsStore(gemini_dir, app_dir, allow_cli_fallback=False)

            holder = settings_ui.CrossProcessFileLock(store.config_lock_path, wait_seconds=0)
            self.assertTrue(holder.acquire())
            try:
                short_lock: Any = functools.partial(settings_ui.CrossProcessFileLock, wait_seconds=0.25)
                with mock.patch.object(settings_ui, "CrossProcessFileLock", short_lock):
                    for method, payload in (("save_config", settings_ui.default_config()), ("reset_config", None)):
                        status, data = bridge_mod.handle_bridge_rpc(store, method, payload)
                        self.assertEqual(status, 503, f"{method} must not surface a busy lock as a 500")
                        self.assertFalse(data["ok"])
                        self.assertIn("lock", data["error"].lower())
                self.assertFalse(store.config_path.exists())
            finally:
                holder.release()

            status, data = bridge_mod.handle_bridge_rpc(store, "save_config", settings_ui.default_config())
            self.assertEqual(status, 200)
            self.assertTrue(data["ok"])
            status, data = bridge_mod.handle_bridge_rpc(store, "reset_config", None)
            self.assertEqual(status, 200)
            self.assertTrue(data["ok"])


if __name__ == "__main__":
    unittest.main()
