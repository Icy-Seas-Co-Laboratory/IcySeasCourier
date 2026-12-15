"""Operations Console management of server-local working copies."""

import stat
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, joinedload, noload

from .audit import record_event
from .copy_storage import CopyError, edit_item, entries, inside, relative_parts
from .dependencies import AdminActor, Configuration, Database
from .models import Transfer, WorkingCopy

router = APIRouter(prefix="/api/v1/admin/working-copies")
CopyName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class CopyInfo(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    status: str
    error: str | None
    removed_at: datetime | None
    created_at: datetime
    updated_at: datetime

    project_id: str
    project_name: str
    source_copy_ids: list[str]
    source_transfer_id: str | None = None


class CopyList(BaseModel):
    enabled: bool
    copies: list[CopyInfo]


class NewCopy(BaseModel):
    name: CopyName
    transfer_id: str | None = Field(default=None, min_length=1, max_length=40)
    copy_ids: list[uuid.UUID] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def require_one_source_mode(self) -> "NewCopy":
        if self.transfer_id and not self.copy_ids:
            return self
        if self.transfer_id is None and len(set(self.copy_ids)) == len(self.copy_ids) >= 2:
            return self
        raise ValueError("Select one verified transfer or at least two different working copies")


class UpdateCopy(BaseModel):
    name: CopyName | None = None
    removed: bool | None = None
    retry: bool = False


class EditItem(BaseModel):
    path: str = Field(min_length=1, max_length=4096)
    new_name: str | None = Field(default=None, min_length=1, max_length=255)


def copy_root(settings: Configuration) -> Path:
    if not settings.working_copies_enabled:
        raise HTTPException(409, "Server copies are disabled on this Registry")
    return settings.working_copy_root


def lock_copy(database: Session, copy_id: uuid.UUID) -> WorkingCopy | None:
    try:
        return database.get(WorkingCopy, copy_id, with_for_update={"nowait": True})
    except OperationalError as error:
        if getattr(error.orig, "sqlstate", None) != "55P03":
            raise
        raise HTTPException(409, "This working copy is busy") from error


def ready_copy(row: WorkingCopy | None) -> WorkingCopy:
    if row is None or row.removed_at is not None:
        raise HTTPException(404, "Working copy not found")
    if row.status != "ready":
        raise HTTPException(409, "Working copy is not ready")
    return row


def copy_info(row: WorkingCopy, transfer_id: str | None) -> CopyInfo:
    return CopyInfo(
        id=row.id,
        name=row.name,
        status=row.status,
        error=row.error,
        removed_at=row.removed_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
        project_id=row.project.public_id,
        project_name=row.project.name,
        source_copy_ids=row.source_copy_ids,
        source_transfer_id=transfer_id,
    )


def source_transfer_id(database: Session, source_id: uuid.UUID | None) -> str | None:
    if source_id is None:
        return None
    return database.scalar(select(Transfer.public_id).where(Transfer.id == source_id))


@router.get("", response_model=CopyList)
def list_working_copies(database: Database, settings: Configuration, _: AdminActor) -> CopyList:
    if not settings.working_copies_enabled:
        return CopyList(enabled=False, copies=[])
    rows = database.execute(
        select(WorkingCopy, Transfer.public_id)
        .options(joinedload(WorkingCopy.project))
        .outerjoin(Transfer, Transfer.id == WorkingCopy.transfer_id)
        .order_by(WorkingCopy.created_at.desc(), WorkingCopy.id)
    )
    return CopyList(enabled=True, copies=[copy_info(row, public_id) for row, public_id in rows])


@router.post("", status_code=202, response_model=CopyInfo)
def queue_working_copy(
    payload: NewCopy, database: Database, settings: Configuration, actor: AdminActor
) -> CopyInfo:
    copy_root(settings)
    if payload.transfer_id is not None:
        transfer = database.scalar(
            select(Transfer)
            .where(Transfer.public_id == payload.transfer_id)
            .options(noload(Transfer.files), noload(Transfer.transport_objects))
            .with_for_update(of=Transfer)
        )
        if transfer is None:
            raise HTTPException(404, "Transfer not found")
        if transfer.status != "complete" or transfer.verified_at is None or not transfer.manifest:
            raise HTTPException(409, "Only verified transfers with a manifest can be copied")
        row = WorkingCopy(
            name=payload.name, project_id=transfer.project_id, transfer_id=transfer.id
        )
    else:
        sources = [
            ready_copy(database.get(WorkingCopy, key, with_for_update={"read": True}))
            for key in sorted(payload.copy_ids)
        ]
        if len({source.project_id for source in sources}) != 1:
            raise HTTPException(409, "Select copies from the same project")
        row = WorkingCopy(
            name=payload.name,
            project_id=sources[0].project_id,
            source_copy_ids=[str(key) for key in payload.copy_ids],
        )
    database.add(row)
    database.flush()
    record_event(
        database,
        actor=actor,
        action="working_copy.queued",
        object_type="working_copy",
        object_id=str(row.id),
        metadata={"transfer_id": payload.transfer_id, "source_copy_ids": row.source_copy_ids},
    )
    database.commit()
    return copy_info(row, payload.transfer_id)


@router.patch("/{copy_id}", response_model=CopyInfo)
def update_working_copy(
    copy_id: uuid.UUID,
    payload: UpdateCopy,
    database: Database,
    settings: Configuration,
    actor: AdminActor,
) -> CopyInfo:
    copy_root(settings)
    row = lock_copy(database, copy_id)
    if row is None:
        raise HTTPException(404, "Working copy not found")
    if payload.name is not None:
        row.name = payload.name
    if payload.removed is True and row.removed_at is None:
        row.removed_at = datetime.now(UTC)
    elif payload.removed is False:
        row.removed_at = None
    if payload.retry:
        if row.removed_at is not None or row.status != "failed":
            raise HTTPException(409, "Only active failed copies can be retried")
        row.status, row.error = "pending", None
    record_event(
        database,
        actor=actor,
        action="working_copy.updated",
        object_type="working_copy",
        object_id=str(row.id),
        metadata=payload.model_dump(exclude_unset=True),
    )
    database.commit()
    return copy_info(row, source_transfer_id(database, row.transfer_id))


@router.get("/{copy_id}/files")
def working_copy_files(
    copy_id: uuid.UUID,
    database: Database,
    settings: Configuration,
    _: AdminActor,
    path: str = Query(default="", max_length=4096),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=200),
) -> dict:
    root = copy_root(settings)
    ready_copy(database.get(WorkingCopy, copy_id, with_for_update={"read": True}))
    try:
        folder = inside(root, [copy_id.hex, "data", *(relative_parts(path) if path else [])])
        result = [
            {
                "name": child.name,
                "kind": "folder" if stat.S_ISDIR(metadata.st_mode) else "file",
                "size": None if stat.S_ISDIR(metadata.st_mode) else metadata.st_size,
                "modified_at": datetime.fromtimestamp(metadata.st_mtime, UTC),
            }
            for child, metadata in entries(folder)
        ]
    except (FileNotFoundError, NotADirectoryError) as error:
        raise HTTPException(404, "Working-copy folder not found") from error
    except CopyError as error:
        raise HTTPException(422, str(error)) from error
    result.sort(key=lambda item: (item["kind"] != "folder", item["name"].casefold(), item["name"]))
    return {"entries": result[offset : offset + limit], "total": len(result)}


@router.post("/{copy_id}/edit", status_code=204)
def edit_working_copy(
    copy_id: uuid.UUID,
    payload: EditItem,
    database: Database,
    settings: Configuration,
    actor: AdminActor,
) -> None:
    root = copy_root(settings)
    row = ready_copy(lock_copy(database, copy_id))
    try:
        destination = edit_item(root, copy_id, payload.path, payload.new_name)
    except FileNotFoundError as error:
        raise HTTPException(404, "Working-copy item not found") from error
    except CopyError as error:
        raise HTTPException(409, str(error)) from error
    except OSError as error:
        raise HTTPException(409, "Could not change the working-copy item") from error
    row.updated_at = datetime.now(UTC)
    record_event(
        database,
        actor=actor,
        action="working_copy.item_renamed"
        if payload.new_name is not None
        else "working_copy.item_removed",
        object_type="working_copy",
        object_id=str(row.id),
        metadata={"path": payload.path, "destination": destination},
    )
    database.commit()
