"""Library loading and the calling conventions shared by every NexPDF function."""
from __future__ import annotations

import ctypes
import os
import platform
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from ._document import Document


class NexPdfError(RuntimeError):
    """A NexPDF call failed; the message is the engine's last error."""


class LicenseError(NexPdfError):
    """nexpdf_license_activate rejected the key; `code` is the negative status code."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


class NexPdfBytes(ctypes.Structure):
    _fields_ = [("ptr", ctypes.POINTER(ctypes.c_uint8)), ("len", ctypes.c_size_t)]


def _library_file() -> str:
    system = platform.system()
    if system == "Darwin":
        return "libnexpdf_ffi.dylib"
    if system == "Windows":
        return "nexpdf_ffi.dll"
    return "libnexpdf_ffi.so"


def _candidates() -> list[str]:
    name = _library_file()
    here = Path(__file__).resolve().parent
    out = []
    env = os.environ.get("NEXPDF_LIB_PATH")
    if env:
        out.append(env)
    lib_dir = os.environ.get("NEXPDF_LIB_DIR")
    if lib_dir:
        out.append(str(Path(lib_dir) / name))
    out.append(str(here / "lib" / name))  # bundled in a wheel
    if len(here.parents) > 2:  # <repo>/sdks/python/nexpdf; a shallow install (/app/nexpdf) has no repository
        repo = here.parents[2]
        out += [str(repo / "target" / "release" / name), str(repo / "target" / "debug" / name)]
    out.append(name)  # system loader
    return out


_LIB: Optional[ctypes.CDLL] = None
_LOCK = threading.Lock()


def load_library(path: Optional[str] = None) -> ctypes.CDLL:
    """Loads libnexpdf_ffi. Called automatically on first use; call it first to pick a file.

    Search order: `path`, $NEXPDF_LIB_PATH (a file), $NEXPDF_LIB_DIR (a folder), `nexpdf/lib/` inside the package, the repository's
    target/release and target/debug, then the system loader.
    """
    global _LIB
    with _LOCK:
        if _LIB is not None and path is None:
            return _LIB
        errors = []
        for candidate in [path] if path else _candidates():
            if os.sep in candidate and not Path(candidate).exists():
                continue
            try:
                lib = ctypes.CDLL(candidate)
                break
            except OSError as e:
                errors.append(f"{candidate}: {e}")
        else:
            raise OSError("libnexpdf_ffi not found; set NEXPDF_LIB_PATH. Tried: " + "; ".join(errors or _candidates()))
        _bind_core(lib)
        from ._generated import bind

        bind(lib)
        _LIB = lib
        return lib


def _bind_core(lib: ctypes.CDLL) -> None:
    lib.nexpdf_version.argtypes = []
    lib.nexpdf_version.restype = ctypes.c_char_p
    lib.nexpdf_license_activate.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p]
    lib.nexpdf_license_activate.restype = ctypes.c_int32
    lib.nexpdf_open_bytes.argtypes = [ctypes.c_char_p, ctypes.c_size_t]
    lib.nexpdf_open_bytes.restype = ctypes.c_void_p
    lib.nexpdf_last_error.argtypes = []
    lib.nexpdf_last_error.restype = ctypes.c_void_p
    lib.nexpdf_clear_error.argtypes = []
    lib.nexpdf_clear_error.restype = None
    lib.nexpdf_free.argtypes = [ctypes.c_void_p]
    lib.nexpdf_free.restype = None
    lib.nexpdf_free_string.argtypes = [ctypes.c_void_p]
    lib.nexpdf_free_string.restype = None
    lib.nexpdf_free_bytes.argtypes = [NexPdfBytes]
    lib.nexpdf_free_bytes.restype = None


def _lib() -> ctypes.CDLL:
    return _LIB if _LIB is not None else load_library()


def _clear() -> None:
    _lib().nexpdf_clear_error()


def last_error() -> Optional[str]:
    """The last error on this thread, or None."""
    p = _lib().nexpdf_last_error()
    if not p:
        return None
    try:
        return ctypes.string_at(p).decode("utf-8", "replace")
    finally:
        _lib().nexpdf_free_string(p)


def _fail() -> NexPdfError:
    return NexPdfError(last_error() or "NexPDF call failed")


def _s(v: Optional[str]) -> Optional[bytes]:
    return None if v is None else str(v).encode("utf-8")


def _take_string(p: Optional[int]) -> str:
    if not p:
        raise _fail()
    try:
        return ctypes.string_at(p).decode("utf-8", "replace")
    finally:
        _lib().nexpdf_free_string(p)


def _take_bytes(b: NexPdfBytes) -> bytes:
    if not b.ptr or b.len == 0:
        err = last_error()
        if err:
            raise NexPdfError(err)
        return b""
    try:
        return ctypes.string_at(b.ptr, b.len)
    finally:
        _lib().nexpdf_free_bytes(b)


def _checked(v: int) -> int:
    err = last_error()
    if err:
        raise NexPdfError(err)
    return v


def _adopt(p: Optional[int]) -> "Document":
    if not p:
        raise _fail()
    from ._document import Document

    return Document._adopt(p)
