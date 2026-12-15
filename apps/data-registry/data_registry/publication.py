"""Publish independently verified Courier v3 files as portable dataset folders."""

from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import logging
import os
import re
import sys
import tempfile
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO, Protocol

from pydantic import ValidationError

from .models import Transfer, TransferFile
from .retrieve import RetrievalError, _digest, reconstruct_object
from .schemas import TransferManifest
from .storage import ObjectStorage

SCHEMA = "icy-seas-courier-dataset"
VERSION = 1
CHUNK_SIZE = 1024 * 1024
MULTIPART_CHUNK_SIZE = 8 * CHUNK_SIZE
MAXIMUM_PARTS = 10_000
GENERATION = re.compile(r"[0-9a-f]{32}")
SHA256 = re.compile(r"[0-9a-f]{64}")
logger = logging.getLogger(__name__)


class PublicationError(RuntimeError):
    pass


@dataclass(frozen=True)
class PublishedDataset:
    manifest: dict
    locator: str


class _Stage(Protocol):
    locator: str

    def put(
        self,
        path: str,
        chunks: Iterable[bytes],
        size: int,
        modified_at: datetime | None = None,
    ) -> None: ...

    def commit(self) -> None: ...


def _parts(path: str) -> list[str]:
    parts = path.split("/")
    if any(part in {"", ".", ".."} for part in parts) or any(
        character in path for character in ("\\", ":", "\x00")
    ):
        raise PublicationError(f"unsafe publication path: {path!r}")
    return parts


def _generation_id(value: str) -> str:
    if not GENERATION.fullmatch(value):
        raise PublicationError("invalid publication generation")
    return value


def _json(value: dict) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()


def _chunks(reader: BinaryIO) -> Iterator[bytes]:
    while chunk := reader.read(CHUNK_SIZE):
        yield chunk


def _verified_chunks(reader: BinaryIO, record: TransferFile) -> Iterator[bytes]:
    digest = _digest(record.hash_algorithm)
    size = 0
    for chunk in _chunks(reader):
        size += len(chunk)
        if size > record.original_size:
            raise PublicationError(f"file exceeds manifest size: {record.relative_path}")
        digest.update(chunk)
        yield chunk
    if size != record.original_size or digest.hexdigest() != record.original_sha256:
        raise PublicationError(f"file does not match the manifest: {record.relative_path}")


def _entry_matches(record: TransferFile, entry: dict) -> bool:
    return (
        entry["size"] == record.original_size
        and entry["digest"]["algorithm"] == record.hash_algorithm
        and entry["digest"]["value"] == record.original_sha256
        and entry["transport"]["member_index"] == record.member_index
        and entry["transport"]["object_id"] == str(record.transport_object_id)
    )


def _inventory_paths(manifest: dict) -> dict[str, dict]:
    entries = {}
    normalized = set()
    for row in manifest["files"]:
        path = row["path"]
        _parts(path)
        folded = path.lower()
        if folded in normalized:
            raise PublicationError(f"duplicate or case-colliding publication path: {path!r}")
        entries[path] = row
        normalized.add(folded)
    for path in normalized:
        parent = path.rpartition("/")[0]
        while parent:
            if parent in normalized:
                raise PublicationError(f"publication file and directory collide: {parent!r}")
            parent = parent.rpartition("/")[0]
    return entries


def _write_metadata(
    stage: _Stage,
    transfer: Transfer,
    source: dict,
    source_bytes: bytes,
    entries: dict[str, dict],
) -> dict:
    inventory_digest = hashlib.sha256()
    with tempfile.SpooledTemporaryFile(max_size=MULTIPART_CHUNK_SIZE) as inventory:
        for path in sorted(entries):
            entry = entries[path]
            line = _json({key: entry[key] for key in ("digest", "mtime", "path", "size")}) + b"\n"
            inventory_digest.update(line)
            inventory.write(line)
        inventory_bytes = inventory.tell()
        inventory.seek(0)
        stage.put("files.jsonl", _chunks(inventory), inventory_bytes)

    digest = inventory_digest.hexdigest()
    source_digest = hashlib.sha256(source_bytes).hexdigest()
    manifest = {
        "schema": SCHEMA,
        "version": VERSION,
        "dataset_id": digest,
        "project": source["project"],
        "source_name": source["source"]["name"],
        "source_transfer_id": source["transfer_id"],
        "source_manifest_sha256": source_digest,
        "registry_manifest_sha256": transfer.manifest_sha256,
        "inventory_sha256": digest,
        "file_count": transfer.file_count,
        "original_bytes": transfer.original_bytes,
    }
    verified_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    event = (
        _json(
            {
                "event": "dataset.restored",
                "occurred_at": verified_at,
                "source_transfer_id": source["transfer_id"],
                "file_count": transfer.file_count,
            }
        )
        + b"\n"
    )
    receipt = _json(
        {
            "schema": SCHEMA,
            "version": VERSION,
            "dataset_id": digest,
            "inventory_sha256": digest,
            "source_manifest_sha256": source_digest,
            "events_sha256": hashlib.sha256(event).hexdigest(),
            "verified_at": verified_at,
            "file_count": transfer.file_count,
            "original_bytes": transfer.original_bytes,
        }
    )
    for path, content in (
        ("provenance/source-manifest-v3.json", source_bytes),
        ("provenance/events.jsonl", event),
        ("provenance/receipt.json", receipt),
        ("manifest.json", _json(manifest)),
    ):
        stage.put(path, (content,), len(content))
    return manifest


