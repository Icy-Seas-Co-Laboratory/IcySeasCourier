"""Use Courier's Rust engine to work with portable datasets."""

from __future__ import annotations

import ctypes
import json
import os
import sys
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

__all__ = ["CourierError", "DatasetManifest", "inspect", "restore", "verify"]

PathArgument = str | os.PathLike[str]


class CourierError(RuntimeError):
    """An operation failed with a Courier error category."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


@dataclass(frozen=True, slots=True)
class DatasetManifest:
    """Identity, inventory digest, and provenance for a portable dataset folder."""

    schema: str
    version: int
    dataset_id: str
    project: str
    source_name: str
    source_transfer_id: str
    source_manifest_sha256: str
    inventory_sha256: str
    file_count: int
    original_bytes: int
    registry_manifest_sha256: str | None = None


def _library_name() -> str:
    if sys.platform == "win32":
        return "courier_ffi.dll"
    if sys.platform == "darwin":
        return "libcourier_ffi.dylib"
    return "libcourier_ffi.so"


@lru_cache(maxsize=1)
def _native() -> ctypes.CDLL:
    path = os.environ.get("COURIER_FFI_LIBRARY") or str(Path(__file__).with_name(_library_name()))
    try:
        library = ctypes.CDLL(path)
        library.courier_call.argtypes = [ctypes.c_char_p]
        library.courier_call.restype = ctypes.c_void_p
        library.courier_free.argtypes = [ctypes.c_void_p]
        library.courier_free.restype = None
    except (OSError, AttributeError) as exc:
        raise CourierError("native_library", f"Could not load the Courier Rust library: {exc}") from exc
    return library


def _path(value: PathArgument) -> str:
    path = os.fspath(value)
    if not isinstance(path, str):
        raise TypeError("Courier paths must be Unicode text")
    return path


def _operation(operation: str, **fields: str) -> DatasetManifest:
    library = _native()
    request = json.dumps({"operation": operation, **fields}, ensure_ascii=True).encode()
    result = library.courier_call(request)
    if result is None:
        raise CourierError("native_response", "Courier returned no response")
    try:
        try:
            response = json.loads(ctypes.string_at(result))
            if response["ok"] is True:
                return DatasetManifest(**response["value"])
            error = response["error"]
            raise CourierError(error["kind"], error["message"])
        except (ValueError, KeyError, TypeError) as exc:
            raise CourierError("native_response", "Courier returned an invalid response") from exc
    finally:
        library.courier_free(result)


def inspect(path: PathArgument) -> DatasetManifest:
    """Read a portable dataset folder's recorded metadata."""
    return _operation("inspect", path=_path(path))


def verify(path: PathArgument) -> DatasetManifest:
    """Verify the inventory, provenance, and materialized contents."""
    return _operation("verify", path=_path(path))


def restore(transport: PathArgument, destination: PathArgument) -> DatasetManifest:
    """Restore a local Courier v3 transport export into a verified portable folder."""
    return _operation("restore", transport=_path(transport), destination=_path(destination))
