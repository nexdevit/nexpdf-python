Platform wheels ship libnexpdf_ffi (.so / .dylib / .dll) in this folder; the package loads it from
here before the fallbacks listed in the README. Copy the library built with
`cargo build --release -p nexpdf-ffi` here, then `python -m build --wheel sdks/python`: setup.py
tags the wheel py3-none-<platform> (one wheel per platform) and refuses to build without a library.
