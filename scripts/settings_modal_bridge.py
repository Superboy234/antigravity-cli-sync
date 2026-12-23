#!/usr/bin/env python3
"""Optional zero-dependency CDP bridge mounting CLI Sync Settings into Antigravity's Settings modal.

Architecture & safety guarantees:
- Pure Python 3 standard library (includes a minimal RFC 6455 loopback WebSocket client).
- Strictly loopback-only (`127.0.0.1`, `localhost`, `::1`); non-loopback CDP URLs are rejected.
- Only attaches to vscode-file or exact-loopback pages, and verifies an Antigravity host window
  fingerprint before injecting UI or registering bindings.
- Re-validates the page URL for every binding call and navigation; detaches when it stops matching.
- Uses CDP `Runtime.addBinding` (`__cliSyncBridgeCall`) so the Settings modal communicates
  directly with `SettingsStore` without any cross-origin fetch or iframe CSP issues.
- Fails completely silently with gentle backoff when no CDP port is active (never interrupts
  the standalone or native `sidecar://` Settings Web UI).
- Cleans up its injected DOM, listeners, and `Page.addScriptToEvaluateOnNewDocument` script on stop.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import socket
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

BINDING_NAME = "__cliSyncBridgeCall"
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_WS_MESSAGE_BYTES = 16 * 1024 * 1024  # 16 MiB safety cap
MAX_WS_CONTROL_PAYLOAD_BYTES = 125  # RFC 6455 section 5.5
MAX_WS_FRAGMENTS = 4096
WS_BUF_SHRINK_THRESHOLD = 256 * 1024
# Applies to every socket call. Reads just poll again; for sends it is the budget for one whole frame,
# so it must stay well above the time a busy renderer needs to drain the injector source.
WS_IO_TIMEOUT_SEC = 10.0
MAX_CDP_TARGETS_BYTES = 2 * 1024 * 1024  # 2 MiB safety cap for /json/list
MAX_CDP_TARGETS_COUNT = 256
MAX_PENDING_CDP_CALLS = 256
MAX_CONCURRENT_BINDING_CALLS = 16
MAX_BINDING_PAYLOAD_BYTES = 512 * 1024  # 512 KiB
MAX_INJECTOR_SOURCE_BYTES = 4 * 1024 * 1024  # 4 MiB
MAX_SKIPPED_TARGETS = 512

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

HOST_FINGERPRINT_EXPR = """(() => {
  try {
    const loc = window.location;
    return Boolean(
      (loc && loc.protocol === 'vscode-file:') ||
      (window.__APP_CONFIG__ && window.__APP_CONFIG__.productName === 'antigravity') ||
      (window.electronNative && (
        typeof window.electronNative.setTitleBarOverlay === 'function' ||
        typeof window.electronNative.getZoomLevel === 'function'
      )) ||
      (typeof document !== 'undefined' && document.querySelector &&
        document.querySelector(
          'link[href*="/jetbox.css"], body[data-agy-theme], body[data-newux-theme], [data-testid="settings-button"], [data-testid="settings-sidebar"]'
        ))
    );
  } catch {
    return false;
  }
})()"""


def _is_loopback_host(hostname: Optional[str]) -> bool:
    if not hostname:
        return False
    h = hostname.strip().lower()
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    return h in LOOPBACK_HOSTS


def validate_loopback_url(url: str, *, allowed_schemes: Tuple[str, ...]) -> urllib.parse.ParseResult:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() not in allowed_schemes:
        raise ValueError(f"Unsupported URL scheme {parsed.scheme!r}; expected {allowed_schemes}")
    if not _is_loopback_host(parsed.hostname):
        raise ValueError(f"Only loopback CDP hosts are permitted, got {parsed.hostname!r}")
    if parsed.port is None or not (1 <= parsed.port <= 65535):
        raise ValueError(f"Invalid loopback port in URL: {url!r}")
    return parsed


def is_trusted_page_url(url: Any) -> bool:
    """Return True only for the App's own origins: vscode-file, or http(s) on an exact loopback host.

    The host is compared as a whole. A prefix match would also accept `localhost.evil.example`
    or `127.0.0.1@evil.example`.
    """
    if not isinstance(url, str) or any(ch <= " " or ch in "\\\x7f" for ch in url):
        return False
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname
        parts.port  # raises ValueError when out of range
    except ValueError:
        return False
    if "@" in parts.netloc:
        return False
    if parts.scheme == "vscode-file":
        return True
    return parts.scheme in ("http", "https") and host in LOOPBACK_HOSTS


def extract_jsonc_int_property(raw: str, prop_name: str) -> Optional[int]:
    """Extract an integer property from a JSONC file (stripping // and /* */ comments safely)."""
    cleaned: List[str] = []
    i = 0
    n = len(raw)
    in_str = False
    while i < n:
        ch = raw[i]
        nxt = raw[i + 1] if i + 1 < n else ""
        if in_str:
            cleaned.append(ch)
            if ch == "\\" and i + 1 < n:
                cleaned.append(nxt)
                i += 2
                continue
            if ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            cleaned.append(ch)
            i += 1
            continue
        if ch == "/" and nxt == "/":
            i += 2
            while i < n and raw[i] != "\n":
                i += 1
            continue
        if ch == "/" and nxt == "*":
            i += 2
            while i + 1 < n and not (raw[i] == "*" and raw[i + 1] == "/"):
                i += 1
            i += 2
            continue
        cleaned.append(ch)
        i += 1
    text = "".join(cleaned)
    m = re.search(rf'"{re.escape(prop_name)}"\s*:\s*(\d+)', text)
    if not m:
        return None
    try:
        val = int(m.group(1))
        return val if 1 <= val <= 65535 else None
    except ValueError:
        return None


def read_port_from_devtools_file(port_file: Path) -> Optional[int]:
    try:
        if not port_file.exists():
            return None
        first_line = port_file.read_text(encoding="utf-8", errors="ignore").strip().splitlines()
        if not first_line:
            return None
        port = int(first_line[0].strip())
        return port if 1 <= port <= 65535 else None
    except Exception:
        return None


def _default_devtools_port_files(home_dir: Optional[Path] = None) -> List[Path]:
    home = home_dir or Path.home()
    out: List[Path] = []
    app_names = ("Antigravity", "Antigravity - Insiders")
    if sys.platform == "win32":
        appdata = Path(os.environ.get("APPDATA") or (home / "AppData" / "Roaming"))
        for name in app_names:
            out.append(appdata / name / "DevToolsActivePort")
    elif sys.platform == "darwin":
        for name in app_names:
            out.append(home / "Library" / "Application Support" / name / "DevToolsActivePort")
    else:
        xdg = Path(os.environ.get("XDG_CONFIG_HOME") or (home / ".config"))
        for name in app_names:
            out.append(xdg / name / "DevToolsActivePort")
    return out


def discover_cdp_ports(
    *,
    explicit_cdp_url: Optional[str] = None,
    explicit_cdp_port: Optional[int] = None,
    home_dir: Optional[Path] = None,
    port_files: Optional[Sequence[Path]] = None,
    include_fallback_ports: bool = False,
) -> List[Tuple[str, int]]:
    """Return prioritized deduplicated list of `(loopback_host, port)` CDP endpoints.

    The well-known ports 9222/9223 are opt-in: without a hint from the App they may belong to any
    browser or local process.
    """
    endpoints: List[Tuple[str, int]] = []
    seen: Set[Tuple[str, int]] = set()

    def _add(host: str, port: int) -> None:
        h = host.strip().lower()
        if h.startswith("[") and h.endswith("]"):
            h = h[1:-1]
        if h not in LOOPBACK_HOSTS or not (1 <= port <= 65535):
            return
        key = (h, port)
        if key not in seen:
            seen.add(key)
            endpoints.append(key)

    raw_url = (explicit_cdp_url or os.environ.get("AGY_CDP_URL") or "").strip()
    if raw_url:
        parsed = validate_loopback_url(raw_url, allowed_schemes=("http", "ws"))
        _add(parsed.hostname or "127.0.0.1", int(parsed.port or 0))
        return endpoints

    raw_port = explicit_cdp_port
    if raw_port is None:
        env_p = (os.environ.get("AGY_CDP_PORT") or "").strip()
        if env_p:
            try:
                raw_port = int(env_p)
            except ValueError:
                raw_port = None
    if raw_port is not None:
        if 1 <= int(raw_port) <= 65535:
            _add("127.0.0.1", int(raw_port))
        return endpoints

    for pf in (port_files if port_files is not None else _default_devtools_port_files(home_dir)):
        p = read_port_from_devtools_file(pf)
        if p is not None:
            _add("127.0.0.1", p)

    home = home_dir or Path.home()
    for dot_name in (".antigravity", ".antigravity-insiders"):
        argv_path = home / dot_name / "argv.json"
        try:
            if argv_path.exists():
                p = extract_jsonc_int_property(
                    argv_path.read_text(encoding="utf-8", errors="ignore"),
                    "remote-debugging-port",
                )
                if p is not None:
                    _add("127.0.0.1", p)
        except OSError:
            pass

    if include_fallback_ports and not endpoints:
        _add("127.0.0.1", 9222)
        _add("127.0.0.1", 9223)

    return endpoints


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:
        return None


def fetch_cdp_targets(host: str, port: int, *, timeout: float = 0.6) -> List[Dict[str, Any]]:
    if not _is_loopback_host(host):
        raise ValueError(f"Refusing non-loopback CDP host: {host!r}")
    url_host = f"[{host}]" if ":" in host else host
    url = f"http://{url_host}:{port}/json/list"
    req = urllib.request.Request(url, method="GET")
    # Strictly this loopback endpoint: no HTTP_PROXY / system proxy and no redirects to elsewhere.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _RefuseRedirects)
    try:
        with opener.open(req, timeout=timeout) as resp:
            if resp.status != 200:
                return []
            raw = resp.read(MAX_CDP_TARGETS_BYTES + 1)
            if len(raw) > MAX_CDP_TARGETS_BYTES:
                return []
            data = json.loads(raw.decode("utf-8", errors="replace"))
            if not isinstance(data, list):
                return []
            return [t for t in data[:MAX_CDP_TARGETS_COUNT] if isinstance(t, dict)]
    except Exception:
        return []


def is_candidate_page_target(target: Dict[str, Any]) -> bool:
    """Return True if a CDP target looks like a candidate Antigravity host page."""
    if str(target.get("type") or "") != "page":
        return False
    ws_url = str(target.get("webSocketDebuggerUrl") or "").strip()
    if not ws_url:
        return False
    try:
        validate_loopback_url(ws_url, allowed_schemes=("ws",))
    except ValueError:
        return False

    page_url = str(target.get("url") or "").strip()
    title = str(target.get("title") or "")
    return "Launchpad" not in title and is_trusted_page_url(page_url)


class LoopbackWebSocketClient:
    """Minimal RFC 6455 text WebSocket client restricted strictly to loopback addresses."""

    def __init__(self, ws_url: str, *, connect_timeout: float = 2.0) -> None:
        parsed = validate_loopback_url(ws_url, allowed_schemes=("ws",))
        self.ws_url = ws_url
        self.host = parsed.hostname or "127.0.0.1"
        self.port = int(parsed.port or 0)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        self.path = path
        self.connect_timeout = connect_timeout
        self._sock: Optional[socket.socket] = None
        self._buf = bytearray()
        self._send_lock = threading.Lock()
        self._closed = False

    def connect(self) -> None:
        sock = socket.create_connection((self.host, self.port), timeout=self.connect_timeout)
        try:
            sock.settimeout(self.connect_timeout)
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            host_hdr = f"[{self.host}]:{self.port}" if ":" in self.host else f"{self.host}:{self.port}"
            req = (
                f"GET {self.path} HTTP/1.1\r\n"
                f"Host: {host_hdr}\r\n"
                f"Upgrade: websocket\r\n"
                f"Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                f"Sec-WebSocket-Version: 13\r\n\r\n"
            ).encode("ascii")
            sock.sendall(req)

            raw = bytearray()
            hs_deadline = time.monotonic() + max(2.0, self.connect_timeout * 2.0)
            while b"\r\n\r\n" not in raw:
                if time.monotonic() >= hs_deadline:
                    raise TimeoutError("WebSocket handshake timed out")
                chunk = sock.recv(4096)
                if not chunk:
                    raise ConnectionError("WebSocket handshake closed before header completion")
                raw.extend(chunk)
                if len(raw) > 65536:
                    raise ConnectionError("WebSocket handshake header too large")

            sep = raw.index(b"\r\n\r\n")
            header_text = raw[:sep].decode("iso-8859-1", errors="replace")
            leftover = raw[sep + 4 :]

            lines = header_text.split("\r\n")
            if not lines or " 101 " not in lines[0]:
                raise ConnectionError(f"WebSocket handshake failed: {lines[0] if lines else 'empty'}")

            hdrs: Dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    hdrs[k.strip().lower()] = v.strip()

            expected_accept = base64.b64encode(
                hashlib.sha1((key + WS_GUID).encode("ascii")).digest()
            ).decode("ascii")
            if hdrs.get("sec-websocket-accept") != expected_accept:
                raise ConnectionError("Invalid Sec-WebSocket-Accept in WebSocket handshake")

            sock.settimeout(WS_IO_TIMEOUT_SEC)
        except Exception:
            try:
                sock.close()
            except OSError:
                pass
            raise
        self._sock = sock
        self._buf = bytearray(leftover)
        self._buf_high_water = len(self._buf)
        self._closed = False

    def _read_exact(self, n: int) -> bytes:
        if n == 0:
            return b""
        while len(self._buf) < n:
            if self._closed:
                raise EOFError("WebSocket closed")
            sock = self._sock
            if sock is None:
                raise EOFError("WebSocket closed")
            try:
                chunk = sock.recv(min(65536, max(4096, n - len(self._buf))))
            except socket.timeout:
                continue
            if not chunk:
                raise EOFError("WebSocket peer closed connection")
            self._buf.extend(chunk)
            if len(self._buf) > self._buf_high_water:
                self._buf_high_water = len(self._buf)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        if not self._buf and self._buf_high_water > WS_BUF_SHRINK_THRESHOLD:
            self._buf = bytearray()
            self._buf_high_water = 0
        return out

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        with self._send_lock:
            if self._closed or self._sock is None:
                raise ConnectionError("WebSocket is closed")
            mask = os.urandom(4)
            length = len(payload)
            header = bytearray()
            header.append(0x80 | (opcode & 0x0F))
            if length < 126:
                header.append(0x80 | length)
            elif length < 65536:
                header.append(0x80 | 126)
                header.extend(struct.pack("!H", length))
            else:
                header.append(0x80 | 127)
                header.extend(struct.pack("!Q", length))
            header.extend(mask)
            masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
            try:
                self._sock.sendall(bytes(header) + masked)
            except OSError:
                # Part of the frame may be on the wire already: the stream is unusable from here on.
                self._closed = True
                try:
                    self._sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                raise

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def send_pong(self, payload: bytes = b"") -> None:
        self._send_frame(0xA, payload[:125])

    def recv_text(self) -> Optional[str]:
        """Receive one complete UTF-8 text message, handling fragmentation and control frames."""
        fragments: List[bytes] = []
        collecting_text = False
        total_bytes = 0

        while True:
            b0, b1 = self._read_exact(2)
            fin = bool(b0 & 0x80)
            opcode = b0 & 0x0F
            masked = bool(b1 & 0x80)
            length = b1 & 0x7F

            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]

            if opcode >= 0x8:
                if not fin or length > MAX_WS_CONTROL_PAYLOAD_BYTES:
                    raise ValueError(f"Invalid WebSocket control frame (opcode={opcode}, len={length})")
            elif length > MAX_WS_MESSAGE_BYTES:
                raise ValueError(f"WebSocket frame too large: {length} bytes")
            elif opcode == 0x0 and collecting_text and (total_bytes + length) > MAX_WS_MESSAGE_BYTES:
                raise ValueError(
                    f"Fragmented WebSocket message would exceed max size ({total_bytes + length} bytes)"
                )

            mask_key = self._read_exact(4) if masked else b""
            payload = self._read_exact(length) if length else b""
            if masked:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

            # Control frames may appear interleaved inside fragmented messages
            if opcode == 0x8:  # CLOSE
                try:
                    self._send_frame(0x8, b"")
                except Exception:
                    pass
                self.close()
                return None
            if opcode == 0x9:  # PING
                try:
                    self.send_pong(payload)
                except Exception:
                    pass
                continue
            if opcode == 0xA:  # PONG
                continue

            if opcode == 0x1:  # TEXT
                fragments = [payload]
                total_bytes = len(payload)
                collecting_text = True
                if fin:
                    return payload.decode("utf-8", errors="replace")
            elif opcode == 0x0 and collecting_text:  # CONTINUATION
                if len(fragments) >= MAX_WS_FRAGMENTS:
                    raise ValueError(f"WebSocket message exceeded max fragment count ({MAX_WS_FRAGMENTS})")
                total_bytes += len(payload)
                if total_bytes > MAX_WS_MESSAGE_BYTES:
                    raise ValueError("Fragmented WebSocket message exceeded max size")
                fragments.append(payload)
                if fin:
                    return b"".join(fragments).decode("utf-8", errors="replace")
            else:
                # Ignore binary or unexpected continuation frames
                collecting_text = False
                fragments = []
                total_bytes = 0

    def close(self) -> None:
        with self._send_lock:
            self._closed = True
            sock = self._sock
            self._sock = None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass


