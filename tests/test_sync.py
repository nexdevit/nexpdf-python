"""NexPdfSync's logic against a scripted local server (SSE, POST and WebSocket) and a stub engine.

The engine's own merge rules are tested in Rust (crates/nexpdf-annot/tests/sync.rs); the client with
the real engine and server is tests/test_sync_e2e.py (scripts/sync-e2e.sh python).
"""
import base64
import hashlib
import json
import os
import queue
import struct
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from nexpdf.sync import NexPdfSync, SseParser, SyncError, _accept_key, _mask


def until(cond, what, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return
        time.sleep(0.01)
    raise AssertionError("timed out waiting for " + what)


class StubEngine:
    """Records engine calls; `pending` are the local changes export returns."""

    def __init__(self):
        self.client_id = None
        self.pending = []
        self.clock = 0
        self.applied = []
        self.fail_apply = False

    def sync_set_client_id(self, client_id=None):
        self.client_id = client_id
        return 1

    def sync_export_local_json(self, since):
        changes = [c for c in self.pending if c["version"]["lamport"] > since]
        return json.dumps({"format": "nexpdf-sync/2", "client": self.client_id, "clock": self.clock, "changes": changes})

    def sync_apply_json(self, text):
        if self.fail_apply:
            raise RuntimeError("apply failed")
        s = json.loads(text)
        self.applied.append(s)
        for c in s["changes"]:
            self.clock = max(self.clock, c["version"]["lamport"])
        conflicts = [{"id": c["id"]} for c in s["changes"] if (c.get("data") or {}).get("conflict")]
        return json.dumps({"ok": True, "clock": self.clock, "applied": [c["id"] for c in s["changes"]], "conflicts": conflicts, "errors": []})

    def edit(self, rid):
        self.clock += 1
        self.pending.append({"id": rid, "type": "annotation", "version": {"lamport": self.clock, "client": self.client_id}, "deleted": False, "data": {"page": 0}})


def change(rid, client, lamport=1, **data):
    return {"id": rid, "type": "annotation", "version": {"lamport": lamport, "client": client}, "deleted": False, "data": data}


class Stream:
    """One open SSE or WebSocket connection of the fake server."""

    def __init__(self, kind, query, headers):
        self.kind, self.query, self.headers = kind, query, headers
        self.out = queue.Queue()
        self.received = queue.Queue()  # WebSocket messages from the client

    def send(self, event, data):
        self.out.put((event, data))

    def end(self):
        self.out.put(None)


class FakeServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.streams = []
        self.pushes = []
        self.presence = []
        self.ws = True  # accept WebSocket upgrades
        self.stream_status = 200
        self.ws_status = 101
        self.hello_seq = 0
        self.thread = threading.Thread(target=self.serve_forever, daemon=True)
        self.thread.start()

    def handle_error(self, request, client_address):
        pass  # clients dropping connections on purpose

    @property
    def url(self):
        return "http://127.0.0.1:%d/s/abc" % self.server_address[1]

    def stop(self):
        for s in self.streams:
            s.end()
        self.shutdown()
        self.server_close()


def _frame(b0, payload):
    """An unmasked server frame."""
    n = len(payload)
    head = bytes([n]) if n < 126 else b"\x7e" + struct.pack(">H", n) if n <= 0xFFFF else b"\x7f" + struct.pack(">Q", n)
    return bytes([b0]) + head + payload


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def _reply(self, code, body=b"", ctype="application/json", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlsplit(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        srv = self.server
        if u.path == "/s/abc/api/sync/document":
            return self._reply(200, b"%PDF-1.7 stub", "application/pdf", {"X-Sync-Seq": "42"})
        if u.path == "/s/abc/api/sync/stream":
            if srv.stream_status != 200:
                return self._reply(srv.stream_status, b"no")
            st = Stream("sse", q, dict(self.headers))
            srv.streams.append(st)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            self.wfile.write(b": hi\n\n")
            self.wfile.flush()
            while True:
                item = st.out.get()
                if item is None:
                    return
                event, data = item
                lines = "".join("data: %s\r\n" % line for line in json.dumps(data).split("\n"))
                try:
                    self.wfile.write(("event: %s\r\n%s\r\n" % (event, lines)).encode())
                    self.wfile.flush()
                except OSError:
                    return
        if u.path == "/s/abc/api/sync/ws":
            if not srv.ws or self.headers.get("Upgrade", "").lower() != "websocket":
                return self._reply(400, b"no upgrade")
            if srv.ws_status != 101:
                return self._reply(srv.ws_status, b"no")
            st = Stream("ws", q, dict(self.headers))
            srv.streams.append(st)
            key = self.headers["Sec-WebSocket-Key"]
            self.send_response(101)
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.send_header("Sec-WebSocket-Accept", base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode())
            self.send_header("Sec-WebSocket-Protocol", "nexpdf-sync")
            self.end_headers()
            self.wfile.flush()
            self.close_connection = True
            reader = threading.Thread(target=self._ws_reader, args=(st,), daemon=True)
            reader.start()
            while True:
                item = st.out.get()
                if item is None:
                    try:
                        self.wfile.write(b"\x88\x02\x03\xe8")
                        self.wfile.flush()
                    except OSError:
                        pass
                    return
                event, data = item
                if event == "_ping":
                    frame = b"\x89\x04ping"
                elif event == "_fragmented":
                    text = json.dumps(data).encode()
                    frame = _frame(0x01, text[:5]) + _frame(0x80, text[5:])
                else:
                    frame = _frame(0x81, json.dumps({"event": event, "data": data}).encode())
                try:
                    self.wfile.write(frame)
                    self.wfile.flush()
                except OSError:
                    return
        return self._reply(404, b"{}")

    def _ws_reader(self, st):
        try:
            while True:
                b0, b1 = self.rfile.read(2)
                n = b1 & 0x7F
                if n == 126:
                    n = struct.unpack(">H", self.rfile.read(2))[0]
                elif n == 127:
                    n = struct.unpack(">Q", self.rfile.read(8))[0]
                assert b1 & 0x80, "client frames must be masked"
                mask = self.rfile.read(4)
                payload = _mask(self.rfile.read(n), mask)
                op = b0 & 0x0F
                if op == 0x8:
                    return
                if op == 0xA:
                    st.received.put(("pong", payload))
                    continue
                m = json.loads(payload)
                st.received.put(("text", m))
                if m.get("type") == "push":
                    self.server.pushes.append({"set": m["changes"], "headers": st.headers})
                    st.send("pushed", {"id": m["id"], "ok": True, "seq": 10 + len(self.server.pushes), "status": 200, "conflicts": [], "errors": []})
                elif m.get("type") == "presence":
                    self.server.presence.append(m)
        except (OSError, ValueError):
            return

    def do_POST(self):
        u = urlsplit(self.path)
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        if u.path == "/s/abc/api/sync/push":
            self.server.pushes.append({"set": body, "headers": dict(self.headers)})
            res = {"ok": True, "seq": 10 + len(self.server.pushes), "applied": [c["id"] for c in body["changes"]], "conflicts": [], "errors": []}
            return self._reply(200, json.dumps(res).encode())
        if u.path == "/s/abc/api/sync/presence":
            self.server.presence.append(body)
            return self._reply(200, b"{}")
        return self._reply(404, b"{}")


class SseParserTest(unittest.TestCase):
    def test_parser(self):
        got = []
        p = SseParser(lambda e, d: got.append((e, d)))
        for line in [": comment", "event: hello", "data: {\"a\":", "data:1}", "", "", "data: x", "id: 3", "", "event", "data", ""]:
            p.line(line)
        self.assertEqual(got, [("hello", '{"a":\n1}'), ("message", "x"), ("message", "")])


class SocketHelpers(unittest.TestCase):
    def test_accept_key_and_mask(self):
        # RFC 6455 section 1.3's example.
        self.assertEqual(_accept_key("dGhlIHNhbXBsZSBub25jZQ=="), "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=")
        data = os.urandom(1000)
        self.assertEqual(_mask(_mask(data, b"\x01\x02\x03\x04"), b"\x01\x02\x03\x04"), data)
        self.assertEqual(_mask(b"\x00\x00\x00\x00\x00", b"\xff\x00\xff\x00"), b"\xff\x00\xff\x00\xff")


class LogicTest(unittest.TestCase):
    def test_echo_skipping_seq_and_conflicts(self):
        eng = StubEngine()
        sync = NexPdfSync(eng, "http://127.0.0.1:9/s/x", client_id="me", flush_interval=0)
        self.assertEqual(eng.client_id, "me")
        remote, conflicts = [], []
        sync.on("remote", lambda report, s: remote.append(s))
        sync.on("conflict", conflicts.append)
        sync.handle_event("changes", json.dumps({"seq": 5, "changes": [change("a", "me"), change("b", "other", conflict=True)]}))
        self.assertEqual([c["id"] for c in eng.applied[0]["changes"]], ["b"])
        self.assertEqual(sync.seq, 5)
        self.assertEqual(len(remote), 1)
        self.assertEqual(conflicts, [[{"id": "b"}]])
        # Only echoes: nothing applied, seq still advances.
        sync.handle_event("changes", json.dumps({"seq": 6, "changes": [change("a", "me", 2)]}))
        self.assertEqual(len(eng.applied), 1)
        self.assertEqual(sync.seq, 6)
        # A failed apply leaves seq where it was (the batch comes again after a reconnect).
        errors = []
        sync.on("error", errors.append)
        eng.fail_apply = True
        sync.handle_event("changes", json.dumps({"seq": 9, "changes": [change("c", "other")]}))
        self.assertEqual(sync.seq, 6)
        self.assertEqual(len(errors), 1)
        # A failing callback is reported, not raised.
        eng.fail_apply = False
        sync.on("remote", lambda *_: 1 / 0)
        sync.handle_event("changes", json.dumps({"seq": 9, "changes": [change("c", "other")]}))
        self.assertEqual(sync.seq, 9)
        self.assertIsInstance(errors[-1], ZeroDivisionError)
        # hello below our seq: the server's log restarted.
        sync.handle_event("hello", json.dumps({"seq": 3}))
        self.assertEqual(sync.seq, 0)
        sync.handle_event("reload", json.dumps({"seq": 12}))
        self.assertEqual(sync.seq, 12)
        sync.handle_event("hello", json.dumps({"seq": 20}))
        self.assertEqual(sync.seq, 12)
        sync.handle_event("presence", json.dumps({"peers": [{"client": "me", "page": 1}, {"client": "bob", "name": "Bob", "page": 2, "cursor": {"x": 1, "y": 2}}]}))
        self.assertEqual([(p.client, p.page, p.cursor) for p in sync.peers], [("bob", 2, (1.0, 2.0))])
        sync.handle_event("error", json.dumps({"error": "boom"}))
        self.assertIn("boom", str(errors[-1]))
        sync.handle_event("changes", "not json")
        self.assertIsInstance(errors[-1], ValueError)
        with self.assertRaises(ValueError):
            sync.on("nope", print)
        with self.assertRaises(ValueError):
            NexPdfSync(eng, "http://h/s/x", transport="carrier-pigeon")


class ServerTest(unittest.TestCase):
    def setUp(self):
        self.srv = FakeServer()
        self.addCleanup(self.srv.stop)

    def client(self, eng=None, **kw):
        kw.setdefault("flush_interval", 0)
        kw.setdefault("reconnect_delay", 0.05)
        sync = NexPdfSync(eng if eng is not None else StubEngine(), self.srv.url, **kw)
        self.addCleanup(sync.close)
        return sync

    def stream(self, i, kind):
        until(lambda: len(self.srv.streams) > i, "stream %d" % i)
        st = self.srv.streams[i]
        self.assertEqual(st.kind, kind)
        return st

    def test_download_document(self):
        sync = self.client(None, client_id="dl")
        self.assertEqual(sync.download_document(), b"%PDF-1.7 stub")
        self.assertEqual(sync.seq, 42)

    def test_sse_fallback_push_and_presence(self):
        self.srv.ws = False  # a proxy without upgrades
        eng = StubEngine()
        sync = self.client(eng, client_id="me", name="Ana", color="#FF0000", token="nxt_t", since=7)
        statuses = []
        sync.on("status", statuses.append)
        connected = []
        threading.Thread(target=lambda: connected.append(sync.connect(timeout=5)), daemon=True).start()
        st = self.stream(0, "sse")
        self.assertEqual(st.query, {"since": "7", "client": "me", "name": "Ana", "color": "#FF0000"})
        self.assertEqual(st.headers.get("Authorization"), "Bearer nxt_t")
        self.assertEqual(st.headers.get("X-Client"), "me")
        st.send("hello", {"seq": 7})
        until(lambda: connected, "connect()")
        self.assertEqual(connected, [True])
        self.assertEqual(sync.transport, "sse")
        self.assertIn("online", statuses)

        self.assertIsNone(sync.flush())  # nothing to push
        eng.edit("r1")
        pushed = []
        sync.on("pushed", pushed.append)
        res = sync.flush()
        self.assertTrue(res["ok"])
        self.assertEqual(pushed, [res])
        self.assertEqual([c["id"] for c in self.srv.pushes[0]["set"]["changes"]], ["r1"])
        self.assertEqual(self.srv.pushes[0]["headers"].get("X-Client"), "me")
        self.assertEqual(sync.pushed_clock, 1)
        self.assertIsNone(sync.flush())  # already pushed

        st.send("changes", {"seq": 8, "changes": [change("x", "other")]})
        until(lambda: sync.seq == 8, "seq 8")
        self.assertEqual(eng.applied[0]["changes"][0]["id"], "x")

        sync.set_presence(1, (10, 20))
        self.assertEqual(self.srv.presence[-1], {"client": "me", "name": "Ana", "color": "#FF0000", "page": 1, "cursor": {"x": 10.0, "y": 20.0}})

        # The stream drops: the client reconnects from its seq (on SSE: auto stays there).
        st.end()
        st2 = self.stream(1, "sse")
        self.assertEqual(st2.query["since"], "8")

    def test_websocket(self):
        eng = StubEngine()
        sync = self.client(eng, client_id="me", token="nxt_t")
        threading.Thread(target=sync.connect, daemon=True).start()
        ws = self.stream(0, "ws")
        self.assertEqual(ws.headers.get("Sec-WebSocket-Protocol"), "nexpdf-sync, bearer.nxt_t")
        self.assertEqual(ws.headers.get("Authorization"), "Bearer nxt_t")
        self.assertEqual(ws.headers.get("X-Client"), "me")
        self.assertEqual(ws.query["since"], "0")
        ws.send("hello", {"seq": 0})
        until(lambda: sync.status == "online", "online")
        self.assertEqual(sync.transport, "websocket")

        ws.send("_ping", None)
        self.assertEqual(ws.received.get(timeout=5), ("pong", b"ping"))
        ws.send("_fragmented", {"event": "changes", "data": {"seq": 3, "changes": [change("x", "other")]}})
        until(lambda: sync.seq == 3, "fragmented changes")

        eng.edit("r1")
        res = sync.flush()
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], 200)
        kind, msg = ws.received.get(timeout=5)
        self.assertEqual((kind, msg["type"], msg["id"]), ("text", "push", 1))
        self.assertEqual([c["id"] for c in msg["changes"]["changes"]], ["r1"])

        sync.set_presence(2, None)
        _, msg = ws.received.get(timeout=5)
        self.assertEqual(msg, {"type": "presence", "client": "me", "name": "", "color": "", "page": 2, "cursor": None})

        # Server goes away after hello: reconnect over the socket again.
        ws.end()
        ws2 = self.stream(1, "ws")
        self.assertEqual(ws2.query["since"], "3")
        ws2.send("hello", {"seq": 3})
        until(lambda: sync.status == "online", "online again")
        sync.close()
        self.assertEqual(sync.status, "closed")

    def test_refused_socket_falls_back_and_403_is_final(self):
        self.srv.ws_status = 403
        self.srv.stream_status = 403
        sync = self.client(client_id="me")
        errors = []
        sync.on("error", errors.append)
        self.assertFalse(sync.connect(timeout=5))
        until(lambda: sync.status == "closed", "closed")
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], SyncError)
        self.assertEqual(errors[0].status, 403)
        time.sleep(0.2)
        self.assertEqual(len(errors), 1)  # no reconnect

    def test_forced_websocket_refusal_is_final(self):
        self.srv.ws_status = 401
        sync = self.client(client_id="me", transport="websocket")
        errors = []
        sync.on("error", errors.append)
        self.assertFalse(sync.connect(timeout=5))
        until(lambda: sync.status == "closed", "closed")
        self.assertEqual([e.status for e in errors], [401])
        self.assertEqual(self.srv.streams, [])

    def test_automatic_flush(self):
        self.srv.ws = False
        eng = StubEngine()
        sync = self.client(eng, client_id="me", flush_interval=0.05)
        threading.Thread(target=sync.connect, daemon=True).start()
        self.stream(0, "sse").send("hello", {"seq": 0})
        until(lambda: sync.status == "online", "online")
        with sync.lock:
            eng.edit("auto")
        until(lambda: self.srv.pushes, "automatic push")
        self.assertEqual(self.srv.pushes[0]["set"]["changes"][0]["id"], "auto")


if __name__ == "__main__":
    unittest.main()
