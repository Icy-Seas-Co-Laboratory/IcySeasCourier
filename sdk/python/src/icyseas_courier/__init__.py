"""Use Courier's Rust engine to transfer and verify datasets."""

from __future__ import annotations

import ctypes
import json
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, TypeVar

__all__ = [
    "CourierError",
    "DatasetManifest",
    "RegistryConnection",
    "RegistryProject",
    "RegistryUser",
    "TransferStatus",
    "connect",
    "inspect",
    "prepare",
    "restore",
    "resume",
    "status",
    "verify",
]

PathArgument = str | os.PathLike[str]
Result = TypeVar("Result")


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


@dataclass(frozen=True, slots=True)
class RegistryProject:
    """A project made available by the current invitation."""

    id: str
    name: str
    project_code: str
    project_id: str | None = None
    short_name: str | None = None
    description: str | None = None
    status: str | None = None
    created_at: str | None = None


@dataclass(frozen=True, slots=True)
class RegistryUser:
    """A user identity bound to a named invitation."""

    id: str
    display_name: str


@dataclass(frozen=True, slots=True)
class RegistryConnection:
    """Public details of the workspace's Registry connection."""

    registry: str
    projects: tuple[RegistryProject, ...]
    purpose: Literal["upload", "download"]
    user: RegistryUser | None = None


@dataclass(frozen=True, slots=True)
class TransferStatus:
    """Durable progress of a transfer associated with a workspace."""

    transfer_id: str
    status: str
    confirmed_bytes: int
    total_bytes: int
    server_transfer_id: str | None = None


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


def _operation(
    operation: str, decode: Callable[[dict[str, Any]], Result], **fields: str | bool | int
) -> Result:
    library = _native()
    request = json.dumps({"operation": operation, **fields}, ensure_ascii=True).encode()
    result = library.courier_call(request)
    if result is None:
        raise CourierError("native_response", "Courier returned no response")
    try:
        try:
            response = json.loads(ctypes.string_at(result))
            if response["ok"] is True:
                value = response["value"]
                if not isinstance(value, dict):
                    raise TypeError("native result must be an object")
                return decode(value)
            error = response["error"]
            raise CourierError(error["kind"], error["message"])
        except (ValueError, KeyError, TypeError) as exc:
            raise CourierError("native_response", "Courier returned an invalid response") from exc
    finally:
        library.courier_free(result)


def _dataset(value: dict[str, Any]) -> DatasetManifest:
    return DatasetManifest(**value)


def _connection(value: dict[str, Any]) -> RegistryConnection:
    user = value.get("user")
    return RegistryConnection(
        registry=value["registry"],
        projects=tuple(RegistryProject(**project) for project in value["projects"]),
        purpose=value["purpose"],
        user=RegistryUser(**user) if user is not None else None,
    )


def _transfer(value: dict[str, Any]) -> TransferStatus:
    return TransferStatus(**value)


def inspect(path: PathArgument) -> DatasetManifest:
    """Read a portable dataset folder's recorded metadata."""
    return _operation("inspect", _dataset, path=_path(path))


def verify(path: PathArgument) -> DatasetManifest:
    """Verify the inventory, provenance, and materialized contents."""
    return _operation("verify", _dataset, path=_path(path))


def restore(transport: PathArgument, destination: PathArgument) -> DatasetManifest:
    """Restore a local Courier v3 transport export into a verified portable folder."""
    return _operation("restore", _dataset, transport=_path(transport), destination=_path(destination))


def connect(workspace: PathArgument, registry: str, invitation: str) -> RegistryConnection:
    """Exchange an invitation and save the session in the transfer workspace."""
    return _operation(
        "connect", _connection, workspace=_path(workspace), registry=registry, invitation=invitation
    )


def prepare(workspace: PathArgument, source: PathArgument, project: str) -> TransferStatus:
    """Inventory a source folder and prepare it for transfer to an authorized project."""
    return _operation(
        "prepare", _transfer, workspace=_path(workspace), source=_path(source), project=project
    )


def resume(
    workspace: PathArgument, transfer_id: str, *, stop_after_parts: int | None = None
) -> TransferStatus:
    """Upload or resume a prepared transfer, with an optional limit on new parts."""
    fields: dict[str, str | int] = {"workspace": _path(workspace), "transfer_id": transfer_id}
    if stop_after_parts is not None:
        if not isinstance(stop_after_parts, int) or isinstance(stop_after_parts, bool):
            raise TypeError("stop_after_parts must be an integer")
        if stop_after_parts <= 0:
            raise ValueError("stop_after_parts must be positive")
        fields["stop_after_parts"] = stop_after_parts
    return _operation("resume", _transfer, **fields)


def status(workspace: PathArgument, transfer_id: str, *, refresh: bool = False) -> TransferStatus:
    """Read transfer progress, optionally refreshing it from the Registry."""
    if not isinstance(refresh, bool):
        raise TypeError("refresh must be a bool")
    return _operation(
        "status", _transfer, workspace=_path(workspace), transfer_id=transfer_id, refresh=refresh
    )
