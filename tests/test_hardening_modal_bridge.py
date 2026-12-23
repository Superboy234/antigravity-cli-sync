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
import json
import os
import re
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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


def _read_client_text(conn: socket.socket) -> Optional[Dict[str, Any]]:
    """Read one masked client frame; returns the decoded CDP message (None for control frames)."""

    def _exact(n: int) -> bytes:
        out = bytearray()
        while len(out) < n:
            data = conn.recv(n - len(out))
            if not data:
                raise OSError("client closed")
            out.extend(data)
        return bytes(out)

    b0, b1 = _exact(2)
    n = b1 & 0x7F
    if n == 126:
        n = struct.unpack("!H", _exact(2))[0]
    elif n == 127:
        n = struct.unpack("!Q", _exact(8))[0]
    mask = _exact(4)
    payload = bytes(b ^ mask[i & 3] for i, b in enumerate(_exact(n)))
    if b0 & 0x0F == 0x8:
        raise OSError("client sent close")
    return json.loads(payload.decode("utf-8")) if b0 & 0x0F == 0x1 else None


def _wait_until(predicate: Callable[[], bool], timeout: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class _FakePage:
    """Fake CDP endpoint (`/json/list` + one page WebSocket) with a browser-side view of the tab URL."""

    def __init__(self, url: str = "http://127.0.0.1:{port}/c/1", *, frame_tree: bool = True) -> None:
        self.calls: List[Dict[str, Any]] = []
        self.replies: List[str] = []
        self.frame_tree = frame_tree
        self.list_hits = 0
        self._conns: List[socket.socket] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(16)
        self._srv.settimeout(0.2)
        self.port = int(self._srv.getsockname()[1])
        self.url = url.replace("{port}", str(self.port))
        self.ws_url = f"ws://127.0.0.1:{self.port}/devtools/page/T1"
        self._thread = threading.Thread(target=self._accept, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._srv.close()
        with self._lock:
            for conn in self._conns:
                conn.close()
        self._thread.join(timeout=5)

    def methods(self) -> List[str]:
        return [str(c.get("method")) for c in list(self.calls)]

    def event(self, method: str, params: Dict[str, Any]) -> None:
        data = _frame(0x1, json.dumps({"method": method, "params": params}).encode("utf-8"))
        with self._lock:
            for conn in self._conns:
                try:
                    conn.sendall(data)
                except OSError:
                    pass

    def call_binding(self, method: str, payload: Any = None, req_id: str = "r1") -> None:
        body = json.dumps({"id": req_id, "method": method, "payload": payload})
        self.event("Runtime.bindingCalled", {"name": bridge_mod.BINDING_NAME, "payload": body})

    def reply(self, req_id: str) -> Optional[Dict[str, Any]]:
        for expr in list(self.replies):
            data = json.loads(expr[expr.index("Reply(") + len("Reply(") : -1])
            if data.get("id") == req_id:
                return data
        return None

    def _accept(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            conn.settimeout(60.0)
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        with conn:
            try:
                raw = bytearray()
                while b"\r\n\r\n" not in raw:
                    data = conn.recv(1)
                    if not data:
                        return
                    raw.extend(data)
                m = re.search(rb"Sec-WebSocket-Key: (\S+)", bytes(raw))
                if m is None:
                    self.list_hits += 1
                    target = {
                        "id": "T1",
                        "type": "page",
                        "title": "x",
                        "url": self.url,
                        "webSocketDebuggerUrl": self.ws_url,
                    }
                    body = json.dumps([target]).encode("utf-8")
                    conn.sendall(
                        b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: %d\r\n\r\n" % len(body) + body
                    )
                    return
                accept = base64.b64encode(hashlib.sha1(m.group(1) + bridge_mod.WS_GUID.encode()).digest())
                conn.sendall(
                    b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                    b"Sec-WebSocket-Accept: " + accept + b"\r\n\r\n"
                )
                with self._lock:
                    self._conns.append(conn)
                while not self._stop.is_set():
                    msg = _read_client_text(conn)
                    if msg is None:
                        continue
                    self.calls.append(msg)
                    result = self.answer(msg)
                    if result is not None:
                        reply = json.dumps({"id": msg["id"], "result": result}).encode("utf-8")
                        with self._lock:
                            conn.sendall(_frame(0x1, reply))
            except OSError:
                pass
            finally:
                with self._lock:
                    if conn in self._conns:
                        self._conns.remove(conn)

    def answer(self, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        method, params = msg.get("method"), msg.get("params") or {}
        if method == "Runtime.evaluate":
            expr = str(params.get("expression") or "")
            if expr.startswith("window.__cliSyncBridgeReply &&"):
                self.replies.append(expr)
            return {"result": {"type": "boolean", "value": True}}
        if method == "Page.addScriptToEvaluateOnNewDocument":
            return {"identifier": "script-1"}
        if method == "Page.getFrameTree" and self.frame_tree:
            return {"frameTree": {"frame": {"id": "MAIN", "url": self.url}}}
        return {}


class _BridgeCase(unittest.TestCase):
    def _page(self, *args: Any, **kwargs: Any) -> _FakePage:
        page = _FakePage(*args, **kwargs)
        self.addCleanup(page.stop)
        return page

    def _session(self, page: _FakePage, store: Any = None, **kwargs: Any) -> Any:
        session = bridge_mod.CDPTargetSession("T1", page.ws_url, store, "/* injector */", **kwargs)
        self.addCleanup(session.close, cleanup_dom=False)
        return session

    def _bridge(self, page_port: int, store: Any = None, ui_dir: Path = UI_DIR) -> Any:
        bridge = bridge_mod.SettingsModalBridge(
            store, ui_dir, explicit_cdp_port=page_port, poll_interval=0.2, include_fallback_ports=False
        )
        self.addCleanup(bridge.stop)
        return bridge


class _RecordingStore:
    """Store double: records what reached it and can block inside dispatch_action."""

    def __init__(self) -> None:
        self.dispatched: List[Any] = []
        self.gate = threading.Event()
        self.gate.set()
        self.active = 0
        self.peak = 0
        self._lock = threading.Lock()

    def dispatch_action(self, raw: Any) -> Any:
        with self._lock:
            self.dispatched.append(raw)
            self.active += 1
            self.peak = max(self.peak, self.active)
        self.gate.wait(timeout=60.0)
        with self._lock:
            self.active -= 1
        return 200, {"ok": True, "text": "line\u2028para\u2029end"}


class BridgeSessionBoundsTests(_BridgeCase):
    def test_unanswered_calls_are_bounded_and_forgotten(self) -> None:
        page = self._page()
        session = self._session(page)
        self.assertTrue(session.start())
        page.answer = lambda _msg: None  # type: ignore[method-assign]
        self.assertIsNone(session.call("Runtime.evaluate", {}, timeout=0.1))
        self.assertEqual(len(session._pending), 0)

        # Entries whose waiter is long gone are dropped, and their waiters are woken up.
        stale = threading.Event()
        session._pending[9001] = (stale, [None], time.monotonic() - 1.0)
        session.call("Runtime.evaluate", {}, timeout=0.1)
        self.assertTrue(stale.is_set())
        self.assertEqual(len(session._pending), 0)

        # At the cap a new call is refused at once instead of growing the table.
        for i in range(bridge_mod.MAX_PENDING_CDP_CALLS):
            session._pending[10_000 + i] = (threading.Event(), [None], time.monotonic() + 600.0)
        started = time.monotonic()
        self.assertIsNone(session.call("Test.overflow", {}, timeout=30.0))
        self.assertLess(time.monotonic() - started, 10.0)
        self.assertNotIn("Test.overflow", page.methods())

    def test_call_registered_after_disconnect_returns_at_once(self) -> None:
        page = self._page()
        session = self._session(page)
        self.assertTrue(session.start())
        real_lock = session._msg_lock

        class _DieBeforeLock:
            """The reader notices the disconnect between call()'s liveness check and its registration."""

            def __enter__(self) -> Any:
                session._alive = False
                return real_lock.__enter__()

            def __exit__(self, *exc: Any) -> Any:
                return real_lock.__exit__(*exc)

        page.answer = lambda _msg: None  # type: ignore[method-assign]
        session._msg_lock = _DieBeforeLock()
        started = time.monotonic()
        self.assertIsNone(session.call("Runtime.evaluate", {}, timeout=20.0))
        self.assertLess(time.monotonic() - started, 10.0)
        self.assertEqual(len(session._pending), 0)

    def test_binding_flood_runs_a_bounded_number_of_handlers(self) -> None:
        page, store = self._page(), _RecordingStore()
        session = self._session(page, store)
        self.assertTrue(session.start())
        cap = getattr(bridge_mod, "MAX_CONCURRENT_BINDING_CALLS", 16)
        store.gate.clear()
        try:
            for i in range(cap * 3):
                page.call_binding("dispatch_action", {"n": i}, req_id=f"f{i}")
            self.assertTrue(_wait_until(lambda: store.active >= cap))
            time.sleep(0.5)
            self.assertEqual(store.peak, cap)
        finally:
            store.gate.set()
        # Finished handlers give their slot back.
        self.assertTrue(_wait_until(lambda: len(page.replies) >= cap))

        def _served() -> bool:
            page.call_binding("ping", req_id="again")
            time.sleep(0.05)
            return page.reply("again") is not None

        self.assertTrue(_wait_until(_served))

    def test_oversized_binding_payload_is_refused(self) -> None:
        page, store = self._page(), _RecordingStore()
        session = self._session(page, store)
        self.assertTrue(session.start())
        cap = getattr(bridge_mod, "MAX_BINDING_PAYLOAD_BYTES", 512 * 1024)
        page.call_binding("dispatch_action", "x" * (cap + 1), req_id="big")
        self.assertTrue(_wait_until(lambda: bool(page.replies)))
        self.assertEqual(store.dispatched, [])
        self.assertIn("limit", page.replies[0])

    def test_reply_escapes_js_line_separators(self) -> None:
        page, store = self._page(), _RecordingStore()
        session = self._session(page, store)
        self.assertTrue(session.start())
        page.call_binding("dispatch_action", {}, req_id="sep")
        self.assertTrue(_wait_until(lambda: page.reply("sep") is not None))
        self.assertNotIn("\u2028", page.replies[0])
        self.assertNotIn("\u2029", page.replies[0])
        self.assertEqual(page.reply("sep")["data"]["text"], "line\u2028para\u2029end")  # type: ignore[index]

    def test_concurrent_close_cleans_up_once_and_ends_the_reader(self) -> None:
        page = self._page()
        session = self._session(page)
        self.assertTrue(session.start())
        gate = threading.Barrier(6)

        def _close() -> None:
            gate.wait(timeout=30)
            session.close()

        threads = [threading.Thread(target=_close) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(page.methods().count("Page.removeScriptToEvaluateOnNewDocument"), 1)
        self.assertTrue(_wait_until(lambda: not session._reader_thread.is_alive()))

    def test_target_list_is_bounded(self) -> None:
        page = self._page()
        self.assertEqual(len(bridge_mod.fetch_cdp_targets("127.0.0.1", page.port, timeout=20.0)), 1)
        with mock.patch.object(bridge_mod, "MAX_CDP_TARGETS_BYTES", 40, create=True):
            self.assertEqual(bridge_mod.fetch_cdp_targets("127.0.0.1", page.port, timeout=20.0), [])
        with mock.patch.object(bridge_mod, "MAX_CDP_TARGETS_COUNT", 0, create=True):
            self.assertEqual(bridge_mod.fetch_cdp_targets("127.0.0.1", page.port, timeout=20.0), [])


class BridgeLifecycleTests(_BridgeCase):
    def test_oversized_injector_is_never_injected(self) -> None:
        page = self._page()
        with tempfile.TemporaryDirectory(prefix="agy_bridge_ui_") as td:
            (Path(td) / "settings_modal_injector.js").write_text("/* pad */" * 200, encoding="utf-8")
            with mock.patch.object(bridge_mod, "MAX_INJECTOR_SOURCE_BYTES", 1000, create=True):
                self.assertEqual(self._bridge(page.port, ui_dir=Path(td)).scan_once(), 0)
        self.assertEqual(page.calls, [])

    def test_skip_table_is_pruned(self) -> None:
        bridge = self._bridge(1)
        now = time.monotonic()
        cap = bridge_mod.MAX_SKIPPED_TARGETS
        bridge._skipped_until = {f"old{i}": now - 1 for i in range(50)}
        bridge._skipped_until.update({f"new{i}": now + 1 + i for i in range(cap + 20)})
        with bridge._lock:
            bridge._prune_skipped_locked(now)
        self.assertEqual(len(bridge._skipped_until), cap)
        self.assertNotIn("old0", bridge._skipped_until)
        self.assertNotIn("new0", bridge._skipped_until)

    def test_concurrent_start_runs_one_scanner(self) -> None:
        bridge = self._bridge(1)
        started: List[Any] = []
        gate = threading.Barrier(8)

        class _SlowThread(threading.Thread):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                started.append(self)
                time.sleep(0.05)  # widen the check-then-create window
                super().__init__(*args, **kwargs)

        def _start() -> None:
            gate.wait(timeout=30)
            bridge.start()

        callers = [threading.Thread(target=_start) for _ in range(8)]
        with mock.patch.object(bridge_mod.threading, "Thread", _SlowThread):
            for t in callers:
                t.start()
            for t in callers:
                t.join(timeout=30)
        self.assertEqual(len(started), 1)
        bridge.stop()
        self.assertIsNone(bridge._thread)
        self.assertFalse(started[0].is_alive())

    def test_session_attached_while_stopping_is_closed_again(self) -> None:
        page = self._page()
        bridge = self._bridge(page.port)
        real_start = bridge_mod.CDPTargetSession.start
        sessions: List[Any] = []

        def _start_then_stop(session: Any) -> bool:
            ok = real_start(session)
            sessions.append(session)
            bridge.stop()  # stop() takes its session snapshot before this one is registered
            return ok

        with mock.patch.object(bridge_mod.CDPTargetSession, "start", _start_then_stop):
            self.assertEqual(bridge.scan_once(), 0)
        self.assertEqual(len(sessions), 1)
        self.assertFalse(sessions[0].is_alive, "a session survived stop()")
        self.assertEqual(bridge.scan_once(), 0, "a stopped bridge must not attach again")
        self.assertEqual(len(sessions), 1)


class TargetOriginPolicyTests(_BridgeCase):
    """Only the App's own origins may ever receive the settings binding."""

    ALLOWED = (
        "vscode-file://vscode-app/c:/app/workbench.html",
        "http://127.0.0.1:57309/c/123",
        "https://127.0.0.1:57309/",
        "http://localhost:3000/",
        "http://LOCALHOST:3000/",
        "HTTP://localhost/",
        "http://[::1]:8080/c/1",
    )
    REFUSED = (
        "http://localhost.evil.example/",
        "http://127.0.0.1.evil.example/",
        "https://127.0.0.1.evil.example/login",
        "http://localhostevil.example/",
        "http://localhost@evil.example/",
        "http://127.0.0.1:80@evil.example/",
        "http://user@127.0.0.1:5000/",
        "http://evil.example\\@127.0.0.1/",
        "http://localhost./",
        "http://127.0.0.1./",
        "http://127.0.0.2/",
        "http://[::2]/",
        "http://[::1/",
        "http://localhost:99999/",
        "http://local\thost/",
        "https://evil.example/?u=http://localhost/",
        "file:///c:/x.html",
        "ftp://localhost/",
        "data:text/html,x",
        "about:blank",
        "vscode-file.evil.example/",
        "//localhost/",
        "",
    )

    @staticmethod
    def _target(url: Any) -> Dict[str, Any]:
        ws_url = "ws://127.0.0.1:9333/devtools/page/X"  # only parsed, never connected to
        return {"id": "X", "type": "page", "title": "Home", "url": url, "webSocketDebuggerUrl": ws_url}

    def test_origin_table(self) -> None:
        for url in self.ALLOWED:
            with self.subTest(allowed=url):
                self.assertTrue(bridge_mod.is_candidate_page_target(self._target(url)))
        for url in self.REFUSED + (None, 7):
            with self.subTest(refused=url):
                self.assertFalse(bridge_mod.is_candidate_page_target(self._target(url)))

    def test_well_known_ports_are_only_probed_on_request(self) -> None:
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("AGY_CDP_")}
        with tempfile.TemporaryDirectory(prefix="agy_bridge_home_") as td, mock.patch.dict(os.environ, env, clear=True):
            home = Path(td)
            self.assertEqual(bridge_mod.discover_cdp_ports(home_dir=home, port_files=[]), [])
            self.assertEqual(
                bridge_mod.discover_cdp_ports(home_dir=home, port_files=[], include_fallback_ports=True),
                [("127.0.0.1", 9222), ("127.0.0.1", 9223)],
            )
        self.assertFalse(bridge_mod.SettingsModalBridge(None, UI_DIR).include_fallback_ports)

    def test_discovery_ignores_proxies_and_redirects(self) -> None:
        hits: List[str] = []

        def _serve(name: str, status: int, body: bytes, location: str = "") -> int:
            class _Handler(BaseHTTPRequestHandler):
                def log_message(self, *_args: Any) -> None:
                    return

                def do_GET(self) -> None:  # noqa: N802
                    hits.append(name)
                    self.send_response(status)
                    if location:
                        self.send_header("Location", location)
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(body)

            srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
            thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            thread.start()

            def _stop() -> None:
                srv.shutdown()
                srv.server_close()
                thread.join(timeout=5)

            self.addCleanup(_stop)
            return int(srv.server_address[1])

        forged = json.dumps([self._target("http://127.0.0.1/")]).encode("utf-8")
        elsewhere = _serve("elsewhere", 200, forged)
        proxy = _serve("proxy", 200, forged)
        direct = _serve("direct", 200, b"[]")
        redirecting = _serve("redirecting", 302, b"", f"http://127.0.0.1:{elsewhere}/json/list")

        env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
        env["HTTP_PROXY"] = env["http_proxy"] = f"http://127.0.0.1:{proxy}"
        # urllib caches its global opener with the proxies it saw first; start from a clean one.
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(urllib.request, "_opener", None):
            self.assertEqual(bridge_mod.fetch_cdp_targets("127.0.0.1", direct, timeout=20.0), [])
            self.assertEqual(hits, ["direct"])
        env = {k: v for k, v in env.items() if not k.lower().endswith("_proxy")}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(urllib.request, "_opener", None):
            self.assertEqual(bridge_mod.fetch_cdp_targets("127.0.0.1", redirecting, timeout=20.0), [])
        self.assertEqual(hits, ["direct", "redirecting"])


class TargetRevalidationTests(_BridgeCase):
    """Trust is re-checked per binding call and per navigation, not just once at attach time."""

    EVIL = "http://localhost.evil.example/landing"

    def _attached(self, **page_kwargs: Any) -> Any:
        page, store = self._page(**page_kwargs), _RecordingStore()
        session = self._session(page, store)
        self.assertTrue(session.start())
        page.call_binding("dispatch_action", {"n": "before"}, req_id="before")
        self.assertTrue(_wait_until(lambda: page.reply("before") is not None))
        store.dispatched.clear()
        return page, store, session

    def test_navigation_event_detaches(self) -> None:
        page, store, session = self._attached()
        page.url = self.EVIL
        page.event("Page.frameNavigated", {"frame": {"id": "MAIN", "url": self.EVIL}})
        page.call_binding("dispatch_action", {"n": "after"}, req_id="after")
        self.assertTrue(_wait_until(lambda: not session.is_alive), "still attached to a foreign origin")
        time.sleep(0.3)
        self.assertEqual(store.dispatched, [])
        self.assertIsNone(page.reply("after"))

    def test_same_origin_and_subframe_navigation_stay_attached(self) -> None:
        page, _store, session = self._attached()
        page.url = f"http://127.0.0.1:{page.port}/c/2"
        page.event("Page.frameNavigated", {"frame": {"id": "MAIN", "url": page.url}})
        page.event("Page.frameNavigated", {"frame": {"id": "SUB", "parentId": "MAIN", "url": self.EVIL}})
        page.call_binding("dispatch_action", {}, req_id="after")
        self.assertTrue(_wait_until(lambda: page.reply("after") is not None))
        self.assertTrue(session.is_alive)

    def test_binding_call_is_refused_when_the_url_changed_without_an_event(self) -> None:
        for frame_tree in (True, False):  # False: URL only available from /json/list
            with self.subTest(frame_tree=frame_tree):
                page, store, session = self._attached(frame_tree=frame_tree)
                page.url = self.EVIL
                page.call_binding("dispatch_action", {"n": "after"}, req_id="after")
                self.assertTrue(_wait_until(lambda: not session.is_alive))
                self.assertEqual(store.dispatched, [])
                self.assertIsNone(page.reply("after"))

    def test_unverifiable_url_fails_closed(self) -> None:
        page, store, session = self._attached(frame_tree=False)
        with mock.patch.object(bridge_mod, "fetch_cdp_targets", lambda *_a, **_k: []):
            page.call_binding("dispatch_action", {}, req_id="after")
            self.assertTrue(_wait_until(lambda: not session.is_alive))
        self.assertEqual(store.dispatched, [])

    def test_result_is_not_delivered_to_a_page_that_navigated_meanwhile(self) -> None:
        page, store, session = self._attached()
        store.gate.clear()
        page.call_binding("dispatch_action", {}, req_id="slow")
        self.assertTrue(_wait_until(lambda: store.active == 1))
        page.url = self.EVIL
        store.gate.set()
        self.assertTrue(_wait_until(lambda: not session.is_alive))
        self.assertIsNone(page.reply("slow"), "private data was evaluated into a foreign page")

    def test_page_that_moved_before_attach_never_gets_the_binding(self) -> None:
        page = self._page()
        session = self._session(page)
        page.url = self.EVIL  # navigated between /json/list and the WebSocket attach
        self.assertFalse(session.start())
        self.assertFalse(session.is_alive)
        self.assertNotIn("Runtime.addBinding", page.methods())
        self.assertNotIn("Page.addScriptToEvaluateOnNewDocument", page.methods())

    def test_scan_detaches_a_moved_target_and_reattaches_when_it_returns(self) -> None:
        page = self._page()
        home = page.url
        bridge = self._bridge(page.port, _RecordingStore())
        self.assertEqual(bridge.scan_once(), 1)
        page.url = self.EVIL
        self.assertEqual(bridge.scan_once(), 0)
        self.assertEqual(bridge.attached_target_ids, [])
        page.url = home
        self.assertEqual(bridge.scan_once(), 1)


if __name__ == "__main__":
    unittest.main()
