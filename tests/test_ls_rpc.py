#!/usr/bin/env python3
"""Calls to the App's local service: straight to it, and no pile-up while it does not answer."""

from __future__ import annotations

import contextlib
import http.server
import io
import os
import subprocess
import sys
import tempfile
import threading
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


@contextlib.contextmanager
def _server(seen: List[str]) -> Any:
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append(self.headers.get("x-antigravity-csrf-token") or "")
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *_args: Any) -> None:
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield f"127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()


class LocalServiceTest(unittest.TestCase):
    def test_token_never_goes_through_a_proxy(self) -> None:
        # A fresh import, as in a new process: the proxy settings are there from the start.
        code = (
            "import sys; sys.path.insert(0, sys.argv[1]); import cli_to_app_sync as m; "
            "print(m.call_conversation_rpc('UpdateConversation', {})[0])"
        )
        app: List[str] = []
        proxy: List[str] = []
        with _server(app) as app_addr, _server(proxy) as proxy_addr:
            env = {k: v for k, v in os.environ.items() if k.lower() not in ("no_proxy", "http_proxy")}
            env.update(
                HTTP_PROXY=f"http://{proxy_addr}", ANTIGRAVITY_LS_ADDRESS=app_addr, ANTIGRAVITY_CSRF_TOKEN="test-token"
            )
            out = subprocess.run(
                [sys.executable, "-c", code, str(SCRIPTS_DIR)], env=env, capture_output=True, text=True, timeout=60
            )
        self.assertEqual(out.stdout.strip(), "True", out.stderr)
        self.assertEqual((app, proxy), (["test-token"], []))

    def run_pass(self, pending: Dict[str, Any], replies: Any) -> List[str]:
        called: List[str] = []

        def rpc(_method: str, payload: Dict[str, Any]) -> Any:
            called.append(payload["conversationId"])
            return replies(payload["conversationId"])

        env = {"ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:1", "ANTIGRAVITY_CSRF_TOKEN": "test-token"}
        cfg = sync_mod.default_config()
        cfg["hot_reload"] = True
        with tempfile.TemporaryDirectory(prefix="agy_rpc_") as td:
            gemini = Path(td)
            _create_synthetic_cli_conv(gemini)
            with contextlib.redirect_stdout(io.StringIO()):
                sync_mod.run_sync_pass(gemini_dir=gemini, do_apply=True, wanted_ids=None, config=dict(cfg, hot_reload=False))
                convs = gemini / "antigravity" / "conversations"
                for aid in pending:
                    if aid != "gone":
                        (convs / f"{aid}.db").write_bytes(b"")
                with mock.patch.dict(os.environ, env), mock.patch.object(sync_mod, "call_conversation_rpc", rpc):
                    sync_mod.run_sync_pass(
                        gemini_dir=gemini, do_apply=True, wanted_ids=None, config=cfg, pending_hot_reload=pending
                    )
        return called

    def test_unreachable_app_costs_one_timeout_per_pass(self) -> None:
        pending: Dict[str, Any] = {f"c{n}": {} for n in range(5)}
        called = self.run_pass(pending, lambda _cid: (False, None, "err:TimeoutError"))
        self.assertEqual(called, ["c0"])
        self.assertEqual(len(pending), 5, "they are tried again later")
        self.assertEqual(next(iter(pending)), "c1", "one that never answers must not block the others")

    def test_silent_app_costs_one_timeout_however_many_are_imported(self) -> None:
        calls: List[str] = []

        def rpc(method: str, _payload: Dict[str, Any]) -> Any:
            calls.append(method)
            return False, None, "err:TimeoutError"

        env = {"ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:1", "ANTIGRAVITY_CSRF_TOKEN": "test-token"}
        cfg = dict(sync_mod.default_config(), hot_reload=True)
        pending: Dict[str, Any] = {}
        with tempfile.TemporaryDirectory(prefix="agy_rpc_") as td:
            for _ in range(4):
                _create_synthetic_cli_conv(Path(td))
            with mock.patch.dict(os.environ, env), mock.patch.object(
                sync_mod, "call_conversation_rpc", rpc
            ), contextlib.redirect_stdout(io.StringIO()):
                stats = sync_mod.run_sync_pass(
                    gemini_dir=Path(td), do_apply=True, wanted_ids=None, config=cfg, pending_hot_reload=pending
                )
        self.assertEqual((stats["created"], len(calls), len(pending)), (4, 1, 4))

    def test_a_refused_conversation_does_not_block_the_others(self) -> None:
        pending: Dict[str, Any] = {"c0": {}, "gone": {}, "c1": {}}
        called = self.run_pass(pending, lambda cid: (cid == "c1", {}, "ok" if cid == "c1" else "http_500"))
        self.assertEqual(called, ["c0", "c1"])
        self.assertEqual(list(pending), ["c0"], "a copy that no longer exists is forgotten")


if __name__ == "__main__":
    unittest.main()