def publish_transfer(
    transfer: Transfer,
    source_storage: ObjectStorage,
    target: DiskPublication | SeaweedPublication,
    generation: str,
) -> PublishedDataset:
    """Reconstruct a verified transfer into a private generation and commit its bytes."""
    source = transfer.manifest
    if transfer.status != "complete" or source is None:
        raise PublicationError("publication requires a verified transfer and its v3 manifest")
    if transfer.manifest_sha256 is None or not SHA256.fullmatch(transfer.manifest_sha256):
        raise PublicationError("verified transfer has no valid Registry manifest digest")
    source_bytes = _json(source)
    if hashlib.sha256(source_bytes).hexdigest() != transfer.manifest_sha256:
        raise PublicationError("source snapshot differs from its Registry manifest digest")
    try:
        parsed = TransferManifest.model_validate(source)
    except ValidationError as error:
        raise PublicationError("source snapshot is not a valid v3 manifest") from error
    if (
        parsed.transfer_id != transfer.public_id
        or parsed.summary.file_count != transfer.file_count
        or parsed.summary.original_bytes != transfer.original_bytes
    ):
        raise PublicationError("source manifest does not match the verified transfer")
    entries = _inventory_paths(source)
    remaining = set(entries)
    modified_times = {file.path: file.mtime for file in parsed.files}
    with target.stage(generation) as stage:

        def restore_file(reader: BinaryIO, record: TransferFile) -> None:
            path = record.relative_path
            if path not in remaining or not _entry_matches(record, entries[path]):
                raise PublicationError(f"file record does not match v3 manifest: {path!r}")
            stage.put(
                f"data/{path}",
                _verified_chunks(reader, record),
                record.original_size,
                modified_times[path],
            )
            remaining.remove(path)

        try:
            for item in sorted(transfer.transport_objects, key=lambda item: item.id):
                reconstruct_object(source_storage, item, restore_file)
        except RetrievalError as error:
            raise PublicationError(str(error)) from error
        if remaining:
            raise PublicationError("transport omitted files from the verified manifest")
        manifest = _write_metadata(stage, transfer, source, source_bytes, entries)
        stage.commit()
        return PublishedDataset(manifest=manifest, locator=stage.locator)


class DiskPublication:
    def __init__(self, root: Path) -> None:
        self.root = root

    @contextmanager
    def stage(self, generation: str) -> Iterator[_DiskStage]:
        locator = _generation_id(generation)
        self.root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=f".{locator}-", dir=self.root) as directory:
            staging = Path(directory)
            (staging / "data").mkdir()
            yield _DiskStage(self.root, staging, locator)

    def file_path(self, locator: str, relative_path: str) -> Path:
        path = self.root / _generation_id(locator)
        for part in ("data", *_parts(relative_path)):
            if path.is_symlink() or not path.is_dir():
                raise PublicationError("published data directory is unavailable")
            path /= part
        if path.is_symlink() or not path.is_file():
            raise PublicationError("published data file is unavailable")
        return path


@dataclass
class _DiskStage:
    root: Path
    directory: Path
    locator: str

    def put(
        self,
        path: str,
        chunks: Iterable[bytes],
        size: int,
        modified_at: datetime | None = None,
    ) -> None:
        destination = self.directory.joinpath(*_parts(path))
        destination.parent.mkdir(parents=True, exist_ok=True)
        with destination.open("xb") as output:
            written = sum(output.write(chunk) for chunk in chunks)
            if written != size:
                raise PublicationError(f"staged file size differs from the manifest: {path!r}")
            output.flush()
            if modified_at is not None:
                if modified_at.tzinfo is None:
                    modified_at = modified_at.replace(tzinfo=UTC)
                delta = modified_at - datetime(1970, 1, 1, tzinfo=UTC)
                nanos = (
                    delta.days * 86400 + delta.seconds
                ) * 1_000_000_000 + delta.microseconds * 1_000
                os.utime(destination, ns=(nanos, nanos))
            os.fsync(output.fileno())

    def commit(self) -> None:
        if os.name != "nt":
            for directory, _, _ in os.walk(self.directory, topdown=False):
                _sync_directory(directory)
            _sync_directory(self.root)
        _rename_exclusive(self.directory, self.root / self.locator)
        if os.name != "nt":
            _sync_directory(self.root)


