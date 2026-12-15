"""Disk operations confined to the server's working-copy root."""

import json
import os
import stat
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

from .publication import DiskPublication, _rename_exclusive, _sync_directory
from .schemas import ManifestFile


class CopyError(ValueError):
    pass


def relative_parts(value: str) -> list[str]:
    try:
        ManifestFile.safe_relative_path(value)
    except ValueError as error:
        raise CopyError("Use a path inside this working copy") from error
    if ":" in value or len(value) > 4096:
        raise CopyError("Use a path inside this working copy")
    return value.split("/")


def inside(root: Path, parts: list[str]) -> Path:
    result = root
    for part in parts:
        if result.is_symlink() or not result.is_dir():
            raise CopyError("Working-copy directory is unavailable")
        result = result / part
    mode = result.lstat().st_mode
    if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
        raise CopyError("Only regular files and folders can be managed")
    return result


def entries(folder: Path) -> Iterator[tuple[Path, os.stat_result]]:
    with os.scandir(folder) as children:
        for child in children:
            metadata = child.stat(follow_symlinks=False)
            if not (stat.S_ISDIR(metadata.st_mode) or stat.S_ISREG(metadata.st_mode)):
                raise CopyError("The working copy contains a link or special file")
            yield Path(child.path), metadata


def walk(folder: Path) -> Iterator[tuple[Path, os.stat_result]]:
    for item, metadata in entries(folder):
        yield item, metadata
        if stat.S_ISDIR(metadata.st_mode):
            yield from walk(item)


def merge_copies(root: Path, identifier: uuid.UUID, source_ids: list[uuid.UUID]) -> None:
    claimed: dict[str, tuple[str, bool]] = {}
    provenance = json.dumps({"source_working_copies": [str(key) for key in source_ids]}).encode()
    with DiskPublication(root).stage(identifier.hex) as stage:
        for key in source_ids:
            source = inside(root, [key.hex, "data"])
            for item, metadata in walk(source):
                relative = item.relative_to(source).as_posix()
                relative_parts(relative)
                directory = stat.S_ISDIR(metadata.st_mode)
                identity = relative.casefold()
                previous = claimed.get(identity)
                if previous is not None and (not directory or previous != (relative, True)):
                    raise CopyError(f"Merge conflict at {relative}")
                claimed[identity] = relative, directory
                if directory:
                    (stage.directory / "data" / relative).mkdir(parents=True, exist_ok=True)
                else:
                    with item.open("rb") as reader:
                        stage.put(
                            f"data/{relative}",
                            iter(lambda: reader.read(1024 * 1024), b""),
                            metadata.st_size,
                            datetime.fromtimestamp(metadata.st_mtime, UTC),
                        )
        stage.put("provenance/merge.json", (provenance,), len(provenance))
        stage.commit()


def edit_item(root: Path, identifier: uuid.UUID, relative_path: str, new_name: str | None) -> str:
    data = inside(root, [identifier.hex, "data"])
    old = inside(data, relative_parts(relative_path))
    if new_name is not None:
        if len(relative_parts(new_name)) != 1:
            raise CopyError("Enter a single file or folder name")
        if any(item.name.casefold() == new_name.casefold() for item, _ in entries(old.parent)):
            raise CopyError("A file or folder already has that name")
        destination = old.with_name(new_name)
        _rename_exclusive(old, destination)
        if os.name != "nt":
            _sync_directory(old.parent)
        return destination.relative_to(data).as_posix()
    trash = root / identifier.hex / "removed"
    trash.mkdir(exist_ok=True)
    inside(root, [identifier.hex, "removed"])
    destination = trash / uuid.uuid4().hex
    _rename_exclusive(old, destination)
    if os.name != "nt":
        _sync_directory(old.parent)
        _sync_directory(trash)
        _sync_directory(trash.parent)
    return destination.name
