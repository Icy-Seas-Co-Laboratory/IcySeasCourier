"""Build a platform wheel containing the Courier Rust library."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

from setuptools import Distribution, setup
from setuptools.command.bdist_wheel import bdist_wheel
from setuptools.command.build_py import build_py


def library_name() -> str:
    if sys.platform == "win32":
        return "courier_ffi.dll"
    if sys.platform == "darwin":
        return "libcourier_ffi.dylib"
    return "libcourier_ffi.so"


def native_library() -> Path:
    if prebuilt := os.environ.get("COURIER_FFI_LIBRARY"):
        path = Path(prebuilt).resolve()
        if not path.is_file():
            raise FileNotFoundError(f"COURIER_FFI_LIBRARY does not point to a file: {path}")
        return path

    checkout = Path(__file__).resolve().parents[2]
    if not (checkout / "crates/courier-ffi/Cargo.toml").is_file():
        raise RuntimeError("Build from the Courier checkout or set COURIER_FFI_LIBRARY.")

    target_dir = checkout / os.environ.get("CARGO_TARGET_DIR", "target")
    profile = os.environ.get("COURIER_CARGO_PROFILE", "release")
    subprocess.run(
        [
            os.environ.get("CARGO", "cargo"),
            "build",
            "--locked",
            "-p",
            "courier-ffi",
            "--profile",
            profile,
            "--target-dir",
            str(target_dir),
        ],
        cwd=checkout,
        check=True,
    )
    profile_dir = "debug" if profile == "dev" else profile
    return target_dir / profile_dir / library_name()


class BinaryDistribution(Distribution):
    def has_ext_modules(self) -> bool:
        return True


class BuildPython(build_py):
    def _native_output(self) -> Path:
        return Path(self.build_lib) / "icyseas_courier" / library_name()

    def run(self) -> None:
        super().run()
        output = self._native_output()
        output.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(native_library(), output)

    def get_outputs(self, include_bytecode: int = 1) -> list[str]:
        return [*super().get_outputs(include_bytecode), str(self._native_output())]


class PlatformWheel(bdist_wheel):
    def get_tag(self) -> tuple[str, str, str]:
        # ctypes uses Courier's C ABI independently of the Python ABI.
        _, _, platform = super().get_tag()
        return "py3", "none", platform


setup(distclass=BinaryDistribution, cmdclass={"build_py": BuildPython, "bdist_wheel": PlatformWheel})
