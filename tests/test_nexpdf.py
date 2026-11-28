"""End-to-end test of the Python SDK against the native library.

Licensed calls are exercised when NEXPDF_LICENSE holds a key or license.xml for platform
$NEXPDF_PLATFORM (default "server") and app id $NEXPDF_APP_ID; the license is process-wide, so
the unlicensed checks run first in the same test.
"""
import json
import os
import unittest
from pathlib import Path

import nexpdf

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "sample.pdf"


class EndToEnd(unittest.TestCase):
    def test_sdk(self):
        self.assertTrue(nexpdf.version())
        with nexpdf.open(FIXTURE) as doc:
            self.assertEqual(doc.page_count(), 1)
            self.assertEqual(len(doc), 1)
            self.assertIn("Relatório", doc.extract_page_text(0))
            self.assertTrue(doc.render_page_png(0, 72).startswith(b"\x89PNG"))
            w, h = doc.page_size(0)
            self.assertGreater(w, 100)
            self.assertIsInstance(nexpdf.loads(doc.search_json("Relatório")), (list, dict))
            self.assertTrue(doc.save_bytes().startswith(b"%PDF"))
            self.assertIn(b"/Linearized", doc.save_linearized()[:2048])
            with self.assertRaisesRegex(nexpdf.NexPdfError, "font"):
                nexpdf.register_standard_font(b"not a font")  # byte buffer argument
            with self.assertRaises(nexpdf.NexPdfError):
                nexpdf.Document.from_bytes(b"not a pdf")

            key = os.environ.get("NEXPDF_LICENSE")
            if not key:
                with self.assertRaisesRegex(nexpdf.NexPdfError, "license"):
                    doc.add_watermark("DRAFT")
                self.skipTest("set NEXPDF_LICENSE to run the licensed part")
            if Path(key).is_file():
                key = Path(key).read_text()
            with self.assertRaises(nexpdf.LicenseError):
                nexpdf.activate_license("garbage", "server", "x")
            self.assertGreaterEqual(nexpdf.activate_license(key, os.environ.get("NEXPDF_PLATFORM", "server"),
                                                            os.environ.get("NEXPDF_APP_ID", "sdk-tests")), 1)
            self.assertTrue(nexpdf.is_licensed("editor"))
            self.assertEqual(doc.add_blank_page(), 1)
            self.assertEqual(doc.page_count(), 2)
            first = doc.extract_pages([0])  # uint32 array
            self.assertEqual(first.page_count(), 1)
            self.assertEqual(doc.append_document(first), 1)  # document argument
            self.assertEqual(doc.page_count(), 3)
            doc.set_metadata(title="Relatório SDK")  # trailing optional strings stay NULL
            self.assertEqual(json.loads(doc.metadata_json())["title"], "Relatório SDK")
            self.assertEqual(doc.add_watermark("DRAFT"), 1)
            doc.encrypt_aes256("user", "owner")
            locked = doc.save_bytes()
            with self.assertRaises(nexpdf.NexPdfError):
                nexpdf.Document.from_bytes(locked)
            with nexpdf.Document.from_bytes(locked, password="user") as again:
                self.assertEqual(again.page_count(), 3)
            self.assertTrue(nexpdf.Document.from_html("<h1>Olá</h1>").save_bytes().startswith(b"%PDF"))
            with nexpdf.open(FIXTURE.parent / "book.epub") as book:
                self.assertGreaterEqual(book.page_count(), 1)
            with nexpdf.open(FIXTURE.parent / "comic.cbz") as comic:
                self.assertEqual(comic.page_count(), 2)
        with self.assertRaises(ValueError):
            doc.page_count()


class ZipRouting(unittest.TestCase):
    def test_ebooks_are_not_office_files(self):
        from nexpdf._document import _is_ebook_zip
        fx = FIXTURE.parent
        self.assertTrue(_is_ebook_zip((fx / "book.epub").read_bytes()))
        self.assertTrue(_is_ebook_zip((fx / "comic.cbz").read_bytes()))
        self.assertFalse(_is_ebook_zip((fx / "office.docx").read_bytes()))
        self.assertFalse(_is_ebook_zip(FIXTURE.read_bytes()))


if __name__ == "__main__":
    unittest.main()