def _sync_directory(path: Path | str) -> None:
    handle = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def _rename_exclusive(source: Path, destination: Path) -> None:
    if os.name == "nt":
        os.rename(source, destination)
        return
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "linux":
        rename = getattr(libc, "renameat2", None)
        at_fdcwd, rename_noreplace = -100, 1
        arguments = (
            at_fdcwd,
            os.fsencode(source),
            at_fdcwd,
            os.fsencode(destination),
            rename_noreplace,
        )
    elif sys.platform == "darwin":
        rename = getattr(libc, "renamex_np", None)
        rename_excl = 4
        arguments = (os.fsencode(source), os.fsencode(destination), rename_excl)
    else:
        rename = None
    if rename is None:
        raise PublicationError("this platform cannot publish disk generations without replacement")
    if rename(*arguments):
        code = ctypes.get_errno()
        raise OSError(code or errno.EIO, os.strerror(code or errno.EIO), destination)


class SeaweedPublication:
    def __init__(self, storage: ObjectStorage, prefix: str) -> None:
        self.storage = storage
        self.prefix = "/".join(_parts(prefix))

    @contextmanager
    def stage(self, generation: str) -> Iterator[_SeaweedStage]:
        stage = _SeaweedStage(self.storage, f"{self.prefix}/{_generation_id(generation)}")
        self.storage.ensure_bucket()
        try:
            yield stage
        finally:
            if not stage.committed:
                stage.cleanup()

    def authorize_download(self, locator: str, relative_path: str) -> str:
        prefix, _, generation = locator.rpartition("/")
        if prefix != self.prefix:
            raise PublicationError("invalid SeaweedFS publication locator")
        _generation_id(generation)
        key = f"{locator}/data/{'/'.join(_parts(relative_path))}"
        return self.storage.authorize_download(key)


class _SeaweedStage:
    def __init__(self, storage: ObjectStorage, locator: str) -> None:
        self.storage = storage
        self.locator = locator
        self.written: list[str] = []
        self.committed = False

    def put(
        self,
        path: str,
        chunks: Iterable[bytes],
        size: int,
        modified_at: datetime | None = None,
    ) -> None:
        key = f"{self.locator}/{'/'.join(_parts(path))}"
        if size <= MULTIPART_CHUNK_SIZE:
            data = b"".join(chunks)
            if len(data) != size:
                raise PublicationError(f"staged object size differs from the manifest: {path!r}")
            self.storage.internal.put_object(
                Bucket=self.storage.bucket, Key=key, Body=data, IfNoneMatch="*"
            )
        else:
            self._put_multipart(key, chunks, size)
        self.written.append(key)

    def _put_multipart(self, key: str, chunks: Iterable[bytes], size: int) -> None:
        upload_id = self.storage.create_multipart(key)
        part_limit = max(MULTIPART_CHUNK_SIZE, (size + MAXIMUM_PARTS - 1) // MAXIMUM_PARTS)
        parts = []
        written = 0
        try:
            with tempfile.SpooledTemporaryFile(max_size=MULTIPART_CHUNK_SIZE) as part:
                for chunk in chunks:
                    written += part.write(chunk)
                    if part.tell() >= part_limit:
                        parts.append(self._upload_part(key, upload_id, len(parts) + 1, part))
                if part.tell():
                    parts.append(self._upload_part(key, upload_id, len(parts) + 1, part))
                if written != size:
                    raise PublicationError("staged object size does not match the manifest")
                self.storage.internal.complete_multipart_upload(
                    Bucket=self.storage.bucket,
                    Key=key,
                    UploadId=upload_id,
                    MultipartUpload={"Parts": parts},
                    IfNoneMatch="*",
                )
        except Exception:
            with suppress(Exception):
                self.storage.abort_multipart(key, upload_id)
            raise

    def _upload_part(self, key: str, upload_id: str, number: int, part: BinaryIO) -> dict:
        part.seek(0)
        result = self.storage.internal.upload_part(
            Bucket=self.storage.bucket,
            Key=key,
            UploadId=upload_id,
            PartNumber=number,
            Body=part,
        )
        part.seek(0)
        part.truncate()
        return {"PartNumber": number, "ETag": result["ETag"]}

    def commit(self) -> None:
        self.committed = True

    def cleanup(self) -> None:
        for key in reversed(self.written):
            try:
                self.storage.delete_object(key)
            except Exception:
                logger.warning("Could not remove an incomplete publication object")
