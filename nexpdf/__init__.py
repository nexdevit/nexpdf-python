"""NexPDF for Python: the NexPDF engine (libnexpdf_ffi) through ctypes.

    import nexpdf
    nexpdf.activate_license(open("license.xml").read(), "server", "com.acme.app")
    with nexpdf.Document.open("in.pdf") as doc:
        print(doc.extract_page_text(0))

Every C function is available: those that take a document as methods of `Document`, the rest
as functions of this module. JSON results are strings; `nexpdf.loads()` parses them.
"""
from __future__ import annotations

import json as _json
from typing import Any, Optional

from ._core import LicenseError, NexPdfError, _lib, _s, last_error, load_library
from ._document import Document, NexPdfDocument
from ._generated import *  # noqa: F401,F403  (module-level C functions)
from ._generated import __all__ as _generated_all
from ._generated import license_status_json
from ._tsa import clear_tsa_callback, set_tsa_callback
from .sync import NexPdfSync, SyncError, SyncPeer

__version__ = "1.1.1"

_LICENSE_ERRORS = {-1: "malformed license", -2: "bad signature", -3: "unsupported license version", -4: "license expired",
                   -5: "license not yet valid", -6: "license is for another platform", -7: "license is for another app id"}
PLATFORMS = ("android", "ios", "web", "windows", "macos", "linux", "server")


def version() -> str:
    """The engine version."""
    return _lib().nexpdf_version().decode()


def activate_license(key_or_xml: str, platform: str = "server", app_id: str = "") -> int:
    """Activates a license key or license.xml once per process. Returns 2 (licensed) or 1
    (trial); raises LicenseError otherwise. Without a license the SDK is view-only and renders
    carry a watermark."""
    _lib().nexpdf_clear_error()
    code = _lib().nexpdf_license_activate(_s(key_or_xml), _s(platform), _s(app_id))
    if code < 0:
        raise LicenseError(code, last_error() or _LICENSE_ERRORS.get(code, f"license error {code}"))
    return code


def license_status() -> dict:
    """{"licensed", "trial", "licensee", "modules", "expires", ...} as a dict."""
    return _json.loads(license_status_json())


def is_licensed(module: str) -> bool:
    """The license unlocks `module` (annotations, forms, editor, security, redaction, signatures,
    conversion, ocr, standards)."""
    return module in (license_status().get("modules") or [])


def loads(result: str) -> Any:
    """Parses a JSON result of a `..._json` method."""
    return _json.loads(result)


def open(path, password: Optional[str] = None) -> Document:  # noqa: A001
    """Shorthand for Document.open."""
    return Document.open(path, password)


__all__ = ["Document", "NexPdfDocument", "NexPdfError", "LicenseError", "NexPdfSync", "PLATFORMS", "SyncError", "SyncPeer",
           "activate_license", "clear_tsa_callback", "is_licensed", "last_error", "license_status", "load_library", "loads",
           "open", "set_tsa_callback", "version", *_generated_all]
