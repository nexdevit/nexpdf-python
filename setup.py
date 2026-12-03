"""Platform-tagged wheels for a pure-Python package that bundles a prebuilt native library.

The package has no extension modules, so setuptools would call the wheel pure (`py3-none-any`) and
let a macOS library be installed on Linux. This follows the PyPA recipe for that case (a
`bdist_wheel` subclass that sets `root_is_pure = False` and keeps the interpreter and ABI tags
generic): the wheel is `py3-none-<platform>`, one per platform, and the build refuses to run when
`nexpdf/lib/` holds no library for the platform being built.

    cargo build --release -p nexpdf-ffi
    cp target/release/libnexpdf_ffi.so sdks/python/nexpdf/lib/      # .dylib on macOS, nexpdf_ffi.dll on Windows
    python -m build --wheel sdks/python                              # -> nexdevit_nexpdf-…-py3-none-manylinux_2_17_x86_64.whl

Cross-building: pass the target platform, e.g. `python -m build --wheel -C--build-option=--plat-name=macosx_11_0_arm64 sdks/python`.
Developers who use `$NEXPDF_LIB_PATH` and install with `pip install -e` can set NEXPDF_ALLOW_NO_LIB=1.
"""
import os
from pathlib import Path

from setuptools import Distribution, setup
from setuptools.command.build_py import build_py

try:  # setuptools >= 70.1 ships bdist_wheel; older ones use the wheel package
    from setuptools.command.bdist_wheel import bdist_wheel
except ImportError:  # pragma: no cover
    from wheel.bdist_wheel import bdist_wheel

LIB_DIR = Path(__file__).resolve().parent / "nexpdf" / "lib"
LIB_SUFFIXES = {".so": "linux", ".dylib": "macosx", ".dll": "win"}


def bundled_libraries():
    return sorted(p for p in LIB_DIR.iterdir() if p.is_file() and p.suffix in LIB_SUFFIXES) if LIB_DIR.is_dir() else []


def allow_missing():
    return os.environ.get("NEXPDF_ALLOW_NO_LIB") == "1"


class BinaryDistribution(Distribution):
    """Says the distribution has platform-specific content, so that everything (the package and the
    library) is installed into platlib, not split between purelib and platlib."""

    def has_ext_modules(self):
        return True


class build_py_with_library(build_py):
    def run(self):
        if not bundled_libraries() and not allow_missing():
            raise SystemExit(
                "nexpdf/lib/ has no native library (libnexpdf_ffi.so, libnexpdf_ffi.dylib or nexpdf_ffi.dll): a "
                "wheel without it would install and then fail to import. Build it with `cargo build --release "
                "-p nexpdf-ffi` and copy it there (see setup.py), or set NEXPDF_ALLOW_NO_LIB=1 to build anyway."
            )
        super().run()


class platform_wheel(bdist_wheel):
    def finalize_options(self):
        super().finalize_options()
        self.root_is_pure = False  # the wheel carries a platform-specific file

    def get_tag(self):
        _, _, plat = super().get_tag()
        libs = bundled_libraries()
        families = {LIB_SUFFIXES[p.suffix] for p in libs}
        # PyPI takes Linux wheels only as manylinux_* / musllinux_* (plain linux_* is refused).
        prefixes = {"linux": ("linux", "manylinux", "musllinux"), "macosx": ("macosx",), "win": ("win",)}
        if families and not any(plat.startswith(prefixes[f]) for f in families):
            raise SystemExit(f"the library in nexpdf/lib/ is for {sorted(families)} but this wheel is for {plat}; "
                             "pass --plat-name for the platform it was built for")
        # Any Python 3, no CPython ABI (the library is loaded with ctypes): py3-none-<platform>.
        return "py3", "none", plat


setup(distclass=BinaryDistribution, cmdclass={"build_py": build_py_with_library, "bdist_wheel": platform_wheel})
