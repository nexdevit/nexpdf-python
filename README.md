# NexPDF for Python (`nexdevit-nexpdf`)

> This repository holds the open-source (MIT) bindings of **NexPDF**, a commercial PDF SDK.
> The NexPDF engine it calls is proprietary and distributed separately as binaries; viewing works
> without a key, and every other feature needs a NexPDF license key. The engine for each release is
> attached to this repository's [Releases](../../releases). Synced from the NexPDF source tree at
> commit `6b89202`.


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

To build a wheel for one platform, copy `libnexpdf_ffi.so` / `.dylib` / `nexpdf_ffi.dll` into
`sdks/python/nexpdf/lib/` first, then run `python -m build sdks/python`.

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

## Tests

```bash
cd sdks/python && python3 -m unittest discover -s tests
```

The licensed half runs when `NEXPDF_LICENSE` holds a key or a license.xml path for platform
`$NEXPDF_PLATFORM` (default `server`) and app id `$NEXPDF_APP_ID` (default `sdk-tests`).