def handle_bridge_rpc(
    store: Any,
    method: str,
    payload: Any,
    *,
    app_version: str = "1.3.0",
) -> Tuple[int, Dict[str, Any]]:
    """Execute one SettingsStore operation requested via CDP Runtime.bindingCalled."""
    if method == "ping":
        return 200, {"ok": True, "version": app_version}

    if method == "get_state":
        return 200, store.get_state_payload(mode="settings_modal")

    if method == "save_config":
        try:
            saved, errors = store.save_config(payload)
        except TimeoutError as exc:
            return 503, {"ok": False, "error": str(exc)}
        except OSError as exc:
            return 500, {"ok": False, "error": f"Config not changed: {exc}"}
        if errors or saved is None:
            return 400, {"ok": False, "error": "; ".join(errors), "errors": errors}
        return 200, {"ok": True, "config": saved}

    if method == "reset_config":
        try:
            cfg = store.reset_config()
        except TimeoutError as exc:
            return 503, {"ok": False, "error": str(exc)}
        except OSError as exc:
            return 500, {"ok": False, "error": f"Config not changed: {exc}"}
        return 200, {"ok": True, "config": cfg}

    if method == "get_imported":
        p = payload if isinstance(payload, dict) else {}
        try:
            limit = int(p.get("limit", 100))
        except (TypeError, ValueError):
            limit = 100
        try:
            offset = int(p.get("offset", 0))
        except (TypeError, ValueError):
            offset = 0
        res = store.get_imported_list(
            query=str(p.get("query") or ""),
            project=str(p.get("project") or ""),
            state=str(p.get("state") or ""),
            limit=limit,
            offset=offset,
        )
        return 200, res

    if method == "get_display_timestamps":
        return 200, store.get_display_timestamps_payload()

    if method == "dispatch_action":
        status_code, resp = store.dispatch_action(payload)
        return int(status_code), resp

    return 400, {"ok": False, "error": f"Unsupported bridge method: {method}"}


