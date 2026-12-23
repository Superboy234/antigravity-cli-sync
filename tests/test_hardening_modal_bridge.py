#!/usr/bin/env python3
"""Hardening regression tests for scripts/settings_modal_bridge.py.

Everything talks to in-process fake loopback peers bound to port 0 (never to a real
Antigravity instance); the bridge is always created with an explicit port and without
fallback-port scanning. All fixtures are synthetic.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import re
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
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


class _WsPeer:
    """One-connection fake CDP WebSocket endpoint; `script(conn)` runs after the opening handshake."""

    def __init__(self, script: Callable[[socket.socket], None], *, handshake: bool = True) -> None:
        self._script = script
        self._handshake = handshake
        self.stop_event = threading.Event()
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(4)
        self._srv.settimeout(30.0)
        self.port = int(self._srv.getsockname()[1])
        self.url = f"ws://127.0.0.1:{self.port}/devtools/page/T1"
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            conn, _ = self._srv.accept()
        except OSError:
            return
        with conn:
            conn.settimeout(30.0)
            try:
                raw = bytearray()
                while b"\r\n\r\n" not in raw:
                    data = conn.recv(4096)
                    if not data:
                        return
                    raw.extend(data)
                if self._handshake:
                    m = re.search(rb"Sec-WebSocket-Key: (\S+)", bytes(raw))
                    assert m is not None
                    accept = base64.b64encode(hashlib.sha1(m.group(1) + bridge_mod.WS_GUID.encode()).digest())
                    conn.sendall(
                        b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                        b"Sec-WebSocket-Accept: " + accept + b"\r\n\r\n"
                    )
                self._script(conn)
                self.stop_event.wait(timeout=60.0)
            except OSError:
                pass

    def stop(self) -> None:
        self.stop_event.set()
        self._srv.close()
        self._thread.join(timeout=5)


def _frame(opcode: int, payload: bytes = b"", *, fin: bool = True, announce: Optional[int] = None) -> bytes:
    """Unmasked server frame; `announce` lies about the payload length."""
    n = len(payload) if announce is None else announce
    head = bytes([(0x80 if fin else 0) | opcode])
    if n < 126:
        head += bytes([n])
    elif n < 65536:
        head += bytes([126]) + struct.pack("!H", n)
    else:
        head += bytes([127]) + struct.pack("!Q", n)
    return head + payload


class WebSocketClientBoundsTests(unittest.TestCase):
    """The minimal RFC 6455 client survives malformed, endless and slow peers."""

    def _peer(self, script: Callable[[socket.socket], None], **kwargs: Any) -> _WsPeer:
        peer = _WsPeer(script, **kwargs)
        self.addCleanup(peer.stop)
        return peer

    def _client(self, frames: bytes) -> Any:
        peer = self._peer(lambda conn: conn.sendall(frames))
        client = bridge_mod.LoopbackWebSocketClient(peer.url, connect_timeout=30.0)
        client.connect()
        self.addCleanup(client.close)
        return client

    def test_invalid_control_frames_are_rejected(self) -> None:
        for name, frame in (
            ("oversized ping", _frame(0x9, b"x" * 200)),
            ("fragmented ping", _frame(0x9, b"x", fin=False)),
            ("oversized close", _frame(0x8, b"x" * 126)),
        ):
            # A valid text message follows: a client that tolerates the bad frame would return it.
            client = self._client(frame + _frame(0x1, b"after"))
            with self.assertRaisesRegex(ValueError, "control frame", msg=name):
                client.recv_text()

    def test_fragment_flood_is_rejected(self) -> None:
        with mock.patch.object(bridge_mod, "MAX_WS_FRAGMENTS", 16, create=True):
            flood = _frame(0x1, b"a", fin=False) + _frame(0x0, b"", fin=False) * 64 + _frame(0x0, b"z")
            with self.assertRaisesRegex(ValueError, "fragment"):
                self._client(flood).recv_text()
            # Ordinary fragmentation with interleaved control frames still works.
            ok = _frame(0x1, b"he", fin=False) + _frame(0x9, b"hb") + _frame(0x0, b"llo")
            self.assertEqual(self._client(ok).recv_text(), "hello")

    def test_total_size_is_checked_before_the_payload_is_buffered(self) -> None:
        with mock.patch.object(bridge_mod, "MAX_WS_MESSAGE_BYTES", 1000):
            # The last fragment only announces its size; waiting for it would block the reader.
            frames = _frame(0x1, b"a" * 600, fin=False) + _frame(0x0, b"", announce=600)
            client = self._client(frames)
            box: List[BaseException] = []

            def _recv() -> None:
                try:
                    client.recv_text()
                except BaseException as exc:
                    box.append(exc)

            t = threading.Thread(target=_recv, daemon=True)
            t.start()
            t.join(timeout=10.0)
            self.assertFalse(t.is_alive(), "client buffers a fragment that already exceeds the limit")
            self.assertIsInstance(box[0], ValueError)

    def test_failed_handshakes_never_leak_the_socket(self) -> None:
        opened: List[socket.socket] = []
        real_create = socket.create_connection

        def _spy(*args: Any, **kwargs: Any) -> socket.socket:
            sock = real_create(*args, **kwargs)
            opened.append(sock)
            return sock

        silent = self._peer(lambda conn: None, handshake=False)

        def _drip(conn: socket.socket) -> None:
            end = time.monotonic() + 12.0
            while time.monotonic() < end:
                conn.sendall(b"x")
                time.sleep(0.1)

        dripping = self._peer(_drip, handshake=False)
        with mock.patch.object(bridge_mod.socket, "create_connection", _spy):
            for name, peer in (("silent", silent), ("dripping", dripping)):
                client = bridge_mod.LoopbackWebSocketClient(peer.url, connect_timeout=0.5)
                started = time.monotonic()
                with self.assertRaises((TimeoutError, socket.timeout), msg=name):
                    client.connect()
                self.assertLess(time.monotonic() - started, 9.0, f"{name}: no overall handshake deadline")
                self.assertEqual(opened[-1].fileno(), -1, f"{name}: socket left open")
        self.assertEqual(len(opened), 2)

    def test_close_unblocks_a_reader_waiting_on_a_silent_peer(self) -> None:
        client = self._client(b"")
        done = threading.Event()

        def _recv() -> None:
            try:
                client.recv_text()
            except Exception:
                pass
            done.set()

        threading.Thread(target=_recv, daemon=True).start()
        self.assertFalse(done.wait(timeout=1.5), "an idle connection must not look like a failure")
        client.close()
        self.assertTrue(done.wait(timeout=10.0))

    def test_slow_reader_gets_large_frames_intact(self) -> None:
        # The injector source is ~84 KB and the page may be busy: a send that takes longer than the
        # reader's poll interval must not be cut off in the middle of a frame.
        size = 6 * 1024 * 1024
        got = {"n": 0}
        finished = threading.Event()

        def _slow(conn: socket.socket) -> None:
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            time.sleep(2.5)
            want = size + 14  # 2 + 8 length bytes + 4 mask bytes
            while got["n"] < want:
                data = conn.recv(1 << 20)
                if not data:
                    break
                got["n"] += len(data)
            finished.set()

        peer = self._peer(_slow)
        client = bridge_mod.LoopbackWebSocketClient(peer.url, connect_timeout=30.0)
        client.connect()
        self.addCleanup(client.close)
        client.send_text("a" * size)
        self.assertTrue(finished.wait(timeout=30.0))
        self.assertEqual(got["n"], size + 14)

    def test_connection_is_dead_after_a_partially_sent_frame(self) -> None:
        client = self._client(b"")
        real_sock = client._sock
        broken = mock.Mock(wraps=real_sock)
        broken.sendall.side_effect = socket.timeout("timed out")
        client._sock = broken
        with self.assertRaises(OSError):
            client.send_text("half a frame")
        # Continuing on this stream would make the peer misread every following frame.
        with self.assertRaises(ConnectionError):
            client.send_text("next")


if __name__ == "__main__":
    unittest.main()
