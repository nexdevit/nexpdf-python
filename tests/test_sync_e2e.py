"""NexPdfSync with the real engine against a running NexPDF WebViewer server: WebSocket and SSE
clients, annotation and page changes, presence, a late client catching up, equal snapshots.

Run by `scripts/sync-e2e.sh python`, which starts the server and sets NEXPDF_SYNC_E2E_URL and
NEXPDF_SYNC_E2E_LICENSE (the trial key: platform server, app id nexpdf-webviewer); skipped otherwise.
"""
import json
import os
import time
import unittest
from pathlib import Path

import nexpdf
from nexpdf import NexPdfSync


def until(what, cond, timeout=20.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return
        time.sleep(0.02)
    raise AssertionError("timed out waiting for " + what)


class Client:
    def __init__(self, url, cid, transport):
        probe = NexPdfSync(None, url, client_id=cid + "-dl")
        self.doc = nexpdf.Document.from_bytes(probe.download_document())
        self.errors = []
        self.sync = NexPdfSync(self.doc, url, client_id=cid, name=cid, since=probe.seq, flush_interval=0,
                               reconnect_delay=0.2, transport=transport)
        self.sync.on("error", lambda e: self.errors.append(e) or print("sync %s: %r" % (cid, e)))
        assert self.sync.connect(timeout=20), cid + " online"

    def pages(self):
        with self.sync.lock:
            return self.doc.page_count()

    def rotation(self, page):
        with self.sync.lock:
            return json.loads(self.doc.page_view_json(page)).get("rotation")

    def has_annotation(self, page, contents):
        with self.sync.lock:
            return any(a.get("contents") == contents for a in json.loads(self.doc.annotations_json(page)))

    def state(self):
        with self.sync.lock:
            snap = json.loads(self.doc.sync_snapshot_json())
        return sorted("%s %s@%s %s %s" % (c["id"], c["version"]["lamport"], c["version"]["client"], c.get("deleted"), c.get("hash"))
                      for c in snap["changes"])

    def close(self):
        self.sync.close()
        self.doc.close()


class SyncEndToEnd(unittest.TestCase):
    def test_three_clients(self):
        url = os.environ.get("NEXPDF_SYNC_E2E_URL")
        if not url:
            self.skipTest("set NEXPDF_SYNC_E2E_URL (scripts/sync-e2e.sh python)")
        license_path = os.environ.get("NEXPDF_SYNC_E2E_LICENSE")
        if license_path:
            self.assertGreaterEqual(nexpdf.activate_license(Path(license_path).read_text(), "server", "nexpdf-webviewer"), 1)

        alice = Client(url, "alice-py", "auto")
        self.addCleanup(alice.close)
        bob = Client(url, "bob-py", "websocket")
        self.addCleanup(bob.close)
        self.assertEqual(alice.sync.transport, "websocket", "auto picks the socket")
        self.assertEqual(bob.sync.transport, "websocket")
        pages0 = alice.pages()

        # Alice annotates, rotates page 0 and adds a page; Bob gets all three over his socket.
        with alice.sync.lock:
            alice.doc.add_annotation(0, "Square", "#FF0000", 1, "from python", 50, 50, 150, 120)
            alice.doc.rotate_page(0, 90)
            alice.doc.add_blank_page()
        pushed = alice.sync.flush()
        self.assertTrue(pushed and pushed.get("ok") and not pushed.get("errors"), pushed)
        self.assertIsNone(alice.sync.flush())
        until("Bob has Alice's edits", lambda: bob.pages() == pages0 + 1 and bob.rotation(0) == 90 and bob.has_annotation(0, "from python"))

        # Bob deletes the new page; Alice follows.
        with bob.sync.lock:
            bob.doc.delete_page(pages0)
        bob.sync.flush()
        until("Alice lost the page", lambda: alice.pages() == pages0)

        # Presence over the socket.
        bob.sync.set_presence(0, (10, 20))
        until("Alice sees Bob", lambda: any(p.client == "bob-py" and p.cursor == (10.0, 20.0) for p in alice.sync.peers))

        # A late SSE client catches up and pushes over POST.
        carol = Client(url, "carol-py", "sse")
        self.addCleanup(carol.close)
        self.assertEqual(carol.sync.transport, "sse")
        until("Carol caught up", lambda: carol.pages() == pages0 and carol.rotation(0) == 90 and carol.has_annotation(0, "from python"))
        with carol.sync.lock:
            carol.doc.rotate_page(0, 180)
        carol.sync.flush()
        until("the rotation reached the socket clients", lambda: alice.rotation(0) == 270 and bob.rotation(0) == 270)
        carol.sync.set_presence(1, None)
        until("Bob sees Carol (POST presence)", lambda: any(p.client == "carol-py" and p.page == 1 for p in bob.sync.peers))

        until("equal snapshots", lambda: alice.state() == bob.state() == carol.state())
        self.assertTrue(alice.state())
        for c in (alice, bob, carol):
            self.assertEqual(c.errors, [], c.sync.client_id)


if __name__ == "__main__":
    unittest.main()
