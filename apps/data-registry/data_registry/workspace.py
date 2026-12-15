"""Project-scoped transfer and folder metadata for the Courier workspace."""

from datetime import datetime
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import defer, noload

from .dependencies import CourierIdentity, Database
from .models import Transfer
from .schemas import ManifestFile

router = APIRouter(prefix="/api/v1/workspace")


class TransferEntry(BaseModel):
    transfer_id: str
    project_id: str
    source_name: str
    status: str
    file_count: int
    original_bytes: int
    created_at: datetime
    verified_at: datetime | None


class FolderEntry(BaseModel):
    name: str
    kind: Literal["folder", "file"]
    size: int
    modified_at: datetime | None = None


class FolderPage(BaseModel):
    entries: list[FolderEntry]
    total: int


def accessible_transfers(identity: CourierIdentity):
    projects = [project.id for project in identity.invitation.accessible_projects]
    query = (
        select(Transfer)
        .where(Transfer.project_id.in_(projects))
        .options(noload(Transfer.files), noload(Transfer.transport_objects))
    )
    if identity.invitation.purpose == "download":
        return query.where(Transfer.status == "complete", Transfer.verified_at.is_not(None))
    if identity.invitation.sso_purpose is not None:
        return query.where(Transfer.invitation_id == identity.invitation_id)
    return query.where(Transfer.client_session_id == identity.id)


@router.get("/transfers", response_model=list[TransferEntry])
def list_transfers(
    database: Database, identity: CourierIdentity, response: Response
) -> list[TransferEntry]:
    response.headers["Cache-Control"] = "no-store"
    transfers = database.scalars(
        accessible_transfers(identity)
        .options(defer(Transfer.manifest))
        .order_by(Transfer.created_at.desc(), Transfer.id)
    )
    return [
        TransferEntry(
            transfer_id=transfer.public_id,
            project_id=transfer.project_public_id,
            source_name=transfer.source_name,
            status=transfer.status,
            file_count=transfer.file_count,
            original_bytes=transfer.original_bytes,
            created_at=transfer.created_at,
            verified_at=transfer.verified_at,
        )
        for transfer in transfers
    ]


@router.get("/transfers/{transfer_id}/folder", response_model=FolderPage)
def browse_folder(
    transfer_id: str,
    database: Database,
    identity: CourierIdentity,
    response: Response,
    path: str = Query(default="", max_length=4096),
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=200),
) -> FolderPage:
    if path:
        try:
            ManifestFile.safe_relative_path(path)
        except ValueError as error:
            raise HTTPException(422, "Invalid folder path") from error
    transfer = database.scalar(
        accessible_transfers(identity).where(Transfer.public_id == transfer_id)
    )
    if transfer is None:
        raise HTTPException(404, "Transfer not found")
    if transfer.manifest is None:
        raise HTTPException(409, "The transfer inventory is not available yet")
    prefix = f"{path}/" if path else ""
    folders: dict[str, int] = {}
    files: list[FolderEntry] = []
    for file in transfer.manifest["files"]:
        if not file["path"].startswith(prefix):
            continue
        name, separator, _ = file["path"][len(prefix) :].partition("/")
        if separator:
            folders[name] = folders.get(name, 0) + file["size"]
        else:
            files.append(
                FolderEntry(name=name, kind="file", size=file["size"], modified_at=file["mtime"])
            )
    if path and not (folders or files):
        raise HTTPException(404, "Folder not found")
    entries = [FolderEntry(name=name, kind="folder", size=size) for name, size in folders.items()]
    entries.extend(files)
    entries.sort(key=lambda entry: (entry.kind != "folder", entry.name.casefold(), entry.name))
    response.headers["Cache-Control"] = "no-store"
    return FolderPage(entries=entries[offset : offset + limit], total=len(entries))
