"""nexpdf.set_tsa_callback: a time-stamp authority given by the application.

Needs NEXPDF_LICENSE (the trial key licensing/webviewer-trial.key: platform server, app id
nexpdf-webviewer) and NEXPDF_MOCK_PKI (target/debug/examples/mock_pki_server, the test TSA the
callback forwards to); skipped otherwise.
"""
import json
import os
import subprocess
import unittest
import urllib.request
from pathlib import Path

import nexpdf

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "sample.pdf"


class TsaCallback(unittest.TestCase):
    def setUp(self):
        key, pki = os.environ.get("NEXPDF_LICENSE"), os.environ.get("NEXPDF_MOCK_PKI")
        if not key or not pki:
            self.skipTest("set NEXPDF_LICENSE and NEXPDF_MOCK_PKI")
        if Path(key).is_file():
            key = Path(key).read_text()
        nexpdf.activate_license(key, os.environ.get("NEXPDF_PLATFORM", "server"),
                                os.environ.get("NEXPDF_APP_ID", "nexpdf-webviewer"))
        self.pki = subprocess.Popen([pki], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.addCleanup(self._stop_pki)
        self.tsa_url = json.loads(self.pki.stdout.readline())["tsa_url"]

    def _stop_pki(self):
        nexpdf.clear_tsa_callback()
        self.pki.stdin.close()
        self.pki.wait(10)
        self.pki.stdout.close()

    def ask_tsa(self, request: bytes) -> bytes:
        req = urllib.request.Request(self.tsa_url, data=request, headers={"Content-Type": "application/timestamp-query"})
        with urllib.request.urlopen(req, timeout=30) as res:
            return res.read()

    def test_callback(self):
        calls = []

        def tsa(request):
            calls.append(len(request))
            return self.ask_tsa(request)

        nexpdf.set_tsa_callback(tsa)
        with nexpdf.open(FIXTURE) as doc:
            signed = doc.sign_pkcs12(b"", None, json.dumps({"name": "Ana", "level": "B-T"}))
            self.assertEqual(len(calls), 1)
            self.assertGreater(calls[0], 0)
            report = nexpdf.verify_signatures_json(signed)
            self.assertIn('"timestamp":true', report)
            self.assertIn('"timestamp_ok":true', report)

            stamped = nexpdf.add_document_timestamp_bytes(signed, None)
            self.assertEqual(len(calls), 2)
            self.assertIn('"document_timestamp":true', nexpdf.verify_signatures_json(stamped))

            # The user's function raises: the NexPDF call fails with the callback's code.
            def failing(_request):
                raise RuntimeError("TSA down")

            nexpdf.set_tsa_callback(failing)
            with self.assertRaisesRegex(nexpdf.NexPdfError, r"TSA callback failed \(code 1\)"):
                nexpdf.add_document_timestamp_bytes(signed, None)
            # An answer that is not bytes fails too.
            nexpdf.set_tsa_callback(lambda _request: "not bytes")
            with self.assertRaisesRegex(nexpdf.NexPdfError, "TSA callback failed"):
                doc.sign_pkcs12(b"", None, json.dumps({"name": "Ana", "level": "B-T"}))

            # Cleared: B-T needs tsa_url again.
            nexpdf.clear_tsa_callback()
            with self.assertRaisesRegex(nexpdf.NexPdfError, "tsa_url"):
                doc.sign_pkcs12(b"", None, json.dumps({"name": "Ana", "level": "B-T"}))
            # tsa_url still works without a callback.
            direct = doc.sign_pkcs12(b"", None, json.dumps({"name": "Ana", "level": "B-T", "tsa_url": self.tsa_url}))
            self.assertIn('"timestamp_ok":true', nexpdf.verify_signatures_json(direct))
        self.assertEqual(len(calls), 2)
        with self.assertRaises(TypeError):
            nexpdf.set_tsa_callback(None)


if __name__ == "__main__":
    unittest.main()
