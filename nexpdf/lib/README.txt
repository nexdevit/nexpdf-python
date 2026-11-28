Wheels for a platform ship libnexpdf_ffi (.so / .dylib / .dll) in this folder; the package loads
it from here before looking at NEXPDF_LIB_PATH's fallbacks. Copy the library built with
`cargo build --release -p nexpdf-ffi` here before `python -m build`.
