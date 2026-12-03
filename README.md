# NexPDF for Python (`nexdevit-nexpdf`)

> This repository holds the open-source (MIT) bindings of **NexPDF**, a commercial PDF SDK.
> The NexPDF engine it calls is proprietary and distributed separately as binaries; viewing works
> without a key, and every other feature needs a NexPDF license key. The engine for each release is
> attached to this repository's [Releases](../../releases). Synced from the NexPDF source tree at
> commit `b61e37f`.


The NexPDF engine in-process through `ctypes`: no compiled extension, no third-party dependencies.
All 121 functions of the C ABI (`crates/nexpdf-ffi/include/nexpdf.h`) are available, generated from
the header by `scripts/gen_sdks.py`: those that take a document are methods of `nexpdf.Document`,
the rest are module functions. Options and results are the same JSON strings as in every NexPDF SDK.

## Native library

```bash
cargo build --release -p nexpdf-ffi
```

The library is looked up in this order: `nexpdf.load_library(path)`, `$NEXPDF_LIB_PATH`,
`nexpdf/lib/` inside the package (where a platform wheel ships it), the repository's
`target/release` and `target/debug`, then the system loader.

## Install

```bash
pip install nexdevit-nexpdf      # or: pip install ./sdks/python; imported as `import nexpdf`
```

### Wheels: one per platform

The wheel carries the native library, so it is platform-specific: `setup.py` builds
`nexdevit_nexpdf-<version>-py3-none-<platform>.whl` (any Python 3, no CPython ABI because the library
is loaded with ctypes), never `py3-none-any`. Build one wheel on, or for, each platform you ship
(`manylinux_*` / `musllinux_*`, `macosx_*_arm64` / `x86_64`, `win_amd64`): copy that platform's
`libnexpdf_ffi.so` / `.dylib` / `nexpdf_ffi.dll` into `sdks/python/nexpdf/lib/`, then

```bash
python -m build --wheel sdks/python
# cross-building: python -m build --wheel -C--build-option=--plat-name=macosx_11_0_arm64 sdks/python
```

The build stops when `nexpdf/lib/` has no library, or one for another operating system than the
wheel's platform tag (`NEXPDF_ALLOW_NO_LIB=1` overrides the first check for `$NEXPDF_LIB_PATH`
development installs). Linux wheels shipped to PyPI must be repaired to a `manylinux` tag
(`auditwheel repair`); see the PyPA platform compatibility tags specification.

## Changes

- **1.1 (breaking):** string parameters the engine requires (`fill_form_field`'s `name` and `value`,
  `set_annotation_contents`, `add_watermark`, `search_json`, `import_xfdf`, `attachment_data`, ...)
  no longer default to `None`: omitting one used to reach the engine as NULL and fail with an error;
  now Python raises `TypeError` at the call. Pass the value (an empty string is a value). Optional
  parameters (options JSON, passwords, `set_metadata` fields, `add_bates` prefix, ...) keep `= None`.
  The table of which is which is `STRING_PARAMS` in `scripts/gen_sdks.py`.

## Quick start

```python
import nexpdf

nexpdf.activate_license(open("license.xml").read(), "server", "com.acme.app")  # once per process

with nexpdf.Document.open("contract.pdf") as doc:          # or Document.from_bytes(data, password=...)
    print(doc.page_count(), doc.page_size(0))
    open("page1.png", "wb").write(doc.render_page_png(0, 144))
    print(doc.extract_page_text(0))
    hits = nexpdf.loads(doc.search_json("total"))
    doc.fill_form_field("quantity", "4")                    # runs keystroke, validate and calculate scripts
    doc.add_watermark("DRAFT")
    doc.save("out.pdf", linearized=True)                    # Fast Web View

pdf = nexpdf.Document.from_html("<h1>Invoice</h1>")          # also open_office, open_ebook, open_image
report = nexpdf.verify_signatures_json(open("signed.pdf", "rb").read())
```

## Conventions

- Failures raise `nexpdf.NexPdfError` with the engine's message, for example
  `no license activated: 'security' requires a NexPDF license key`. `activate_license` raises
  `nexpdf.LicenseError` (with `.code`, -1 … -7) for a rejected key.
- Byte buffers are `bytes`; page lists are sequences of `int`; optional trailing strings default to
  `None` (NULL in C).
- A `Document` is freed by `close()`, by the `with` block, or when garbage-collected; methods of a
  closed document raise `ValueError`. Use one document from one thread at a time (different
  documents may be used on different threads); `doc.copy()` gives an independent copy.
- Without a license the SDK is view-only (open, render, text, search) and renders carry a watermark;
  `nexpdf.license_status()` and `nexpdf.is_licensed("forms")` tell what is unlocked.

## Real-time collaboration (`nexpdf.NexPdfSync`)

A client for a NexPDF WebViewer sync endpoint (protocol in `crates/nexpdf-annot/SYNC.md`), standard
library only: a WebSocket (`ws://` / `wss://` with host name checks), else Server-Sent Events + POST.

```python
probe = nexpdf.NexPdfSync(None, "https://host/s/abc", token="nxt_…")
doc = nexpdf.Document.from_bytes(probe.download_document())       # sets probe.seq from X-Sync-Seq
sync = nexpdf.NexPdfSync(doc, "https://host/s/abc", token="nxt_…", name="Ana", color="#FF0000", since=probe.seq)
sync.on("remote", lambda report, changes: redraw())               # also pushed, conflict, presence, status, reload, error
sync.connect()                                                    # True once the server said hello
with sync.lock:                                                   # remote changes are applied on the client's thread
    doc.add_annotation(0, "Square", "#FF0000", 1, "hi", 50, 50, 150, 120)
sync.flush()                                                      # else pushed every flush_interval (1 s; 0 = only flush())
sync.set_presence(0, (120, 300))
print(sync.status, sync.transport, sync.seq, sync.peers)
sync.close()
```

Options: `client_id` (random UUID), `name`, `color`, `token`, `since`, `flush_interval`,
`reconnect_delay` (1 s, doubling to 30 s; never after 401/402/403/404), `transport`
(`"auto"`, `"websocket"`, `"sse"`), `connect_timeout`, `ssl_context`. Any object with
`sync_set_client_id`, `sync_export_local_json` and `sync_apply_json` can stand in for the document.

## Time-stamp authority callback

```python
nexpdf.set_tsa_callback(lambda request: my_hsm_or_tsa(request))   # DER TimeStampReq -> DER TimeStampResp
signed = doc.sign_pkcs12(p12, "pw", '{"level":"B-T"}')              # no tsa_url: the callback is asked
nexpdf.clear_tsa_callback()
```

Process-wide; used by B-T / B-LT / B-LTA signatures and document time-stamps without `"tsa_url"`
(which always wins). An exception in the function fails the call with "TSA callback failed (code N)".

## Tests

```bash
cd sdks/python && python3 -m unittest discover -s tests
```

The licensed half runs when `NEXPDF_LICENSE` holds a key or a license.xml path for platform
`$NEXPDF_PLATFORM` (default `server`) and app id `$NEXPDF_APP_ID` (default `sdk-tests`).

`tests/test_sync.py` runs the sync client against a scripted local server with a stub engine;
`tests/test_tsa.py` needs `NEXPDF_LICENSE` (with `NEXPDF_APP_ID`) and `NEXPDF_MOCK_PKI`
(`target/debug/examples/mock_pki_server`); `scripts/sync-e2e.sh python` runs `tests/test_sync_e2e.py`
with the real engine against a NexPDF WebViewer server.
