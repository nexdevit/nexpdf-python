"""Real-time collaboration with a NexPDF WebViewer sync endpoint (protocol: crates/nexpdf-annot/SYNC.md).

    import nexpdf
    from nexpdf.sync import NexPdfSync

    probe = NexPdfSync(None, "https://host/s/abc", token="nxt_...")
    doc = nexpdf.Document.from_bytes(probe.download_document())
    sync = NexPdfSync(doc, "https://host/s/abc", token="nxt_...", name="Ana", since=probe.seq)
    sync.on("remote", lambda report, changes: redraw())
    sync.connect()                   # waits until the server said hello
    with sync.lock:                  # the client applies remote changes on its own thread
        doc.add_annotation(0, "Square", "#FF0000", 1, "hi", 50, 50, 150, 120)
    sync.flush()                     # or wait for the next automatic push (every second)

Same behaviour as the web, Node.js, Swift and Android clients: a WebSocket (`transport="auto"`, the
default), else Server-Sent Events + POST when the socket never reaches `hello`; remote changes are
merged into the document (last writer wins per property, this client's own echoes skipped), local
changes are pushed every `flush_interval` seconds, and the connection reconnects with backoff (1 s up
to 30 s) and resumes from the last sequence, except after 401, 402, 403 or 404.

Standard library only: http.client for SSE and POST, a small RFC 6455 client over socket/ssl for
ws:// and wss:// (TLS with host name checks).
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import socket
import ssl
import struct
import threading
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote, urlsplit

try:
    from typing import Protocol
except ImportError:  # pragma: no cover
    Protocol = object  # type: ignore[assignment,misc]

__all__ = ["NexPdfSync", "SyncEngine", "SyncError", "SyncPeer", "SseParser", "EVENTS"]

EVENTS = ("remote", "pushed", "conflict", "presence", "status", "reload", "error")
_FATAL = (401, 402, 403, 404)
_MAX_DELAY = 30.0


class SyncEngine(Protocol):
    """What the client needs from a document (a `nexpdf.Document` has all three)."""

    def sync_set_client_id(self, client_id: Optional[str] = None) -> int: ...

    def sync_export_local_json(self, since_version: int) -> str: ...

    def sync_apply_json(self, changes_json: Optional[str] = None) -> str: ...


class SyncError(IOError):
    """A sync request failed; `status` is the HTTP status when there was one."""

    def __init__(self, message: str, status: Optional[int] = None) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class SyncPeer:
    """Someone else connected to the same document; `cursor` is (x, y) in PDF points or None."""

    client: str
    name: str = ""
    color: str = ""
    page: int = 0
    cursor: Optional[Tuple[float, float]] = None
    user: str = ""

    @classmethod
    def _of(cls, m: Dict[str, Any]) -> "SyncPeer":
        c = m.get("cursor")
        cursor = (float(c.get("x", 0)), float(c.get("y", 0))) if isinstance(c, dict) else None
        return cls(str(m.get("client") or ""), str(m.get("name") or ""), str(m.get("color") or ""),
                   int(m.get("page") or 0), cursor, str(m.get("user") or ""))


class SseParser:
    """Server-Sent Events parser: feed it lines without their terminators; calls on_event(event, data)."""

    def __init__(self, on_event: Callable[[str, str], None]) -> None:
        self._on_event = on_event
        self._event = ""
        self._data: Optional[List[str]] = None

    def line(self, line: str) -> None:
        if line == "":
            if self._data is not None:
                self._on_event(self._event or "message", "\n".join(self._data))
            self._event, self._data = "", None
            return
        if line.startswith(":"):
            return
        field, colon, value = line.partition(":")
        if colon and value.startswith(" "):
            value = value[1:]
        if field == "event":
            self._event = value
        elif field == "data":
            if self._data is None:
                self._data = [value]
            else:
                self._data.append(value)


# ── a minimal RFC 6455 client ──────────────────────────────────────────────────────────────────

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_MAX_MESSAGE = 64 * 1024 * 1024


def _accept_key(key: str) -> str:
    return base64.b64encode(hashlib.sha1((key + _GUID).encode("ascii")).digest()).decode("ascii")


def _connect_socket(scheme: str, host: str, port: int, timeout: float,
                    context: Optional[ssl.SSLContext]) -> socket.socket:
    raw = socket.create_connection((host, port), timeout=timeout)
    if scheme not in ("wss", "https"):
        return raw
    ctx = context or ssl.create_default_context()  # verifies the certificate and the host name
    try:
        return ctx.wrap_socket(raw, server_hostname=host)
    except BaseException:
        raw.close()
        raise


class _WebSocket:
    """Text messages over one RFC 6455 connection (pings answered, fragments joined)."""

    def __init__(self, sock: socket.socket, reader: Any, protocol: Optional[str]) -> None:
        self._sock = sock
        self._in = reader
        self.protocol = protocol
        self._send_lock = threading.Lock()
        self._closed = False

    @classmethod
    def open(cls, url: str, headers: Dict[str, str], protocols: List[str], connect_timeout: float,
             read_timeout: float, context: Optional[ssl.SSLContext] = None) -> "_WebSocket":
        u = urlsplit(url)
        scheme = (u.scheme or "ws").lower()
        tls = scheme in ("wss", "https")
        host = u.hostname or ""
        port = u.port or (443 if tls else 80)
        sock = _connect_socket(scheme, host, port, connect_timeout, context)
        try:
            sock.settimeout(read_timeout)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            key = base64.b64encode(os.urandom(16)).decode("ascii")
            path = (u.path or "/") + ("?" + u.query if u.query else "")
            host_header = ("[%s]" % host if ":" in host else host) + ("" if u.port in (None, 443 if tls else 80) else ":%d" % port)
            lines = ["GET %s HTTP/1.1" % path, "Host: " + host_header, "Upgrade: websocket", "Connection: Upgrade",
                     "Sec-WebSocket-Key: " + key, "Sec-WebSocket-Version: 13"]
            if protocols:
                lines.append("Sec-WebSocket-Protocol: " + ", ".join(protocols))
            lines += ["%s: %s" % (k, v) for k, v in headers.items() if v is not None]
            sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("utf-8"))
            reader = sock.makefile("rb")
            status = cls._line(reader)
            parts = status.split(" ")
            try:
                code = int(parts[1]) if len(parts) > 1 else 0
            except ValueError:
                code = 0
            accept = chosen = None
            while True:
                line = cls._line(reader)
                if not line:
                    break
                name, colon, value = line.partition(":")
                if not colon:
                    continue
                name = name.strip().lower()
                if name == "sec-websocket-accept":
                    accept = value.strip()
                elif name == "sec-websocket-protocol":
                    chosen = value.strip()
            if code != 101:
                raise SyncError("sync socket: HTTP %d" % code, code)
            if accept != _accept_key(key):
                raise SyncError("sync socket: bad Sec-WebSocket-Accept")
            return cls(sock, reader, chosen)
        except BaseException:
            sock.close()
            raise

    @staticmethod
    def _line(reader: Any) -> str:
        b = reader.readline(8192)
        if not b:
            raise SyncError("sync socket: connection closed during the handshake")
        if not b.endswith(b"\n"):
            raise SyncError("sync socket: handshake line too long")
        return b.rstrip(b"\r\n").decode("iso-8859-1")

    def send_text(self, text: str) -> None:
        self._send(0x1, text.encode("utf-8"))

    def _send(self, opcode: int, payload: bytes) -> None:
        n = len(payload)
        head = bytes([0x80 | opcode])
        if n < 126:
            head += bytes([0x80 | n])
        elif n <= 0xFFFF:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)
        with self._send_lock:
            self._sock.sendall(head + mask + _mask(payload, mask))

    def _read(self, n: int) -> bytes:
        b = self._in.read(n) if n else b""
        if len(b) < n:
            raise EOFError("sync socket closed")
        return b

    def read_text(self) -> Optional[str]:
        """The next text message, or None when the server closed the connection."""
        msg: Optional[bytearray] = None
        while True:
            b0, b1 = self._read(2)
            fin, opcode = b0 & 0x80, b0 & 0x0F
            if b0 & 0x70:
                raise SyncError("sync socket: reserved bits set")
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            if n > _MAX_MESSAGE:
                raise SyncError("sync socket: message too large")
            mask = self._read(4) if b1 & 0x80 else None
            payload = self._read(n)
            if mask:
                payload = _mask(payload, mask)
            if opcode == 0x9:  # ping
                self._send(0xA, payload)
            elif opcode == 0xA:  # pong
                pass
            elif opcode == 0x8:  # close: answer it, then we are done
                try:
                    if not self._closed:
                        self._send(0x8, payload[:2])
                except OSError:
                    pass
                self._closed = True
                self._shutdown()
                return None
            elif opcode in (0x1, 0x2):
                if msg is not None:
                    raise SyncError("sync socket: new message inside a fragmented one")
                if fin:
                    return payload.decode("utf-8")
                msg = bytearray(payload)
            elif opcode == 0x0:
                if msg is None:
                    raise SyncError("sync socket: continuation without a message")
                if len(msg) + len(payload) > _MAX_MESSAGE:
                    raise SyncError("sync socket: message too large")
                msg += payload
                if fin:
                    return msg.decode("utf-8")
            else:
                raise SyncError("sync socket: unknown opcode %d" % opcode)

    def close(self) -> None:
        """Sends a close frame (best effort) and closes the connection (unblocks a reader)."""
        if self._closed:
            return
        self._closed = True
        try:
            self._send(0x8, b"\x03\xe8")  # 1000 normal closure
        except OSError:
            pass
        self._shutdown()

    def _shutdown(self) -> None:
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self._sock.close()
        except OSError:
            pass


def _mask(payload: bytes, mask: bytes) -> bytes:
    n = len(payload)
    if not n:
        return b""
    key = int.from_bytes((mask * (n // 4 + 1))[:n], "big")
    return (int.from_bytes(payload, "big") ^ key).to_bytes(n, "big")


# ── the client ─────────────────────────────────────────────────────────────────────────────────

class NexPdfSync:
    """Keeps one document in sync with a NexPDF WebViewer session (`url` = `https://host/s/<session>`).

    Engine calls (`sync_set_client_id`, `sync_export_local_json`, `sync_apply_json`) run while holding
    `lock`, on the client's own threads; hold `lock` around the app's own edits of the same document.
    Callbacks (`on(event, fn)`) run on the client's threads: remote(report, change_set),
    pushed(result), conflict(conflicts), presence(peers), status(status), reload(seq), error(exc).
    `flush`, `set_presence` and `download_document` do network I/O on the calling thread.
    """

    def __init__(self, engine: Optional[SyncEngine], url: str, *, client_id: Optional[str] = None, name: str = "",
                 color: str = "", token: Optional[str] = None, since: int = 0, flush_interval: float = 1.0,
                 reconnect_delay: float = 1.0, transport: str = "auto", connect_timeout: float = 15.0,
                 ssl_context: Optional[ssl.SSLContext] = None) -> None:
        if transport not in ("auto", "websocket", "sse"):
            raise ValueError("transport must be 'auto', 'websocket' or 'sse'")
        u = urlsplit(url.rstrip("/"))
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ValueError("url must be http(s)://host[:port]/s/<session>")
        self.url = url.rstrip("/")
        self._scheme, self._host, self._port, self._path = u.scheme, u.hostname, u.port, u.path
        self.client_id = client_id or str(uuid.uuid4())
        self.name, self.color, self.token = name or "", color or "", token
        self.flush_interval, self.reconnect_delay, self.connect_timeout = flush_interval, reconnect_delay, connect_timeout
        self.transport_mode = transport
        self._ssl = ssl_context
        #: Last server sequence seen (pass it as `since` to resume).
        self.seq = int(since or 0)
        #: Lamport clock of the last successful push (local changes after it are pending).
        self.pushed_clock = 0
        self.peers: List[SyncPeer] = []
        self.status = "closed"
        #: "websocket" or "sse" while connected, else None.
        self.transport: Optional[str] = None
        #: Held during every engine call.
        self.lock = threading.RLock()
        self._flush_lock = threading.Lock()
        self._handlers: Dict[str, List[Callable[..., Any]]] = {e: [] for e in EVENTS}
        self._closed = True
        self._stop = threading.Event()
        self._online = threading.Event()
        self._threads: List[threading.Thread] = []
        self._socket: Optional[_WebSocket] = None
        self._stream: Optional[Tuple[http.client.HTTPConnection, Optional[socket.socket]]] = None
        self._socket_failed = False
        self._requests: Dict[int, List[Any]] = {}
        self._next_request = 1
        self._req_lock = threading.Lock()
        self._presence: Dict[str, Any] = {"page": 0, "cursor": None}
        self._engine = engine
        if engine is not None:
            with self.lock:
                engine.sync_set_client_id(self.client_id)

    # ── events ──

    def on(self, event: str, handler: Callable[..., Any]) -> Callable[[], None]:
        """Adds a callback; returns a function that removes it."""
        if event not in self._handlers:
            raise ValueError("unknown event %r (one of %s)" % (event, ", ".join(EVENTS)))
        self._handlers[event].append(handler)
        return lambda: self.off(event, handler)

    def off(self, event: str, handler: Callable[..., Any]) -> None:
        try:
            self._handlers[event].remove(handler)
        except (KeyError, ValueError):
            pass

    def _emit(self, event: str, *args: Any) -> None:
        for h in list(self._handlers[event]):
            try:
                h(*args)
            except Exception as e:  # a failing callback must not stop syncing
                if event != "error":
                    self._emit("error", e)

    def _set_status(self, s: str) -> None:
        if s != self.status:
            self.status = s
            self._emit("status", s)

    # ── lifecycle ──

    def connect(self, wait: bool = True, timeout: Optional[float] = 30.0) -> bool:
        """Opens the change stream in the background (reconnecting by itself). With `wait`, returns
        once the server said hello (True), or False on timeout or when the client closed."""
        if self._closed:
            self._closed = False
            self._stop.clear()
            self._online.clear()
            threads = [threading.Thread(target=self._stream_loop, name="nexpdf-sync-stream", daemon=True)]
            if self.flush_interval and self.flush_interval > 0:
                threads.append(threading.Thread(target=self._flush_loop, name="nexpdf-sync-flush", daemon=True))
            self._threads = threads
            for t in threads:
                t.start()
        if not wait:
            return self.status == "online"
        return self._online.wait(timeout) and self.status == "online"

    def close(self) -> None:
        """Stops syncing (pending local edits stay in the document; flush() first to send them)."""
        self._closed = True
        self._stop.set()
        s, self._socket = self._socket, None
        if s is not None:
            s.close()
        self._drop_stream()
        me = threading.current_thread()
        for t in self._threads:
            if t is not me:
                t.join(2.0)
        self._threads = []
        self._set_status("closed")
        self._online.set()

    def __enter__(self) -> "NexPdfSync":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def attach(self, engine: SyncEngine) -> None:
        """Switches to another document (e.g. reopened after a `reload` event)."""
        with self.lock:
            self._engine = engine
            engine.sync_set_client_id(self.client_id)
            self.pushed_clock = 0

    @property
    def engine(self) -> Optional[SyncEngine]:
        return self._engine

    # ── stream ──

    def _query(self) -> str:
        q = "since=%d&client=%s" % (self.seq, quote(self.client_id, safe=""))
        if self.name:
            q += "&name=" + quote(self.name, safe="")
        if self.color:
            q += "&color=" + quote(self.color, safe="")
        return q

    def _headers(self) -> Dict[str, str]:
        h = {"X-Client": self.client_id}
        if self.token:
            h["Authorization"] = "Bearer " + self.token
        return h

    def _ws_url(self) -> str:
        scheme = "wss" if self._scheme == "https" else "ws"
        netloc = urlsplit(self.url).netloc.rpartition("@")[2]
        return "%s://%s%s/api/sync/ws?%s" % (scheme, netloc, self._path, self._query())

    def _socket_session(self) -> int:
        """One WebSocket connection: 1 when the server said hello, 0 when not, -1 on a fatal refusal."""
        hello = False
        ws: Optional[_WebSocket] = None
        try:
            protocols = ["nexpdf-sync"] + (["bearer." + self.token] if self.token else [])
            ws = _WebSocket.open(self._ws_url(), self._headers(), protocols, self.connect_timeout, 90.0, self._ssl)
            self._socket = ws
            if self._closed:
                return 0
            while not self._closed:
                text = ws.read_text()
                if text is None:
                    break
                m = json.loads(text)
                event = str(m.get("event") or "")
                data = m.get("data") if isinstance(m.get("data"), dict) else {}
                if event == "pushed":
                    with self._req_lock:
                        r = self._requests.pop(data.get("id"), None)
                    if r is not None:
                        r[1] = data
                        r[0].set()
                    continue
                if event == "hello":
                    hello = True
                    self.transport = "websocket"
                    self._set_status("online")
                    self._online.set()
                self._handle(event, data)
        except SyncError as e:
            # Without auto's SSE fallback a refused token is final, as on the stream.
            if self.transport_mode == "websocket" and e.status in _FATAL:
                self._emit("error", e)
                return -1
            if hello and not self._closed:
                self._emit("error", e)
        except (OSError, EOFError, ValueError) as e:
            if hello and not self._closed:
                self._emit("error", e)
        finally:
            if ws is not None:
                ws.close()
            if self._socket is ws:
                self._socket = None
            self.transport = None
            with self._req_lock:
                pending, self._requests = self._requests, {}
            for r in pending.values():
                r[2] = SyncError("sync socket closed")
                r[0].set()
        return 1 if hello else 0

    def _sse_session(self) -> int:
        """One SSE connection: 1 when it ended normally, 0 on an error, -1 on a fatal refusal."""
        conn = self._connection(90.0)
        stream: Tuple[http.client.HTTPConnection, Optional[socket.socket]] = (conn, None)
        self._stream = stream
        try:
            if self._closed:
                return 0
            conn.connect()
            # http.client drops conn.sock when the response reads until close: keep it to unblock close().
            stream = (conn, conn.sock)
            self._stream = stream
            if self._closed:
                return 0
            h = self._headers()
            h["Accept"] = "text/event-stream"
            conn.request("GET", "%s/api/sync/stream?%s" % (self._path, self._query()), headers=h)
            res = conn.getresponse()
            if res.status != 200:
                res.read()
                e = SyncError("sync stream: HTTP %d" % res.status, res.status)
                self._emit("error", e)
                return -1 if res.status in _FATAL else 0

            def on_event(event: str, data: str) -> None:
                if event == "hello":
                    self.transport = "sse"
                    self._set_status("online")
                    self._online.set()
                self.handle_event(event, data)

            parser = SseParser(on_event)
            while not self._closed:
                raw = res.readline()
                if not raw:
                    break
                parser.line(raw.decode("utf-8", "replace").rstrip("\r\n"))
            return 1
        except (OSError, http.client.HTTPException, ValueError) as e:
            if not self._closed:
                self._emit("error", e)
            return 0
        finally:
            self.transport = None
            self._drop_stream(stream)

    def _drop_stream(self, stream: Optional[Tuple[http.client.HTTPConnection, Optional[socket.socket]]] = None) -> None:
        c = stream if stream is not None else self._stream
        if self._stream is c:
            self._stream = None
        if c is None:
            return
        conn, sock = c
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        try:
            conn.close()
        except Exception:
            pass

    def _stream_loop(self) -> None:
        delay = self.reconnect_delay
        while not self._closed:
            self._set_status("connecting")
            use_socket = self.transport_mode == "websocket" or (self.transport_mode == "auto" and not self._socket_failed)
            if use_socket:
                r = self._socket_session()
                if self._closed:
                    return
                if r < 0:
                    self.close()
                    return
                if r == 0 and self.transport_mode == "auto":
                    # Upgrades blocked or refused (the SSE request will say why): use SSE.
                    self._socket_failed = True
                    continue
            else:
                r = self._sse_session()
                if self._closed:
                    return
                if r < 0:
                    self.close()
                    return
            if r == 1:
                delay = self.reconnect_delay
            self._set_status("offline")
            if self._stop.wait(delay):
                return
            delay = min(delay * 2, _MAX_DELAY)

    def _flush_loop(self) -> None:
        while not self._stop.wait(self.flush_interval):
            if self.status != "online":
                continue
            try:
                self.flush()
            except Exception as e:
                if not self._closed:
                    self._emit("error", e)

    def handle_event(self, event: str, data: str) -> None:
        """Handles one server event given as text (public for custom transports and tests)."""
        try:
            v = json.loads(data) if data else {}
        except ValueError as e:
            self._emit("error", e)
            return
        self._handle(event, v if isinstance(v, dict) else {})

    def _handle(self, event: str, v: Dict[str, Any]) -> None:
        if event == "error":
            self._emit("error", SyncError("sync server: %s" % (v.get("error") or "error")))
        elif event == "changes":
            self._apply_remote(v)
        elif event == "presence":
            self.peers = [SyncPeer._of(m) for m in v.get("peers") or []
                          if isinstance(m, dict) and m.get("client") != self.client_id]
            self._emit("presence", self.peers)
        elif event == "reload":
            self.seq = max(self.seq, _int(v.get("seq"), 0))
            self._emit("reload", self.seq)
        elif event == "hello":
            s = _int(v.get("seq"), -1)
            # The server's log restarted below what we saw: catch up from the beginning.
            if 0 <= s < self.seq:
                self.seq = 0

    def _apply_remote(self, change_set: Dict[str, Any]) -> None:
        """Merges a batch (skipping this client's own echoes); advances seq only when it applied."""
        changes = [c for c in change_set.get("changes") or []
                   if isinstance(c, dict) and not (isinstance(c.get("version"), dict) and c["version"].get("client") == self.client_id)]
        if changes:
            filtered = dict(change_set)
            filtered["changes"] = changes
            try:
                with self.lock:
                    if self._engine is None:
                        raise SyncError("sync: no document attached")
                    report = json.loads(self._engine.sync_apply_json(json.dumps(filtered)))
            except Exception as e:
                self._emit("error", e)
                return
            conflicts = report.get("conflicts") if isinstance(report, dict) else None
            if conflicts:
                self._emit("conflict", conflicts)
            self._emit("remote", report, filtered)
        s = change_set.get("seq")
        if isinstance(s, int) and not isinstance(s, bool):
            self.seq = max(self.seq, s)

    # ── push, presence, document ──

    def flush(self, timeout: float = 120.0) -> Optional[Dict[str, Any]]:
        """Pushes local changes made since the last push; returns the server's result, or None when
        there was nothing to push. Raises SyncError when the server refused the push."""
        with self._flush_lock:
            with self.lock:
                if self._engine is None:
                    return None
                change_set = json.loads(self._engine.sync_export_local_json(self.pushed_clock))
                clock = _int(change_set.get("clock"), 0)
                if not change_set.get("changes"):
                    self.pushed_clock = max(self.pushed_clock, clock)
                    return None
            ws = self._socket if self.transport == "websocket" else None
            if ws is not None:
                with self._req_lock:
                    rid = self._next_request
                    self._next_request += 1
                    req: List[Any] = [threading.Event(), None, None]
                    self._requests[rid] = req
                try:
                    ws.send_text(json.dumps({"type": "push", "id": rid, "changes": change_set}))
                    if not req[0].wait(timeout):
                        raise SyncError("sync push: no reply")
                finally:
                    with self._req_lock:
                        self._requests.pop(rid, None)
                if req[2] is not None:
                    raise req[2]
                result = req[1] if isinstance(req[1], dict) else {}
                code = _int(result.get("status"), 200)
            else:
                code, _, body = self._request("POST", "/api/sync/push", json.dumps(change_set).encode("utf-8"))
                try:
                    result = json.loads(body.decode("utf-8")) if body else {}
                except ValueError:
                    result = {}
                if not isinstance(result, dict):
                    result = {}
            if code != 200 or result.get("ok") is not True:
                raise SyncError(("sync push: HTTP %d %s" % (code, result.get("error") or "")).strip(), code)
            self.pushed_clock = max(self.pushed_clock, clock)
            if result.get("conflicts"):
                self._emit("conflict", result["conflicts"])
            self._emit("pushed", result)
            return result

    def set_presence(self, page: Optional[int] = None, cursor: Optional[Tuple[float, float]] = None, *,
                     keep_cursor: bool = False) -> None:
        """Shares where this person is: page index and a cursor (x, y) in PDF points (None = no cursor)."""
        if page is not None:
            self._presence["page"] = int(page)
        if not keep_cursor:
            self._presence["cursor"] = None if cursor is None else {"x": float(cursor[0]), "y": float(cursor[1])}
        m = {"client": self.client_id, "name": self.name, "color": self.color,
             "page": self._presence["page"], "cursor": self._presence["cursor"]}
        ws = self._socket if self.transport == "websocket" else None
        if ws is not None:
            ws.send_text(json.dumps(dict(type="presence", **m)))
            return
        code, _, _ = self._request("POST", "/api/sync/presence", json.dumps(m).encode("utf-8"))
        if code != 200:
            raise SyncError("sync presence: HTTP %d" % code, code)

    def download_document(self) -> bytes:
        """The server's current PDF (to start from, or after `reload`); sets `seq` from X-Sync-Seq."""
        code, headers, body = self._request("GET", "/api/sync/document")
        if code != 200:
            raise SyncError("sync document: HTTP %d" % code, code)
        s = headers.get("X-Sync-Seq")
        if s is not None:
            try:
                self.seq = int(s.strip())
            except ValueError:
                pass
        return body

    # ── plumbing ──

    def _connection(self, timeout: float) -> http.client.HTTPConnection:
        if self._scheme == "https":
            return http.client.HTTPSConnection(self._host, self._port, timeout=timeout,
                                               context=self._ssl or ssl.create_default_context())
        return http.client.HTTPConnection(self._host, self._port, timeout=timeout)

    def _request(self, method: str, path: str, body: Optional[bytes] = None) -> Tuple[int, Any, bytes]:
        conn = self._connection(max(self.connect_timeout, 60.0))
        try:
            h = self._headers()
            if body is not None:
                h["Content-Type"] = "application/json"
            conn.request(method, self._path + path, body=body, headers=h)
            res = conn.getresponse()
            data = res.read()
            return res.status, res.headers, data
        finally:
            conn.close()


def _int(v: Any, default: int) -> int:
    if isinstance(v, bool):
        return default
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return int(v)
    return default