class CDPTargetSession:
    """Manages one CDP WebSocket connection, UI injection, and bidirectional binding RPC."""

    def __init__(
        self,
        target_id: str,
        ws_url: str,
        store: Any,
        injector_source: str,
        *,
        app_version: str = "1.3.0",
        verify_host: bool = True,
        on_disconnect: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.target_id = target_id
        self.ws_url = ws_url
        self.store = store
        self.injector_source = injector_source
        self.app_version = app_version
        self.verify_host = verify_host
        self.on_disconnect = on_disconnect

        self._ws = LoopbackWebSocketClient(ws_url)
        self._msg_id = 0
        self._msg_lock = threading.Lock()
        self._close_lock = threading.Lock()
        self._pending: Dict[int, Tuple[threading.Event, List[Optional[Dict[str, Any]]], float]] = {}
        self._binding_sem = threading.BoundedSemaphore(MAX_CONCURRENT_BINDING_CALLS)
        self._eval_script_id: Optional[str] = None
        self._alive = False
        self._revoked = False
        self._reader_thread: Optional[threading.Thread] = None

    @property
    def is_alive(self) -> bool:
        return self._alive

    def start(self) -> bool:
        """Connect, verify host fingerprint, register binding, and inject modal UI."""
        self._ws.connect()
        self._alive = True
        self._reader_thread = threading.Thread(
            target=self._read_loop,
            name=f"cli-sync-cdp-{self.target_id[:8]}",
            daemon=True,
        )
        self._reader_thread.start()

        try:
            self.call("Runtime.enable", {})
            self.call("Page.enable", {})

            if self.verify_host:
                probe = self.call(
                    "Runtime.evaluate",
                    {"expression": HOST_FINGERPRINT_EXPR, "returnByValue": True},
                    timeout=3.0,
                )
                is_host = bool(
                    isinstance(probe, dict)
                    and probe.get("result", {}).get("result", {}).get("value") is True
                )
                if not is_host:
                    self.close(cleanup_dom=False)
                    return False

            if not self._verify_page_or_detach():
                return False
            self.call("Runtime.addBinding", {"name": BINDING_NAME})
            add_res = self.call(
                "Page.addScriptToEvaluateOnNewDocument",
                {"source": self.injector_source},
            )
            if isinstance(add_res, dict):
                ident = add_res.get("result", {}).get("identifier")
                if isinstance(ident, str) and ident:
                    self._eval_script_id = ident

            self.call(
                "Runtime.evaluate",
                {"expression": self.injector_source, "returnByValue": False},
                timeout=4.0,
            )
            return self._alive
        except Exception:
            self.close(cleanup_dom=False)
            return False

    def _current_page_url(self) -> Optional[str]:
        """Return the tab's top-level URL as the browser reports it (page script cannot spoof it)."""
        res = self.call("Page.getFrameTree", {}, timeout=2.0)
        node: Any = res
        for key in ("result", "frameTree", "frame", "url"):
            node = node.get(key) if isinstance(node, dict) else None
        if isinstance(node, str) and node:
            return node
        # Unresponsive renderer or no frame tree: ask the browser process instead.
        endpoint = urllib.parse.urlsplit(self.ws_url)
        for tgt in fetch_cdp_targets(endpoint.hostname or "", int(endpoint.port or 0), timeout=2.0):
            if str(tgt.get("id") or "") == self.target_id:
                return str(tgt.get("url") or "")
        return None

    def _verify_page_or_detach(self) -> bool:
        """Re-validate the attached page; detach (fail closed) unless it is still the App's origin."""
        url = None if self._revoked else self._current_page_url()
        if is_trusted_page_url(url) and not self._revoked:
            return True
        self._revoked = True
        self.close(cleanup_dom=False)
        return False

    def _prune_expired_pending_locked(self, now: Optional[float] = None) -> None:
        cur = time.monotonic() if now is None else now
        expired = [rid for rid, (_ev, _slot, deadline) in self._pending.items() if cur >= deadline]
        for rid in expired:
            entry = self._pending.pop(rid, None)
            if entry is not None:
                entry[0].set()

    def call(
        self, method: str, params: Optional[Dict[str, Any]] = None, *, timeout: float = 3.0
    ) -> Optional[Dict[str, Any]]:
        if not self._alive:
            return None
        safe_timeout = max(0.05, float(timeout))
        ev = threading.Event()
        slot: List[Optional[Dict[str, Any]]] = [None]
        now = time.monotonic()
        with self._msg_lock:
            self._prune_expired_pending_locked(now)
            # Checked again under the lock: once the reader has flushed the table nobody would wake us.
            if not self._alive or len(self._pending) >= MAX_PENDING_CDP_CALLS:
                return None
            self._msg_id += 1
            req_id = self._msg_id
            self._pending[req_id] = (ev, slot, now + safe_timeout + 5.0)
        try:
            self._ws.send_text(json.dumps({"id": req_id, "method": method, "params": params or {}}))
        except Exception:
            with self._msg_lock:
                self._pending.pop(req_id, None)
            return None

        ev.wait(timeout=safe_timeout)
        with self._msg_lock:
            self._pending.pop(req_id, None)
        return slot[0]

    def _read_loop(self) -> None:
        try:
            while self._alive:
                raw = self._ws.recv_text()
                if raw is None:
                    break
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict):
                    continue

                if "id" in msg and isinstance(msg["id"], int):
                    with self._msg_lock:
                        waiter = self._pending.pop(msg["id"], None)
                        if len(self._pending) > 32:
                            self._prune_expired_pending_locked()
                    if waiter is not None:
                        ev, slot, _deadline = waiter
                        slot[0] = msg
                        ev.set()
                    continue

                if msg.get("method") == "Page.frameNavigated":
                    params = msg.get("params")
                    frame = params.get("frame") if isinstance(params, dict) else None
                    if (
                        isinstance(frame, dict)
                        and not frame.get("parentId")
                        and not is_trusted_page_url(frame.get("url"))
                    ):
                        # The tab left the App. Dropping the connection also removes our binding and
                        # new-document script. (No CDP calls here: this thread reads their replies.)
                        self._revoked = True
                        break
                    continue

                if (
                    msg.get("method") == "Runtime.bindingCalled"
                    and isinstance(msg.get("params"), dict)
                    and msg["params"].get("name") == BINDING_NAME
                ):
                    raw_payload = str(msg["params"].get("payload") or "")
                    if self._binding_sem.acquire(blocking=False):
                        try:
                            threading.Thread(
                                target=self._handle_binding_call_guarded,
                                args=(raw_payload,),
                                daemon=True,
                            ).start()
                        except Exception:
                            self._binding_sem.release()
        except Exception:
            pass
        finally:
            self._alive = False
            with self._msg_lock:
                for ev, _slot, _deadline in self._pending.values():
                    ev.set()
                self._pending.clear()
            self._ws.close()
            if self.on_disconnect is not None:
                try:
                    self.on_disconnect(self.target_id)
                except Exception:
                    pass

    def _handle_binding_call_guarded(self, raw_payload: str) -> None:
        try:
            self._handle_binding_call(raw_payload)
        finally:
            self._binding_sem.release()

    def _handle_binding_call(self, raw_payload: str) -> None:
        if not self._verify_page_or_detach():
            return
        req_id = ""
        try:
            if len(raw_payload.encode("utf-8", errors="ignore")) > MAX_BINDING_PAYLOAD_BYTES:
                raise ValueError(f"Binding payload exceeds {MAX_BINDING_PAYLOAD_BYTES} bytes limit")
            parsed = json.loads(raw_payload) if raw_payload else {}
            if not isinstance(parsed, dict):
                raise ValueError("Binding payload must be a JSON object")
            req_id = str(parsed.get("id") or "")
            method = str(parsed.get("method") or "")
            payload = parsed.get("payload")
            status_code, data = handle_bridge_rpc(
                self.store, method, payload, app_version=self.app_version
            )
            reply = {
                "id": req_id,
                "ok": 200 <= status_code < 300,
                "status": status_code,
                "data": data,
            }
        except Exception as exc:
            reply = {
                "id": req_id,
                "ok": False,
                "status": 500,
                "data": {"ok": False, "error": str(exc)},
            }

        # Checked again: the action may have taken seconds and the reply can hold private data.
        if not self._alive or not self._verify_page_or_detach():
            return
        reply_js = (
            json.dumps(reply, ensure_ascii=False)
            .replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029")
        )
        expr = f"window.__cliSyncBridgeReply && window.__cliSyncBridgeReply({reply_js})"
        self.call("Runtime.evaluate", {"expression": expr, "returnByValue": False}, timeout=3.0)

    def close(self, *, cleanup_dom: bool = True) -> None:
        with self._close_lock:
            was_alive = self._alive
            eval_script_id = self._eval_script_id
            if cleanup_dom:
                self._eval_script_id = None
            if not was_alive:
                self._ws.close()
                return
            if cleanup_dom:
                try:
                    if eval_script_id:
                        self.call(
                            "Page.removeScriptToEvaluateOnNewDocument",
                            {"identifier": eval_script_id},
                            timeout=1.0,
                        )
                    self.call(
                        "Runtime.evaluate",
                        {
                            "expression": "window.__cliSyncModalCleanup && window.__cliSyncModalCleanup()",
                            "returnByValue": False,
                        },
                        timeout=1.0,
                    )
                except Exception:
                    pass
            self._alive = False
            self._ws.close()
            reader = self._reader_thread
        if reader is not None and reader is not threading.current_thread():
            reader.join(timeout=2.0)


