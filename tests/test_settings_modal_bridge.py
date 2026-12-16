#!/usr/bin/env python3
"""Automated unit & mock-CDP integration tests for settings_modal_bridge.py and settings_modal_injector.js."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
UI_DIR = REPO_ROOT / "ui"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import settings_modal_bridge as bridge_mod  # noqa: E402
import settings_ui  # noqa: E402


class _MockCDPServer:
    """In-process loopback HTTP (/json/list) + RFC 6455 WebSocket CDP test double."""

    def __init__(self, *, is_host_page: bool = True, send_fragmented_reply: bool = False) -> None:
        self.is_host_page = is_host_page
        self.send_fragmented_reply = send_fragmented_reply
        self.received_methods: List[Tuple[str, Dict[str, Any]]] = []
        self.bridge_replies: List[Dict[str, Any]] = []
        self.received_pongs: List[bytes] = []
        self.cleanup_called = threading.Event()
        self.injected_event = threading.Event()
        self._ws_clients: List[socket.socket] = []
        self._ws_lock = threading.Lock()
        self._sock: Optional[socket.socket] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.port = 0

    def start(self) -> int:
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(8)
        srv.settimeout(0.2)
        self._sock = srv
        self.port = int(srv.getsockname()[1])
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()
        return self.port

    def stop(self) -> None:
        self._stop.set()
        with self._ws_lock:
            for c in self._ws_clients:
                try:
                    c.close()
                except OSError:
                    pass
            self._ws_clients.clear()
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
        if self._thread:
            self._thread.join(timeout=2.0)

    def _accept_loop(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_conn, args=(conn,), daemon=True).start()

    @staticmethod
    def _send_ws_frame(conn: socket.socket, opcode: int, payload: bytes, *, fin: bool = True) -> None:
        hdr = bytearray()
        hdr.append((0x80 if fin else 0x00) | (opcode & 0x0F))
        length = len(payload)
        if length < 126:
            hdr.append(length)
        elif length < 65536:
            hdr.append(126)
            hdr.extend(struct.pack("!H", length))
        else:
            hdr.append(127)
            hdr.extend(struct.pack("!Q", length))
        conn.sendall(bytes(hdr) + payload)

    def send_binding_event(self, payload_obj: Dict[str, Any]) -> None:
        msg = json.dumps(
            {
                "method": "Runtime.bindingCalled",
                "params": {
                    "name": bridge_mod.BINDING_NAME,
                    "payload": json.dumps(payload_obj),
                },
            }
        ).encode("utf-8")
        with self._ws_lock:
            for conn in list(self._ws_clients):
                if self.send_fragmented_reply and len(msg) > 20:
                    mid = len(msg) // 2
                    self._send_ws_frame(conn, 0x1, msg[:mid], fin=False)
                    self._send_ws_frame(conn, 0x9, b"hb")  # Interleaved PING frame
                    self._send_ws_frame(conn, 0x0, msg[mid:], fin=True)
                else:
                    self._send_ws_frame(conn, 0x1, msg, fin=True)

    @staticmethod
    def _read_exact(conn: socket.socket, buf: bytearray, n: int) -> bytes:
        while len(buf) < n:
            chunk = conn.recv(4096)
            if not chunk:
                raise EOFError()
            buf.extend(chunk)
        out = bytes(buf[:n])
        del buf[:n]
        return out

    def _handle_conn(self, conn: socket.socket) -> None:
        try:
            raw = bytearray()
            while b"\r\n\r\n" not in raw:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                raw.extend(chunk)
            sep = raw.index(b"\r\n\r\n")
            hdr_text = raw[:sep].decode("iso-8859-1", errors="replace")
            buf = bytearray(raw[sep + 4 :])
            lines = hdr_text.split("\r\n")
            req_line = lines[0].split(" ")
            path = req_line[1] if len(req_line) >= 2 else "/"
            headers: Dict[str, str] = {}
            for ln in lines[1:]:
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    headers[k.strip().lower()] = v.strip()

            if path == "/json/list":
                targets = [
                    {
                        "id": "DEVTOOLS-1",
                        "type": "page",
                        "title": "DevTools",
                        "url": "devtools://devtools/bundled/inspector.html",
                        "webSocketDebuggerUrl": f"ws://127.0.0.1:{self.port}/devtools/page/DEVTOOLS-1",
                    },
                    {
                        "id": "MAIN-PAGE-1",
                        "type": "page",
                        "title": "Antigravity Workspace",
                        "url": f"http://127.0.0.1:{self.port}/c/test-conv",
                        "webSocketDebuggerUrl": f"ws://127.0.0.1:{self.port}/devtools/page/MAIN-PAGE-1",
                    },
                ]
                body = json.dumps(targets).encode("utf-8")
                resp = (
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode("ascii")
                    + body
                )
                conn.sendall(resp)
                conn.close()
                return

            if headers.get("upgrade", "").lower() == "websocket":
                key = headers.get("sec-websocket-key", "")
                accept = base64.b64encode(
                    hashlib.sha1((key + bridge_mod.WS_GUID).encode("ascii")).digest()
                ).decode("ascii")
                conn.sendall(
                    (
                        "HTTP/1.1 101 Switching Protocols\r\n"
                        "Upgrade: websocket\r\n"
                        "Connection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                    ).encode("ascii")
                )
                with self._ws_lock:
                    self._ws_clients.append(conn)

                while not self._stop.is_set():
                    b0, b1 = self._read_exact(conn, buf, 2)
                    opcode = b0 & 0x0F
                    masked = bool(b1 & 0x80)
                    length = b1 & 0x7F
                    if length == 126:
                        length = struct.unpack("!H", self._read_exact(conn, buf, 2))[0]
                    elif length == 127:
                        length = struct.unpack("!Q", self._read_exact(conn, buf, 8))[0]
                    mask = self._read_exact(conn, buf, 4) if masked else b""
                    payload = self._read_exact(conn, buf, length) if length else b""
                    if masked:
                        payload = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))

                    if opcode == 0x8:
                        break
                    if opcode == 0xA:
                        self.received_pongs.append(payload)
                        continue
                    if opcode != 0x1:
                        continue

                    msg = json.loads(payload.decode("utf-8"))
                    mid = msg.get("id")
                    method = msg.get("method", "")
                    params = msg.get("params") or {}
                    self.received_methods.append((method, params))

                    result: Dict[str, Any] = {}
                    if method == "Runtime.evaluate":
                        expr = str(params.get("expression") or "")
                        if "electronNative" in expr:
                            result = {"result": {"type": "boolean", "value": self.is_host_page}}
                        elif expr.strip().startswith("window.__cliSyncModalCleanup"):
                            self.cleanup_called.set()
                            result = {"result": {"type": "undefined"}}
                        elif expr.strip().startswith("window.__cliSyncBridgeReply &&"):
                            prefix = "window.__cliSyncBridgeReply("
                            idx = expr.index(prefix) + len(prefix)
                            reply_json = expr[idx:-1]
                            self.bridge_replies.append(json.loads(reply_json))
                            result = {"result": {"type": "undefined"}}
                        elif "cli-sync-settings-pane" in expr:
                            self.injected_event.set()
                            result = {"result": {"type": "undefined"}}
                    elif method == "Page.addScriptToEvaluateOnNewDocument":
                        result = {"identifier": "doc-script-1"}

                    reply_bytes = json.dumps({"id": mid, "result": result}).encode("utf-8")
                    self._send_ws_frame(conn, 0x1, reply_bytes, fin=True)
        except Exception:
            pass
        finally:
            with self._ws_lock:
                if conn in self._ws_clients:
                    self._ws_clients.remove(conn)
            try:
                conn.close()
            except OSError:
                pass


class DiscoveryAndValidationTests(unittest.TestCase):
    def test_rejects_non_loopback_urls(self) -> None:
        for bad in (
            "http://192.168.1.5:9222",
            "ws://evil.example:9222/devtools/page/1",
            "https://127.0.0.1:9222",
            "ws://127.0.0.1/no-port",
        ):
            with self.assertRaises(ValueError):
                bridge_mod.validate_loopback_url(bad, allowed_schemes=("http", "ws"))

        ok = bridge_mod.validate_loopback_url("ws://127.0.0.1:9222/devtools/page/1", allowed_schemes=("ws",))
        self.assertEqual(ok.port, 9222)

    def test_jsonc_and_devtools_port_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            port_file = root / "DevToolsActivePort"
            port_file.write_text("57292\n/devtools/browser/abc\n", encoding="utf-8")

            dot = root / ".antigravity"
            dot.mkdir()
            (dot / "argv.json").write_text(
                '// comment with "remote-debugging-port": 1111\n'
                '{\n  /* block comment */\n  "remote-debugging-port": 9333\n}\n',
                encoding="utf-8",
            )

            old_url = os.environ.pop("AGY_CDP_URL", None)
            old_port = os.environ.pop("AGY_CDP_PORT", None)
            try:
                eps = bridge_mod.discover_cdp_ports(
                    home_dir=root,
                    port_files=[port_file],
                    include_fallback_ports=False,
                )
            finally:
                if old_url is not None:
                    os.environ["AGY_CDP_URL"] = old_url
                if old_port is not None:
                    os.environ["AGY_CDP_PORT"] = old_port

            self.assertEqual(eps, [("127.0.0.1", 57292), ("127.0.0.1", 9333)])

    def test_candidate_target_filtering(self) -> None:
        self.assertTrue(
            bridge_mod.is_candidate_page_target(
                {
                    "type": "page",
                    "title": "Workspace",
                    "url": "http://127.0.0.1:57309/c/123",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:57292/devtools/page/1",
                }
            )
        )
        self.assertFalse(
            bridge_mod.is_candidate_page_target(
                {
                    "type": "page",
                    "title": "DevTools",
                    "url": "devtools://devtools/bundled/inspector.html",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:57292/devtools/page/2",
                }
            )
        )
        self.assertFalse(
            bridge_mod.is_candidate_page_target(
                {
                    "type": "page",
                    "title": "External",
                    "url": "https://example.com/",
                    "webSocketDebuggerUrl": "ws://127.0.0.1:57292/devtools/page/3",
                }
            )
        )
        self.assertFalse(
            bridge_mod.is_candidate_page_target(
                {
                    "type": "page",
                    "title": "Bad WS Host",
                    "url": "http://127.0.0.1:57309/",
                    "webSocketDebuggerUrl": "ws://10.0.0.1:57292/devtools/page/4",
                }
            )
        )


class MockCDPBridgeIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.gemini_dir = Path(self._tmp.name) / ".gemini"
        self.app_dir = self.gemini_dir / "antigravity"
        (self.app_dir / "conversations").mkdir(parents=True)
        (self.app_dir / "annotations").mkdir(parents=True)
        (self.gemini_dir / "antigravity-cli" / "conversations").mkdir(parents=True)
        self.store = settings_ui.SettingsStore(
            self.gemini_dir,
            self.app_dir,
            allow_cli_fallback=False,
            sidecar_wait_seconds=0.2,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_attach_inject_bidirectional_rpc_fragmented_ping_and_cleanup(self) -> None:
        mock = _MockCDPServer(is_host_page=True, send_fragmented_reply=True)
        port = mock.start()
        bridge = bridge_mod.SettingsModalBridge(
            self.store,
            UI_DIR,
            app_version=settings_ui.APP_VERSION,
            explicit_cdp_port=port,
            poll_interval=0.5,
            include_fallback_ports=False,
        )
        try:
            attached = bridge.scan_once()
            self.assertEqual(attached, 1)
            self.assertTrue(mock.injected_event.wait(timeout=3.0))
            self.assertEqual(bridge.attached_target_ids, ["MAIN-PAGE-1"])

            methods = [m for m, _ in mock.received_methods]
            self.assertIn("Runtime.addBinding", methods)
            self.assertIn("Page.addScriptToEvaluateOnNewDocument", methods)

            # 1) get_state over fragmented WebSocket frame + interleaved PING/PONG
            mock.send_binding_event({"id": "req-1", "method": "get_state", "payload": {}})
            deadline = time.monotonic() + 3.0
            while len(mock.bridge_replies) < 1 and time.monotonic() < deadline:
                time.sleep(0.03)
            self.assertEqual(len(mock.bridge_replies), 1)
            r1 = mock.bridge_replies[0]
            self.assertEqual(r1["id"], "req-1")
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["data"]["mode"], "settings_modal")
            self.assertEqual(r1["data"]["version"], settings_ui.APP_VERSION)
            self.assertIn(b"hb", mock.received_pongs)

            # 2) save_config persists to disk atomically
            new_cfg = settings_ui.default_config()
            new_cfg["auto_mark_read"] = True
            new_cfg["sort_to_bottom"] = True
            new_cfg["sort_to_bottom_years"] = 14
            mock.send_binding_event({"id": "req-2", "method": "save_config", "payload": new_cfg})
            deadline = time.monotonic() + 3.0
            while len(mock.bridge_replies) < 2 and time.monotonic() < deadline:
                time.sleep(0.03)
            self.assertEqual(len(mock.bridge_replies), 2)
            r2 = mock.bridge_replies[1]
            self.assertTrue(r2["ok"])
            on_disk = json.loads((self.app_dir / "cli_sync_config.json").read_text(encoding="utf-8"))
            self.assertTrue(on_disk["auto_mark_read"])
            self.assertEqual(on_disk["sort_to_bottom_years"], 14)

            # 3) invalid config returns 400 cleanly
            mock.send_binding_event({"id": "req-3", "method": "save_config", "payload": {"interval": 0.01}})
            deadline = time.monotonic() + 3.0
            while len(mock.bridge_replies) < 3 and time.monotonic() < deadline:
                time.sleep(0.03)
            self.assertEqual(len(mock.bridge_replies), 3)
            self.assertFalse(mock.bridge_replies[2]["ok"])
            self.assertEqual(mock.bridge_replies[2]["status"], 400)

            # 4) get_display_timestamps over CDP binding RPC
            (self.app_dir / "conversations" / "app-b1.db").write_bytes(b"db")
            (self.app_dir / "cli_import_map.json").write_text(
                json.dumps(
                    {
                        "cli-b1": {
                            "app_uuid": "app-b1",
                            "sort_to_bottom": True,
                            "source_last_modified_sec": 1796811111,
                        }
                    }
                ),
                encoding="utf-8",
            )
            mock.send_binding_event({"id": "req-4", "method": "get_display_timestamps", "payload": {}})
            deadline = time.monotonic() + 3.0
            while len(mock.bridge_replies) < 4 and time.monotonic() < deadline:
                time.sleep(0.03)
            self.assertEqual(len(mock.bridge_replies), 4)
            r4 = mock.bridge_replies[3]
            self.assertTrue(r4["ok"])
            self.assertTrue(r4["data"]["enabled"])
            self.assertEqual(r4["data"]["map"], {"app-b1": 1796811111})
        finally:
            bridge.stop()
            self.assertTrue(mock.cleanup_called.wait(timeout=2.0))
            methods_after = [m for m, _ in mock.received_methods]
            self.assertIn("Page.removeScriptToEvaluateOnNewDocument", methods_after)
            mock.stop()

    def test_skips_non_antigravity_host_pages(self) -> None:
        mock = _MockCDPServer(is_host_page=False)
        port = mock.start()
        bridge = bridge_mod.SettingsModalBridge(
            self.store,
            UI_DIR,
            explicit_cdp_port=port,
            include_fallback_ports=False,
        )
        try:
            attached = bridge.scan_once()
            self.assertEqual(attached, 0)
            self.assertEqual(bridge.attached_target_ids, [])
            methods = [m for m, _ in mock.received_methods]
            self.assertNotIn("Runtime.addBinding", methods)
            self.assertNotIn("Page.addScriptToEvaluateOnNewDocument", methods)
        finally:
            bridge.stop()
            mock.stop()

    def test_silent_noop_when_no_cdp_available(self) -> None:
        # Allocate an unused ephemeral port and immediately close it
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind(("127.0.0.1", 0))
        unused_port = s.getsockname()[1]
        s.close()

        bridge = bridge_mod.SettingsModalBridge(
            self.store,
            UI_DIR,
            explicit_cdp_port=unused_port,
            include_fallback_ports=False,
        )
        self.assertEqual(bridge.scan_once(), 0)
        bridge.stop()

    def test_injector_js_static_safety_audit(self) -> None:
        src = (UI_DIR / "settings_modal_injector.js").read_text(encoding="utf-8")
        # Allow only the standard W3C SVG XML namespace URI; forbid any external network URL
        self.assertNotRegex(src, r"https?://(?!www\.w3\.org/2000/svg\b)")
        for forbidden in (
            "innerHTML",
            "outerHTML",
            "insertAdjacentHTML",
            "document.write",
            "eval(",
            "new Function",
        ):
            self.assertNotIn(forbidden, src, f"Unsafe DOM/JS sink found: {forbidden}")
        for required_symbol in (
            "get_display_timestamps",
            "formatRelativeTime",
            "restoreAllSidebarTimestamps",
            "preview_prune",
            "prune_filtered",
            "remove_imported",
        ):
            self.assertIn(required_symbol, src, f"Missing expected v1.2 feature symbol: {required_symbol}")


if __name__ == "__main__":
    unittest.main()
