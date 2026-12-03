"""A time-stamp authority given by the application (nexpdf_set_tsa_callback, bound by hand)."""
from __future__ import annotations

import ctypes
import threading
from typing import Callable, List, Optional

from ._core import _lib

_u8p = ctypes.POINTER(ctypes.c_uint8)
# int32_t (*)(const uint8_t *request, size_t len, void *user_data, const uint8_t **out_token, size_t *out_len)
_TSA_CALLBACK = ctypes.CFUNCTYPE(ctypes.c_int32, _u8p, ctypes.c_size_t, ctypes.c_void_p,
                                 ctypes.POINTER(_u8p), ctypes.POINTER(ctypes.c_size_t))

_lock = threading.Lock()
_bound = False
_current: Optional[object] = None  # the registered CFUNCTYPE object: freed while registered = crash
_retired: List[object] = []  # earlier ones, for a NexPDF call still running one on another thread
_answers = threading.local()  # the last answer per thread: valid until the callback returns


def _bind() -> None:
    global _bound
    if not _bound:
        lib = _lib()
        lib.nexpdf_set_tsa_callback.argtypes = [_TSA_CALLBACK, ctypes.c_void_p]
        lib.nexpdf_set_tsa_callback.restype = None
        _bound = True


def set_tsa_callback(fn: Callable[[bytes], bytes]) -> None:
    """Uses `fn` as the time-stamp authority when no "tsa_url" is given: by sign_pkcs12 /
    complete_external_signature with "level" B-T, B-LT or B-LTA, and by add_document_timestamp(_bytes).

    `fn(request)` receives the DER RFC 3161 TimeStampReq and returns the DER TimeStampResp (the
    body a TSA answers to a POST with Content-Type application/timestamp-query) or TimeStampToken.
    An exception in `fn` (or an empty answer) fails the NexPDF call with "TSA callback failed
    (code N)". Process-wide; `fn` may run on any thread calling NexPDF. "tsa_url" always wins."""
    if not callable(fn):
        raise TypeError("fn must be callable: fn(request: bytes) -> bytes")

    def trampoline(request, length, _user_data, out_token, out_len) -> int:
        try:
            answer = fn(ctypes.string_at(request, length) if length else b"")
            if not isinstance(answer, (bytes, bytearray, memoryview)):
                return 2
            answer = bytes(answer)
            if not answer:
                return 3
            buf = ctypes.create_string_buffer(answer, len(answer))
            _answers.buf = buf  # NexPDF copies it as soon as we return
            out_token[0] = ctypes.cast(buf, _u8p)
            out_len[0] = len(answer)
            return 0
        except BaseException:  # never let an exception cross into the engine
            return 1

    cb = _TSA_CALLBACK(trampoline)
    with _lock:
        _bind()
        global _current
        if _current is not None:
            _retired.append(_current)
        _current = cb
        _lib().nexpdf_set_tsa_callback(cb, None)


def clear_tsa_callback() -> None:
    """Unregisters the callback: B-T and document time-stamps need "tsa_url" again."""
    with _lock:
        _bind()
        global _current
        _lib().nexpdf_set_tsa_callback(ctypes.cast(None, _TSA_CALLBACK), None)  # NULL unregisters
        if _current is not None:
            _retired.append(_current)
        _current = None
