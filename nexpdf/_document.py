"""The Document class: hand-written lifecycle plus every C function (see _generated.py)."""
from __future__ import annotations

import ctypes
import os
from pathlib import Path
from typing import Optional, Union

from ._core import _adopt, _clear, _lib
from ._generated import _DocumentApi

PathLike = Union[str, "os.PathLike[str]"]
_ZIP = b"PK\x03\x04"


class Document(_DocumentApi):
    """A PDF document. Every function of the C SDK is a method; options are the same JSON as in
    the other SDKs. Not thread-safe: use one document from one thread at a time (different
    documents may be used on different threads)."""

    _ptr: Optional[int]

    def __init__(self) -> None:  # use Document.open / from_bytes / the converters
        raise TypeError("use Document.open(), Document.from_bytes() or a converter such as from_html()")

    @classmethod
    def _adopt(cls, ptr: int) -> "Document":
        self = object.__new__(cls)
        self._ptr = ptr
        return self

    # ---- opening ---------------------------------------------------------------------------
    @classmethod
    def from_bytes(cls, data: bytes, password: Optional[str] = None) -> "Document":
        """Opens a PDF (or a JPEG/PNG/TIFF picture) from bytes; Word, Excel and PowerPoint files
        are converted. `password` opens encrypted files."""
        data = bytes(data)
        if password is not None:
            return cls.open_bytes_with_password(data, password)
        if data.startswith(_ZIP):
            return cls.open_office(data)
        _clear()
        return _adopt(_lib().nexpdf_open_bytes(data, len(data)))

    @classmethod
    def open(cls, path: PathLike, password: Optional[str] = None) -> "Document":
        """Opens a file; see from_bytes."""
        return cls.from_bytes(Path(path).read_bytes(), password)

    # Converters (static in C) as constructors.
    from_html = staticmethod(lambda html: _gen().from_html(html))
    open_office = staticmethod(lambda data: _gen().open_office(bytes(data)))
    open_ebook = staticmethod(lambda data: _gen().open_ebook(bytes(data)))
    open_image = staticmethod(lambda data: _gen().open_image(bytes(data)))
    open_bytes_with_password = staticmethod(lambda data, password: _gen().open_bytes_with_password(bytes(data), password))

    # ---- lifecycle -------------------------------------------------------------------------
    def close(self) -> None:
        """Frees the native document; later calls raise ValueError."""
        p, self._ptr = getattr(self, "_ptr", None), None
        if p:
            _lib().nexpdf_free(p)

    @property
    def closed(self) -> bool:
        return not getattr(self, "_ptr", None)

    def __getattribute__(self, name: str):
        # Guard every C call against a closed document (a NULL pointer would crash).
        if name.startswith("_") or name in ("close", "closed"):
            return object.__getattribute__(self, name)
        attr = object.__getattribute__(self, name)
        if callable(attr) and not object.__getattribute__(self, "_ptr"):
            raise ValueError("document is closed")
        return attr

    def __enter__(self) -> "Document":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:  # interpreter shutdown
            pass

    def __repr__(self) -> str:
        return "<nexpdf.Document closed>" if self.closed else f"<nexpdf.Document {self.page_count()} pages>"

    # ---- conveniences ----------------------------------------------------------------------
    def save(self, path: PathLike, linearized: bool = False) -> None:
        """Writes the document (linearized = "Fast Web View")."""
        Path(path).write_bytes(self.save_linearized() if linearized else self.save_bytes())

    def copy(self) -> "Document":
        """An independent copy (for undo snapshots or work on another thread)."""
        return Document.from_bytes(self.save_bytes())

    def __len__(self) -> int:
        return max(0, self.page_count())

    def page_size(self, page_index: int) -> tuple[float, float]:
        """Displayed page size in points (crop box, /Rotate and /UserUnit applied)."""
        return self.page_width(page_index), self.page_height(page_index)


def _gen():
    from . import _generated

    return _generated


# Keep the 0.1 name working.
NexPdfDocument = Document
_ = ctypes