class SettingsModalBridge:
    """Background controller that silently discovers Antigravity CDP targets and attaches."""

    def __init__(
        self,
        store: Any,
        ui_dir: Path,
        *,
        app_version: str = "1.3.0",
        explicit_cdp_url: Optional[str] = None,
        explicit_cdp_port: Optional[int] = None,
        poll_interval: float = 4.0,
        verify_host: bool = True,
        port_files: Optional[Sequence[Path]] = None,
        include_fallback_ports: bool = False,
    ) -> None:
        self.store = store
        self.ui_dir = ui_dir
        self.app_version = app_version
        self.explicit_cdp_url = explicit_cdp_url
        self.explicit_cdp_port = explicit_cdp_port
        self.poll_interval = max(0.2, float(poll_interval))
        self.verify_host = verify_host
        self.port_files = port_files
        self.include_fallback_ports = include_fallback_ports

        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._sessions: Dict[str, CDPTargetSession] = {}
        self._skipped_until: Dict[str, float] = {}
        self._thread: Optional[threading.Thread] = None

    def load_injector_source(self) -> str:
        path = self.ui_dir / "settings_modal_injector.js"
        st = path.stat()
        if st.st_size > MAX_INJECTOR_SOURCE_BYTES:
            raise ValueError(f"Injector source exceeds {MAX_INJECTOR_SOURCE_BYTES} bytes limit")
        raw = path.read_text(encoding="utf-8")
        return raw.replace("__CLI_SYNC_BRIDGE_VERSION__", self.app_version)

    @property
    def attached_target_ids(self) -> List[str]:
        with self._lock:
            return [tid for tid, s in self._sessions.items() if s.is_alive]

    def _on_session_disconnect(self, target_id: str) -> None:
        with self._lock:
            self._sessions.pop(target_id, None)

    def _prune_skipped_locked(self, now: float) -> None:
        expired = [tid for tid, until in self._skipped_until.items() if until <= now]
        for tid in expired:
            self._skipped_until.pop(tid, None)
        if len(self._skipped_until) > MAX_SKIPPED_TARGETS:
            overflow = len(self._skipped_until) - MAX_SKIPPED_TARGETS
            oldest = sorted(self._skipped_until.items(), key=lambda kv: kv[1])[:overflow]
            for tid, _ in oldest:
                self._skipped_until.pop(tid, None)

    def scan_once(self) -> int:
        """Scan loopback CDP endpoints once and attach to any eligible host pages."""
        if self._stop_event.is_set():
            return 0
        try:
            injector_src = self.load_injector_source()
        except (OSError, ValueError):
            return 0

        try:
            endpoints = discover_cdp_ports(
                explicit_cdp_url=self.explicit_cdp_url,
                explicit_cdp_port=self.explicit_cdp_port,
                port_files=self.port_files,
                include_fallback_ports=self.include_fallback_ports,
            )
        except ValueError:
            return 0

        attached_now = 0
        now = time.monotonic()
        with self._lock:
            self._prune_skipped_locked(now)
        for host, port in endpoints:
            if self._stop_event.is_set():
                break
            targets = fetch_cdp_targets(host, port)
            if not targets:
                continue
            for tgt in targets:
                if self._stop_event.is_set():
                    break
                tid = str(tgt.get("id") or "")
                if not is_trusted_page_url(tgt.get("url")):
                    with self._lock:
                        moved = self._sessions.pop(tid, None)
                    if moved is not None:
                        moved.close(cleanup_dom=False)
                    continue
                if not is_candidate_page_target(tgt):
                    continue
                ws_url = str(tgt.get("webSocketDebuggerUrl") or "")
                if not tid or not ws_url:
                    continue
                with self._lock:
                    existing = self._sessions.get(tid)
                    if existing is not None and existing.is_alive:
                        continue
                    skip_until = self._skipped_until.get(tid, 0.0)
                    if now < skip_until:
                        continue

                session = CDPTargetSession(
                    tid,
                    ws_url,
                    self.store,
                    injector_src,
                    app_version=self.app_version,
                    verify_host=self.verify_host,
                    on_disconnect=self._on_session_disconnect,
                )
                ok = session.start()
                close_after = False
                with self._lock:
                    if ok:
                        if self._stop_event.is_set():
                            close_after = True
                        else:
                            prev = self._sessions.get(tid)
                            if prev is not None and prev.is_alive:
                                close_after = True
                            else:
                                self._sessions[tid] = session
                                self._skipped_until.pop(tid, None)
                                attached_now += 1
                    else:
                        # Non-host page (e.g. unrelated browser tab): cool down for 30s
                        self._skipped_until[tid] = time.monotonic() + 30.0
                        self._prune_skipped_locked(time.monotonic())
                if close_after:
                    try:
                        session.close(cleanup_dom=True)
                    except Exception:
                        pass
        return attached_now

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.scan_once()
            except Exception:
                pass
            self._stop_event.wait(timeout=self.poll_interval)

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run_loop,
                name="cli-sync-settings-modal-bridge",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
            thread = self._thread
            self._thread = None
        for s in sessions:
            try:
                s.close(cleanup_dom=True)
            except Exception:
                pass
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.5)
