import hashlib
import json
import shlex
import uuid
from datetime import UTC, datetime, timedelta
from typing import Literal
from urllib.parse import quote, urlencode

from fastapi import APIRouter, HTTPException, Response, status
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from .audit import record_event
from .build_info import REGISTRY_BUILD, REGISTRY_VERSION
from .db import engine
from .dependencies import (
    AdminActor,
    AdminSessionToken,
    Configuration,
    CourierIdentity,
    Database,
    Storage,
)
from .identity import new_transfer_id, project_public_id
from .models import (
    AdminSecurity,
    AuditEvent,
    CourierSession,
    DatasetPublication,
    Project,
    Transfer,
    TransferFile,
    TransferObject,
    TransportPart,
    UploadInvitation,
    User,
    WorkingCopy,
)
from .schemas import (
    AdminAuthenticationRequest,
    AdminAuthenticationStatus,
    AdminDownloadObject,
    AdminDownloadPlan,
    AdminInvitationResponse,
    AdminOverviewResponse,
    AdminSessionResponse,
    AdminSetupConfirm,
    AdminSetupResponse,
    AdminSetupStart,
    AdminTransferDetail,
    AdminTransferSummary,
    AuditEventResponse,
    BuildInfoResponse,
    CompleteMultipartRequest,
    CompleteMultipartResponse,
    DatasetPublicationStatus,
    DownloadDatasetSummary,
    DownloadObject,
    DownloadPlan,
    FinalizeTransferResponse,
    HealthResponse,
    InvitationCreate,
    InvitationExchange,
    InvitationResponse,
    InvitationUpdate,
    ManifestResponse,
    MultipartResponse,
    ObjectStatusResponse,
    PartAuthorizationResponse,
    PartsResponse,
    ProjectCreate,
    ProjectId,
    ProjectResponse,
    ProjectUpdate,
    PublishedFileAuthorization,
    PublishedFileRequest,
    SessionAuthorization,
    SessionRefresh,
    SessionResponse,
    SystemConfigResponse,
    TransferCreate,
    TransferManifest,
    TransferResponse,
    TransferStatusResponse,
    UploadedPart,
    UserProfile,
    UserProfileUpdate,
    VerificationFileResponse,
)
from .security import (
    decrypt_invitation_code,
    decrypt_totp_secret,
    encrypt_invitation_code,
    encrypt_totp_secret,
    generate_admin_session_token,
    generate_invitation_code,
    generate_refresh_token,
    generate_session_token,
    generate_totp_secret,
    hash_token,
    matching_totp_step,
    secrets_equal,
)

router = APIRouter()
admin = APIRouter(prefix="/api/v1/admin", tags=["administration"])
client = APIRouter(prefix="/api/v1", tags=["courier"])


@client.get("/version", response_model=BuildInfoResponse)
def build_info() -> BuildInfoResponse:
    """Report non-sensitive version and build metadata for support diagnostics."""
    return BuildInfoResponse(
        service="Icy Seas Data Registry",
        version=REGISTRY_VERSION,
        build=REGISTRY_BUILD,
    )


def owned_transfer(database: Database, identity: CourierIdentity, transfer_id: str) -> Transfer:
    if identity.invitation.purpose != "upload":
        raise HTTPException(status_code=403, detail="invitation is read-only")
    transfer = database.scalar(select(Transfer).where(Transfer.public_id == transfer_id))
    if transfer is None:
        raise HTTPException(status_code=404, detail="transfer not found")
    if identity.invitation.sso_purpose is not None:
        if transfer.invitation_id != identity.invitation_id or not any(
            project.id == transfer.project_id for project in identity.invitation.accessible_projects
        ):
            raise HTTPException(status_code=403, detail="transfer outside SSO project grant")
    elif transfer.client_session_id != identity.id:
        raise HTTPException(status_code=403, detail="transfer belongs to another session")
    return transfer


def owned_file(
    database: Database,
    identity: CourierIdentity,
    transfer_id: str,
    file_id: uuid.UUID,
) -> tuple[Transfer, TransferFile]:
    transfer = owned_transfer(database, identity, transfer_id)
    transfer_file = database.scalar(
        select(TransferFile).where(
            TransferFile.id == file_id, TransferFile.transfer_id == transfer.id
        )
    )
    if transfer_file is None:
        raise HTTPException(status_code=404, detail="transfer file not found")
    return transfer, transfer_file


def owned_object(
    database: Database,
    identity: CourierIdentity,
    transfer_id: str,
    object_id: uuid.UUID,
) -> tuple[Transfer, TransferObject]:
    transfer = owned_transfer(database, identity, transfer_id)
    transport_object = database.scalar(
        select(TransferObject).where(
            TransferObject.id == object_id, TransferObject.transfer_id == transfer.id
        )
    )
    if transport_object is None:
        raise HTTPException(status_code=404, detail="transport object not found")
    return transfer, transport_object


@router.get("/health", response_model=HealthResponse)
def health() -> HealthResponse:
    return HealthResponse(status="ok")


@router.get("/ready", response_model=HealthResponse)
def ready() -> HealthResponse:
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
    except Exception as error:
        raise HTTPException(status_code=503, detail="database unavailable") from error
    return HealthResponse(status="ready")


@client.get("/system/config", response_model=SystemConfigResponse)
def system_config(settings: Configuration) -> SystemConfigResponse:
    return SystemConfigResponse(hash_algorithm=settings.hash_algorithm)


def _admin_security(database: Database, *, for_update: bool = False) -> AdminSecurity | None:
    query = select(AdminSecurity).where(AdminSecurity.id == 1)
    return database.scalar(query.with_for_update() if for_update else query)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _check_admin_key(value: str, settings: Configuration) -> None:
    if not secrets_equal(value, settings.admin_api_key.get_secret_value()):
        raise HTTPException(status_code=401, detail="invalid administrator credentials")


def _admin_session(settings: Configuration) -> AdminSessionResponse:
    token, expires_at = generate_admin_session_token(settings)
    return AdminSessionResponse(access_token=token, expires_at=expires_at)


@admin.get("/authentication/status", response_model=AdminAuthenticationStatus)
def admin_authentication_status(database: Database) -> AdminAuthenticationStatus:
    security = _admin_security(database)
    return AdminAuthenticationStatus(
        configured=security is not None and security.configured_at is not None
    )


@admin.post("/authentication/setup", response_model=AdminSetupResponse)
def start_admin_totp_setup(
    payload: AdminSetupStart, database: Database, settings: Configuration
) -> AdminSetupResponse:
    _check_admin_key(payload.admin_key, settings)
    security = _admin_security(database, for_update=True)
    if security is not None and security.configured_at is not None:
        raise HTTPException(status_code=409, detail="administrator TOTP is already configured")

    now = datetime.now(UTC)
    expires_at = now + timedelta(seconds=settings.admin_totp_setup_lifetime_seconds)
    secret = generate_totp_secret()
    if security is None:
        security = AdminSecurity(id=1, encrypted_totp_secret="")
        database.add(security)
    security.encrypted_totp_secret = encrypt_totp_secret(secret, settings)
    security.setup_expires_at = expires_at
    security.last_used_totp_step = None
    database.commit()

    issuer = "Icy Seas Courier"
    label = quote(f"{issuer}:admin")
    provisioning_uri = f"otpauth://totp/{label}?{urlencode({'secret': secret, 'issuer': issuer})}"
    return AdminSetupResponse(
        secret=secret,
        provisioning_uri=provisioning_uri,
        expires_at=expires_at,
    )


@admin.post("/authentication/setup/confirm", response_model=AdminSessionResponse)
def confirm_admin_totp_setup(
    payload: AdminSetupConfirm, database: Database, settings: Configuration
) -> AdminSessionResponse:
    _check_admin_key(payload.admin_key, settings)
    security = _admin_security(database, for_update=True)
    now = datetime.now(UTC)
    if (
        security is None
        or security.configured_at is not None
        or security.setup_expires_at is None
        or _aware(security.setup_expires_at) <= now
    ):
        raise HTTPException(status_code=409, detail="administrator TOTP setup is unavailable")
    secret = decrypt_totp_secret(security.encrypted_totp_secret, settings)
    step = matching_totp_step(secret, payload.totp_code, timestamp=now.timestamp())
    if step is None:
        raise HTTPException(status_code=401, detail="invalid administrator credentials")
    security.configured_at = now
    security.setup_expires_at = None
    security.last_used_totp_step = step
    record_event(
        database,
        actor="admin",
        action="admin.totp.configured",
        object_type="admin_security",
        object_id="primary",
    )
    database.commit()
    return _admin_session(settings)


@admin.post("/authentication/session", response_model=AdminSessionResponse)
def create_admin_session(
    payload: AdminAuthenticationRequest, database: Database, settings: Configuration
) -> AdminSessionResponse:
    _check_admin_key(payload.admin_key, settings)
    security = _admin_security(database, for_update=True)
    if security is None or security.configured_at is None:
        raise HTTPException(status_code=409, detail="administrator TOTP setup is required")
    now = datetime.now(UTC)
    secret = decrypt_totp_secret(security.encrypted_totp_secret, settings)
    step = matching_totp_step(secret, payload.totp_code, timestamp=now.timestamp())
    if step is None or (
        security.last_used_totp_step is not None and step <= security.last_used_totp_step
    ):
        raise HTTPException(status_code=401, detail="invalid or already used one-time code")
    security.last_used_totp_step = step
    record_event(
        database,
        actor="admin",
        action="admin.session.created",
        object_type="admin_security",
        object_id="primary",
    )
    database.commit()
    return _admin_session(settings)


@admin.post("/authentication/renew", response_model=AdminSessionResponse)
def renew_admin_session(_: AdminSessionToken, settings: Configuration) -> AdminSessionResponse:
    return _admin_session(settings)


@admin.post("/projects", response_model=ProjectResponse, status_code=status.HTTP_201_CREATED)
def create_project(payload: ProjectCreate, database: Database, actor: AdminActor) -> Project:
    for _ in range(8):
        identity = uuid.uuid4()
        # Existing v3 clients still require a P-prefixed compatibility alias.
        code = payload.project_code or f"P{identity.int % 100_000:05d}"
        project = Project(
            id=identity,
            public_id=project_public_id(identity),
            project_code=code,
            name=payload.name,
            short_name=payload.short_name or payload.project_code or payload.name[:80].rstrip(),
            description=payload.description,
        )
        database.add(project)
        try:
            database.flush()
        except IntegrityError as error:
            database.rollback()
            if payload.project_code and database.scalar(
                select(Project.id).where(Project.project_code == code)
            ):
                raise HTTPException(
                    status_code=409, detail="project code already exists"
                ) from error
            continue
        record_event(
            database,
            actor=actor,
            action="project.created",
            object_type="project",
            object_id=project.public_id,
            metadata={"project_code": code},
        )
        database.commit()
        database.refresh(project)
        return project
    raise HTTPException(status_code=409, detail="could not allocate a unique project identity")


@admin.patch("/projects/{project_id}", response_model=ProjectResponse)
def update_project(
    project_id: ProjectId, payload: ProjectUpdate, database: Database, actor: AdminActor
) -> Project:
    project = database.scalar(
        select(Project).where(Project.public_id == project_id).with_for_update(of=Project)
    )
    if project is None:
        raise HTTPException(status_code=404, detail="project not found")
    changes = payload.model_dump(exclude_unset=True)
    for field, value in changes.items():
        setattr(project, field, value)
    record_event(
        database,
        actor=actor,
        action="project.updated",
        object_type="project",
        object_id=project.public_id,
        metadata={"changed_fields": sorted(changes)},
    )
    database.commit()
    return project


@admin.get("/projects", response_model=list[ProjectResponse])
def list_projects(database: Database, _: AdminActor) -> list[Project]:
    return list(database.scalars(select(Project).order_by(Project.project_code)))


@admin.post("/users", response_model=UserProfile, status_code=status.HTTP_201_CREATED)
def create_user_profile(payload: UserProfileUpdate, database: Database, actor: AdminActor) -> User:
    user = User(display_name=payload.display_name)
    database.add(user)
    database.flush()
    record_event(
        database,
        actor=actor,
        action="user.created",
        object_type="user",
        object_id=str(user.id),
    )
    database.commit()
    return user


@admin.get("/users", response_model=list[UserProfile])
def list_user_profiles(database: Database, _: AdminActor) -> list[User]:
    return list(database.scalars(select(User).order_by(User.display_name, User.id)))


@admin.get("/overview", response_model=AdminOverviewResponse)
def admin_overview(
    database: Database, _: AdminActor, settings: Configuration
) -> AdminOverviewResponse:
    now = datetime.now(UTC)
    statuses = dict(
        database.execute(select(Transfer.status, func.count()).group_by(Transfer.status)).all()
    )
    return AdminOverviewResponse(
        projects=database.scalar(select(func.count()).select_from(Project)) or 0,
        active_invitations=database.scalar(
            select(func.count())
            .select_from(UploadInvitation)
            .where(
                UploadInvitation.sso_purpose.is_(None),
                UploadInvitation.revoked_at.is_(None),
                UploadInvitation.expires_at > now,
            )
        )
        or 0,
        total_transfers=sum(statuses.values()),
        active_transfers=sum(
            statuses.get(value, 0) for value in ("draft", "uploading", "finalizing", "verifying")
        ),
        failed_transfers=statuses.get("failed", 0),
        completed_transfers=statuses.get("complete", 0),
        original_bytes=database.scalar(select(func.coalesce(func.sum(Transfer.original_bytes), 0)))
        or 0,
        transport_bytes=database.scalar(select(func.coalesce(func.sum(TransportPart.size), 0)))
        or 0,
        hash_algorithm=settings.hash_algorithm,
    )


def invitation_detail(item: UploadInvitation, settings: Configuration) -> AdminInvitationResponse:
    return AdminInvitationResponse(
        id=item.id,
        invitation_code=(
            decrypt_invitation_code(item.code_ciphertext, settings)
            if item.code_ciphertext
            else None
        ),
        expires_at=item.expires_at,
        project_codes=sorted(project.project_code for project in item.projects),
        project_ids=sorted(project.public_id for project in item.projects),
        user_id=item.user_id,
        maximum_transfer_bytes=item.maximum_transfer_bytes,
        maximum_uses=item.maximum_uses,
        use_count=item.use_count,
        created_by=item.created_by,
        created_at=item.created_at,
        revoked_at=item.revoked_at,
        purpose=item.purpose,
    )


@admin.get("/invitations", response_model=list[AdminInvitationResponse])
def list_invitations(
    database: Database, settings: Configuration, _: AdminActor
) -> list[AdminInvitationResponse]:
    invitations = database.scalars(
        select(UploadInvitation)
        .where(UploadInvitation.sso_purpose.is_(None))
        .order_by(UploadInvitation.created_at.desc())
    ).all()
    return [invitation_detail(item, settings) for item in invitations]


@admin.get("/invitations/{invitation_id}", response_model=AdminInvitationResponse)
def get_invitation(
    invitation_id: uuid.UUID, database: Database, settings: Configuration, _: AdminActor
) -> AdminInvitationResponse:
    invitation = database.get(UploadInvitation, invitation_id)
    if invitation is None or invitation.sso_purpose is not None:
        raise HTTPException(status_code=404, detail="invitation not found")
    return invitation_detail(invitation, settings)


def resolve_invitation_projects(
    database: Database, project_ids: list[str] | None, project_codes: list[str] | None
) -> list[Project]:
    selectors = project_ids if project_ids is not None else project_codes
    assert selectors is not None
    column = Project.public_id if project_ids is not None else Project.project_code
    projects = list(database.scalars(select(Project).where(column.in_(selectors))))
    matched = {
        project.public_id if project_ids is not None else project.project_code
        for project in projects
    }
    missing = sorted(set(selectors) - matched)
    if missing:
        raise HTTPException(status_code=404, detail={"missing_projects": missing})
    return projects


@admin.patch("/invitations/{invitation_id}", response_model=AdminInvitationResponse)
def update_invitation(
    invitation_id: uuid.UUID,
    payload: InvitationUpdate,
    database: Database,
    settings: Configuration,
    actor: AdminActor,
) -> AdminInvitationResponse:
    invitation = database.scalar(
        select(UploadInvitation).where(UploadInvitation.id == invitation_id).with_for_update()
    )
    if invitation is None or invitation.sso_purpose is not None:
        raise HTTPException(status_code=404, detail="invitation not found")
    if invitation.revoked_at is not None:
        raise HTTPException(status_code=409, detail="revoked invitations cannot be edited")
    changes = payload.model_dump(exclude_unset=True)
    if payload.expires_at is not None and payload.expires_at <= datetime.now(UTC):
        raise HTTPException(status_code=422, detail="expiration must be in the future")
    maximum_uses = changes.get("maximum_uses", invitation.maximum_uses)
    if invitation.user_id is not None and maximum_uses != 1:
        raise HTTPException(status_code=422, detail="named invitations are single-use")
    if maximum_uses is not None and maximum_uses < invitation.use_count:
        raise HTTPException(status_code=422, detail="use limit cannot be below existing uses")
    purpose = changes.get("purpose", invitation.purpose)
    maximum_bytes = changes.get("maximum_transfer_bytes", invitation.maximum_transfer_bytes)
    if purpose == "download" and maximum_bytes is not None:
        raise HTTPException(
            status_code=422, detail="download invitations cannot set an upload size limit"
        )
    scope_changed = purpose != invitation.purpose
    if payload.project_ids is not None or payload.project_codes is not None:
        projects = resolve_invitation_projects(database, payload.project_ids, payload.project_codes)
        scope_changed |= {project.id for project in projects} != {
            project.id for project in invitation.projects
        }
        invitation.projects = projects
    for field, value in changes.items():
        if field not in {"project_codes", "project_ids"}:
            setattr(invitation, field, value)
    if scope_changed:
        sessions = database.scalars(
            select(CourierSession).where(
                CourierSession.invitation_id == invitation.id,
                CourierSession.revoked_at.is_(None),
            )
        )
        for session in sessions:
            session.revoked_at = datetime.now(UTC)
    record_event(
        database,
        actor=actor,
        action="invitation.updated",
        object_type="upload_invitation",
        object_id=str(invitation.id),
        metadata={"changed_fields": sorted(changes), "sessions_revoked": scope_changed},
    )
    database.commit()
    return invitation_detail(invitation, settings)


def known_transport_bytes(transfer: Transfer) -> int | None:
    if transfer.transport_bytes is not None:
        return transfer.transport_bytes
    if transfer.manifest_sha256 is None:
        return None
    if not transfer.transport_objects:
        return 0
    if any(item.status not in {"uploaded", "verified"} for item in transfer.transport_objects):
        return None
    sizes = [part.size for item in transfer.transport_objects for part in item.parts]
    if any(size is None for size in sizes):
        return None
    return sum(size for size in sizes if size is not None)


def transfer_summary(transfer: Transfer) -> AdminTransferSummary:
    return AdminTransferSummary(
        transfer_id=transfer.public_id,
        project_code=transfer.project.project_code,
        project_id=transfer.project.public_id,
        project_short_name=transfer.project.short_name,
        source_name=transfer.source_name,
        status=transfer.status,
        file_count=transfer.file_count,
        original_bytes=transfer.original_bytes,
        transport_bytes=known_transport_bytes(transfer),
        courier_version=transfer.courier_version,
        created_at=transfer.created_at,
        completed_at=transfer.completed_at,
        verified_at=transfer.verified_at,
        verification_attempt_count=transfer.verification_attempt_count,
        verification_error=transfer.verification_error,
        hash_algorithm=transfer.hash_algorithm,
    )


@admin.get("/transfers", response_model=list[AdminTransferSummary])
def list_admin_transfers(
    database: Database,
    _: AdminActor,
    project_code: str | None = None,
    transfer_status: str | None = None,
    limit: int = 100,
    project_id: ProjectId | None = None,
) -> list[AdminTransferSummary]:
    limit = min(max(limit, 1), 500)
    query = select(Transfer).order_by(Transfer.created_at.desc()).limit(limit)
    if project_code and project_id:
        raise HTTPException(status_code=422, detail="use either project_id or project_code")
    if project_id is not None:
        query = query.join(Transfer.project).where(Project.public_id == project_id)
    elif project_code:
        query = query.join(Transfer.project).where(Project.project_code == project_code)
    if transfer_status:
        query = query.where(Transfer.status == transfer_status)
    return [transfer_summary(item) for item in database.scalars(query).unique()]


@admin.get("/transfers/{transfer_id}", response_model=AdminTransferDetail)
def admin_transfer_detail(
    transfer_id: str, database: Database, _: AdminActor
) -> AdminTransferDetail:
    transfer = database.scalar(select(Transfer).where(Transfer.public_id == transfer_id))
    if transfer is None:
        raise HTTPException(status_code=404, detail="transfer not found")
    return AdminTransferDetail(
        **transfer_summary(transfer).model_dump(),
        manifest_sha256=transfer.manifest_sha256,
        verification_started_at=transfer.verification_started_at,
        files=[VerificationFileResponse.model_validate(item) for item in transfer.files],
    )


@admin.post("/transfers/{transfer_id}/downloads", response_model=AdminDownloadPlan)
def create_admin_download_plan(
    transfer_id: str,
    database: Database,
    actor: AdminActor,
    storage: Storage,
) -> AdminDownloadPlan:
    transfer = database.scalar(select(Transfer).where(Transfer.public_id == transfer_id))
    if transfer is None:
        raise HTTPException(status_code=404, detail="transfer not found")
    if transfer.status != "complete" or transfer.manifest is None:
        raise HTTPException(status_code=409, detail="only verified transfers can be downloaded")

    directory = f"{transfer.public_id}-transport"
    objects = []
    commands = [f"mkdir -p {shlex.quote(directory)}"]
    manifest = json.dumps(transfer.manifest, ensure_ascii=True, separators=(",", ":"))
    manifest_path = shlex.quote(f"{directory}/manifest.json")
    commands.append(f"printf '%s' {shlex.quote(manifest)} > {manifest_path}")
    for item in sorted(transfer.transport_objects, key=lambda value: str(value.id)):
        extension = "iscpack.zst" if item.kind == "pack" else "payload"
        filename = f"{item.id}.{extension}"
        url = storage.authorize_download(item.object_key)
        transport_bytes = (
            sum(part.size for part in item.parts if part.size is not None)
            if all(part.size is not None for part in item.parts)
            else None
        )
        objects.append(
            AdminDownloadObject(
                object_id=item.id,
                kind=item.kind,
                compression=item.compression,
                original_bytes=item.original_bytes,
                transport_bytes=transport_bytes,
                filename=filename,
                url=url,
            )
        )
        destination = f"{directory}/{filename}"
        commands.append(
            f"curl --fail --location --output {shlex.quote(destination)} {shlex.quote(url)}"
        )
    commands.append(
        f"courier restore --transport {shlex.quote(directory)} "
        f"--destination {shlex.quote(f'{transfer.public_id}-restored')}"
    )
    record_event(
        database,
        actor=actor,
        action="transfer.download_urls_issued",
        object_type="transfer",
        object_id=transfer.public_id,
        metadata={"object_count": len(objects), "expires_in_seconds": storage.url_lifetime},
    )
    database.commit()
    return AdminDownloadPlan(
        transfer_id=transfer.public_id,
        expires_in_seconds=storage.url_lifetime,
        contains_packs=any(item.kind == "pack" for item in transfer.transport_objects),
        server_retrieve_command=(
            "docker compose exec data-registry python -m data_registry.retrieve "
            f"{shlex.quote(transfer.public_id)} "
            f"{shlex.quote(f'/exports/{transfer.public_id}')}"
        ),
        shell_command=" &&\n".join(commands),
        objects=objects,
    )


@admin.post("/transfers/{transfer_id}/retry", response_model=AdminTransferSummary)
def retry_failed_transfer(
    transfer_id: str, database: Database, actor: AdminActor
) -> AdminTransferSummary:
    transfer = database.scalar(
        select(Transfer).where(Transfer.public_id == transfer_id).with_for_update(of=Transfer)
    )
    if transfer is None:
        raise HTTPException(status_code=404, detail="transfer not found")
    if transfer.status != "failed":
        raise HTTPException(status_code=409, detail="only failed transfers can be retried")
    files_not_ready = any(item.status not in {"uploaded", "verified"} for item in transfer.files)
    objects_not_ready = any(
        item.status not in {"uploaded", "verified"} for item in transfer.transport_objects
    )
    if transfer.manifest_sha256 is None or files_not_ready or objects_not_ready:
        raise HTTPException(
            status_code=409, detail="transfer objects are not ready for verification"
        )
    transfer.status = "finalizing"
    transfer.verification_error = None
    transfer.verification_started_at = None
    transfer.verification_retry_base = transfer.verification_attempt_count
    transfer.verification_retry_after = None
    transfer.verification_lease_expires_at = None
    for item in transfer.files:
        item.verification_error = None
    record_event(
        database,
        actor=actor,
        action="transfer.verification_retry_requested",
        object_type="transfer",
        object_id=transfer.public_id,
    )
    database.commit()
    database.refresh(transfer)
    return transfer_summary(transfer)


@admin.delete("/transfers/{transfer_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_transfer(
    transfer_id: str,
    database: Database,
    storage: Storage,
    actor: AdminActor,
) -> Response:
    """Remove a transfer and its uploaded or in-progress S3 objects."""
    transfer = database.scalar(
        select(Transfer).where(Transfer.public_id == transfer_id).with_for_update(of=Transfer)
    )
    if transfer is None:
        raise HTTPException(status_code=404, detail="transfer not found")

    if database.scalar(
        select(WorkingCopy.id).where(WorkingCopy.transfer_id == transfer.id).limit(1)
    ):
        raise HTTPException(409, "The transfer is retained as a working-copy source")
    if (
        database.scalar(
            select(DatasetPublication.transfer_id)
            .where(
                DatasetPublication.transfer_id == transfer.id,
                DatasetPublication.status.in_(("running", "published")),
            )
            .limit(1)
        )
        is not None
    ):
        raise HTTPException(
            status_code=409, detail="transfer has an active or committed publication"
        )
    object_keys = {item.object_key for item in transfer.transport_objects}
    object_keys.update(item.object_key for item in transfer.files)
    for item in transfer.transport_objects:
        if item.multipart_upload_id is not None and item.status not in {"uploaded", "verified"}:
            storage.abort_multipart(item.object_key, item.multipart_upload_id)
        storage.delete_object(item.object_key)

    action = (
        "transfer.completed_deleted"
        if transfer.status == "complete"
        else "transfer.incomplete_purged"
    )
    record_event(
        database,
        actor=actor,
        action=action,
        object_type="transfer",
        object_id=transfer.public_id,
        metadata={"status": transfer.status, "object_count": len(object_keys)},
    )
    database.delete(transfer)
    database.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@admin.get("/audit-events", response_model=list[AuditEventResponse])
def list_audit_events(database: Database, _: AdminActor, limit: int = 100) -> list[AuditEvent]:
    limit = min(max(limit, 1), 500)
    return list(
        database.scalars(select(AuditEvent).order_by(AuditEvent.timestamp.desc()).limit(limit))
    )


@admin.post("/invitations", response_model=InvitationResponse, status_code=status.HTTP_201_CREATED)
def create_invitation(
    payload: InvitationCreate,
    database: Database,
    settings: Configuration,
    actor: AdminActor,
) -> InvitationResponse:
    now = datetime.now(UTC)
    if payload.expires_at.utcoffset() is None or payload.expires_at <= now:
        raise HTTPException(status_code=422, detail="expiration must be in the future")
    projects = resolve_invitation_projects(database, payload.project_ids, payload.project_codes)
    if payload.user_id is not None:
        user = database.get(User, payload.user_id)
        if user is None or not user.active:
            raise HTTPException(status_code=404, detail="active user not found")
    code = generate_invitation_code()
    invitation = UploadInvitation(
        token_hash=hash_token(code, settings),
        code_ciphertext=encrypt_invitation_code(code, settings),
        purpose=payload.purpose,
        expires_at=payload.expires_at,
        maximum_transfer_bytes=payload.maximum_transfer_bytes,
        maximum_uses=payload.maximum_uses,
        created_by=payload.created_by,
        projects=projects,
        user_id=payload.user_id,
    )
    database.add(invitation)
    database.flush()
    record_event(
        database,
        actor=actor,
        action="invitation.created",
        object_type="upload_invitation",
        object_id=str(invitation.id),
        metadata={
            "project_codes": sorted(project.project_code for project in projects),
            "project_ids": sorted(project.public_id for project in projects),
            "purpose": payload.purpose,
            "user_id": str(payload.user_id) if payload.user_id is not None else None,
        },
    )
    database.commit()
    return InvitationResponse(
        id=invitation.id,
        invitation_code=code,
        expires_at=invitation.expires_at,
        project_codes=sorted(project.project_code for project in projects),
        project_ids=sorted(project.public_id for project in projects),
        user_id=invitation.user_id,
        maximum_uses=invitation.maximum_uses,
        purpose=invitation.purpose,
    )


@admin.delete("/invitations/{invitation_id}", status_code=status.HTTP_204_NO_CONTENT)
def revoke_invitation(
    invitation_id: uuid.UUID,
    database: Database,
    actor: AdminActor,
) -> Response:
    invitation = database.get(UploadInvitation, invitation_id)
    if invitation is None or invitation.sso_purpose is not None:
        raise HTTPException(status_code=404, detail="invitation not found")
    if invitation.revoked_at is None:
        invitation.revoked_at = datetime.now(UTC)
        record_event(
            database,
            actor=actor,
            action="invitation.revoked",
            object_type="upload_invitation",
            object_id=str(invitation.id),
        )
        database.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@client.post("/auth/invitations/exchange", response_model=SessionResponse)
def exchange_invitation(
    payload: InvitationExchange, database: Database, settings: Configuration
) -> SessionResponse:
    invitation = database.scalar(
        select(UploadInvitation)
        .where(UploadInvitation.token_hash == hash_token(payload.invitation_code, settings))
        .with_for_update()
    )
    now = datetime.now(UTC)
    expires_at = invitation.expires_at if invitation is not None else now
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    if (
        invitation is None
        or invitation.sso_purpose is not None
        or invitation.revoked_at is not None
        or expires_at <= now
    ):
        raise HTTPException(status_code=401, detail="invitation expired or invalid")
    if invitation.user is not None and not invitation.user.active:
        raise HTTPException(status_code=401, detail="invitation expired or invalid")
    if invitation.maximum_uses is not None and invitation.use_count >= invitation.maximum_uses:
        raise HTTPException(status_code=401, detail="invitation use limit reached")
    raw_token = generate_session_token()
    raw_refresh_token = generate_refresh_token()
    refresh_expires_at = now + timedelta(seconds=settings.refresh_lifetime_seconds)
    courier_session = CourierSession(
        token_hash=hash_token(raw_token, settings),
        refresh_token_hash=hash_token(raw_refresh_token, settings),
        invitation=invitation,
        client_identifier=payload.client_identifier,
        courier_version=payload.courier_version,
        expires_at=now + timedelta(seconds=settings.session_lifetime_seconds),
        refresh_expires_at=refresh_expires_at,
    )
    invitation.use_count += 1
    database.add(courier_session)
    record_event(
        database,
        actor=courier_session.actor,
        action="invitation.exchanged",
        object_type="upload_invitation",
        object_id=str(invitation.id),
    )
    database.commit()
    return SessionResponse(
        access_token=raw_token,
        refresh_token=raw_refresh_token,
        expires_at=courier_session.expires_at,
        refresh_expires_at=refresh_expires_at,
        projects=[ProjectResponse.model_validate(project) for project in invitation.projects],
        purpose=invitation.purpose,
        user=invitation.user,
    )


@client.post("/auth/sessions/refresh", response_model=SessionResponse)
def refresh_session(
    payload: SessionRefresh, database: Database, settings: Configuration
) -> SessionResponse:
    courier_session = database.scalar(
        select(CourierSession)
        .where(CourierSession.refresh_token_hash == hash_token(payload.refresh_token, settings))
        .with_for_update(of=CourierSession)
    )
    now = datetime.now(UTC)
    refresh_expires_at = courier_session.refresh_expires_at if courier_session else now
    if refresh_expires_at is not None and refresh_expires_at.tzinfo is None:
        refresh_expires_at = refresh_expires_at.replace(tzinfo=UTC)
    if (
        courier_session is None
        or courier_session.revoked_at is not None
        or courier_session.invitation.revoked_at is not None
        or (
            courier_session.invitation.sso_purpose is not None
            and (
                not settings.sso_enabled
                or courier_session.invitation.user is None
                or courier_session.invitation.user.oidc_issuer != settings.sso_issuer
            )
        )
        or (
            courier_session.invitation.user is not None
            and not courier_session.invitation.user.active
        )
        or refresh_expires_at is None
        or refresh_expires_at <= now
    ):
        raise HTTPException(status_code=401, detail="refresh token expired or invalid")
    raw_token = generate_session_token()
    raw_refresh_token = generate_refresh_token()
    courier_session.token_hash = hash_token(raw_token, settings)
    courier_session.refresh_token_hash = hash_token(raw_refresh_token, settings)
    courier_session.expires_at = now + timedelta(seconds=settings.session_lifetime_seconds)
    if courier_session.invitation.sso_purpose is None:
        courier_session.refresh_expires_at = now + timedelta(
            seconds=settings.refresh_lifetime_seconds
        )
    else:
        courier_session.refresh_expires_at = refresh_expires_at
        courier_session.expires_at = min(courier_session.expires_at, refresh_expires_at)
    record_event(
        database,
        actor=courier_session.actor,
        action="session.refreshed",
        object_type="courier_session",
        object_id=str(courier_session.id),
    )
    database.commit()
    return SessionResponse(
        access_token=raw_token,
        refresh_token=raw_refresh_token,
        expires_at=courier_session.expires_at,
        refresh_expires_at=courier_session.refresh_expires_at,
        projects=[
            ProjectResponse.model_validate(project)
            for project in courier_session.invitation.accessible_projects
        ],
        purpose=courier_session.invitation.purpose,
        user=courier_session.invitation.user,
    )


@client.get("/auth/session", response_model=SessionAuthorization)
def session_authorization(identity: CourierIdentity) -> SessionAuthorization:
    return SessionAuthorization(
        projects=[
            ProjectResponse.model_validate(project)
            for project in identity.invitation.accessible_projects
        ],
        purpose=identity.invitation.purpose,
        user=identity.invitation.user,
    )


@client.get("/auth/profile", response_model=UserProfile)
def user_profile(identity: CourierIdentity) -> User:
    user = identity.invitation.user
    if user is None:
        raise HTTPException(status_code=403, detail="named invitation required")
    return user


@client.patch("/auth/profile", response_model=UserProfile)
def update_user_profile(
    payload: UserProfileUpdate, database: Database, identity: CourierIdentity
) -> User:
    user_id = user_profile(identity).id
    user = database.get(User, user_id, with_for_update=True, populate_existing=True)
    if user is None or not user.active:
        raise HTTPException(status_code=403, detail="active user required")
    user.display_name = payload.display_name
    record_event(
        database,
        actor=identity.actor,
        action="user.display_name_updated",
        object_type="user",
        object_id=str(user_id),
    )
    database.commit()
    return user


def downloadable_dataset(transfer: Transfer) -> DownloadDatasetSummary:
    return DownloadDatasetSummary(
        transfer_id=transfer.public_id,
        project_code=transfer.project.project_code,
        project_id=transfer.project.public_id,
        project_short_name=transfer.project.short_name,
        source_name=transfer.source_name,
        file_count=transfer.file_count,
        original_bytes=transfer.original_bytes,
        transport_bytes=known_transport_bytes(transfer),
        verified_at=transfer.verified_at,
        hash_algorithm=transfer.hash_algorithm,
    )


def require_download_invitation(identity: CourierIdentity) -> set[uuid.UUID]:
    if identity.invitation.purpose != "download":
        raise HTTPException(status_code=403, detail="invitation does not allow downloads")
    return {project.id for project in identity.invitation.accessible_projects}


@admin.get("/transfers/{transfer_id}/publication", response_model=list[DatasetPublicationStatus])
def publication_status(
    transfer_id: str, database: Database, _: AdminActor
) -> list[DatasetPublicationStatus]:
    internal_id = database.scalar(select(Transfer.id).where(Transfer.public_id == transfer_id))
    if internal_id is None:
        raise HTTPException(status_code=404, detail="transfer not found")
    jobs = database.scalars(
        select(DatasetPublication).where(DatasetPublication.transfer_id == internal_id)
    )
    return [DatasetPublicationStatus.model_validate(job) for job in jobs]


@admin.post(
    "/transfers/{transfer_id}/publication/{backend}/retry", response_model=DatasetPublicationStatus
)
def retry_publication(
    transfer_id: str, backend: str, database: Database, actor: AdminActor
) -> DatasetPublicationStatus:
    internal_id = database.scalar(select(Transfer.id).where(Transfer.public_id == transfer_id))
    job = (
        database.get(DatasetPublication, (internal_id, backend), with_for_update=True)
        if internal_id is not None
        else None
    )
    if job is None:
        raise HTTPException(status_code=404, detail="publication not found")
    if job.status != "failed":
        raise HTTPException(status_code=409, detail="only failed publications can be retried")
    job.status = "pending"
    job.attempt_count = 0
    job.retry_at = datetime.now(UTC)
    job.error = None
    record_event(
        database,
        actor=actor,
        action="transfer.publication_retry_requested",
        object_type="transfer",
        object_id=transfer_id,
        metadata={"backend": backend},
    )
    database.commit()
    return DatasetPublicationStatus.model_validate(job)


@client.get("/downloads/{transfer_id}/publication", response_model=list[DatasetPublicationStatus])
def downloadable_publications(
    transfer_id: str, database: Database, identity: CourierIdentity
) -> list[DatasetPublicationStatus]:
    project_ids = require_download_invitation(identity)
    jobs = database.scalars(
        select(DatasetPublication)
        .join(Transfer, Transfer.id == DatasetPublication.transfer_id)
        .where(
            Transfer.public_id == transfer_id,
            Transfer.project_id.in_(project_ids),
            Transfer.status == "complete",
            DatasetPublication.status == "published",
        )
    )
    return [DatasetPublicationStatus.model_validate(job) for job in jobs]


@client.post(
    "/downloads/{transfer_id}/publication/authorize", response_model=PublishedFileAuthorization
)
def authorize_published_file(
    transfer_id: str,
    payload: PublishedFileRequest,
    database: Database,
    identity: CourierIdentity,
    storage: Storage,
) -> PublishedFileAuthorization:
    project_ids = require_download_invitation(identity)
    match = database.execute(
        select(DatasetPublication.locator, TransferFile.original_size)
        .join(Transfer, Transfer.id == DatasetPublication.transfer_id)
        .join(TransferFile, TransferFile.transfer_id == Transfer.id)
        .where(
            Transfer.public_id == transfer_id,
            Transfer.project_id.in_(project_ids),
            Transfer.status == "complete",
            TransferFile.relative_path == payload.path,
            DatasetPublication.backend == "seaweedfs",
            DatasetPublication.status == "published",
        )
    ).one_or_none()
    if match is None or match.locator is None:
        raise HTTPException(status_code=404, detail="published file not found")
    return PublishedFileAuthorization(
        url=storage.authorize_download(f"{match.locator}/data/{payload.path}"),
        size=match.original_size,
        expires_in_seconds=storage.url_lifetime,
    )


@client.post(
    "/downloads/{transfer_id}/publication/metadata/{artifact}",
    response_model=PublishedFileAuthorization,
)
def authorize_publication_metadata(
    transfer_id: str,
    artifact: Literal["manifest", "inventory", "receipt", "events", "source-manifest"],
    database: Database,
    identity: CourierIdentity,
    storage: Storage,
) -> PublishedFileAuthorization:
    project_ids = require_download_invitation(identity)
    locator = database.scalar(
        select(DatasetPublication.locator)
        .join(Transfer, Transfer.id == DatasetPublication.transfer_id)
        .where(
            Transfer.public_id == transfer_id,
            Transfer.project_id.in_(project_ids),
            Transfer.status == "complete",
            DatasetPublication.backend == "seaweedfs",
            DatasetPublication.status == "published",
        )
    )
    if locator is None:
        raise HTTPException(status_code=404, detail="published metadata not found")
    metadata_path = {
        "manifest": "manifest.json",
        "inventory": "files.jsonl",
        "receipt": "provenance/receipt.json",
        "events": "provenance/events.jsonl",
        "source-manifest": "provenance/source-manifest-v3.json",
    }[artifact]
    return PublishedFileAuthorization(
        url=storage.authorize_download(f"{locator}/{metadata_path}"),
        expires_in_seconds=storage.url_lifetime,
    )


@client.get("/downloads", response_model=list[DownloadDatasetSummary])
def list_downloadable_datasets(
    database: Database, identity: CourierIdentity
) -> list[DownloadDatasetSummary]:
    project_ids = require_download_invitation(identity)
    transfers = database.scalars(
        select(Transfer)
        .where(Transfer.project_id.in_(project_ids), Transfer.status == "complete")
        .order_by(Transfer.verified_at.desc())
    ).unique()
    return [downloadable_dataset(transfer) for transfer in transfers]


@client.post("/downloads/{transfer_id}", response_model=DownloadPlan)
def create_download_plan(
    transfer_id: str, database: Database, identity: CourierIdentity, storage: Storage
) -> DownloadPlan:
    project_ids = require_download_invitation(identity)
    transfer = database.scalar(select(Transfer).where(Transfer.public_id == transfer_id))
    if transfer is None or transfer.project_id not in project_ids:
        raise HTTPException(status_code=404, detail="dataset not found")
    if transfer.status != "complete" or transfer.verified_at is None or transfer.manifest is None:
        raise HTTPException(status_code=409, detail="dataset is not verified and downloadable")
    objects = [
        DownloadObject(
            object_id=item.id,
            kind=item.kind,
            compression=item.compression,
            encoding_version=item.encoding_version,
            original_bytes=item.original_bytes,
            transport_bytes=(
                sum(part.size for part in item.parts if part.size is not None)
                if all(part.size is not None for part in item.parts)
                else None
            ),
        )
        for item in sorted(transfer.transport_objects, key=lambda value: str(value.id))
    ]
    record_event(
        database,
        actor=identity.actor,
        action="transfer.client_download_planned",
        object_type="transfer",
        object_id=transfer.public_id,
        metadata={"project_code": transfer.project.project_code, "object_count": len(objects)},
    )
    database.commit()
    return DownloadPlan(
        dataset=downloadable_dataset(transfer),
        expires_in_seconds=storage.url_lifetime,
        manifest=transfer.manifest,
        manifest_sha256=transfer.manifest_sha256,
        objects=objects,
    )


@client.post(
    "/downloads/{transfer_id}/objects/{object_id}/authorize",
    response_model=DownloadObject,
)
def authorize_download_object(
    transfer_id: str,
    object_id: uuid.UUID,
    database: Database,
    identity: CourierIdentity,
    storage: Storage,
) -> DownloadObject:
    project_ids = require_download_invitation(identity)
    transfer = database.scalar(select(Transfer).where(Transfer.public_id == transfer_id))
    if transfer is None or transfer.project_id not in project_ids:
        raise HTTPException(status_code=404, detail="dataset not found")
    if transfer.status != "complete" or transfer.verified_at is None:
        raise HTTPException(status_code=409, detail="dataset is not verified and downloadable")
    item = database.scalar(
        select(TransferObject).where(
            TransferObject.transfer_id == transfer.id, TransferObject.id == object_id
        )
    )
    if item is None:
        raise HTTPException(status_code=404, detail="download object not found")
    result = DownloadObject(
        object_id=item.id,
        kind=item.kind,
        compression=item.compression,
        encoding_version=item.encoding_version,
        original_bytes=item.original_bytes,
        transport_bytes=(
            sum(part.size for part in item.parts if part.size is not None)
            if all(part.size is not None for part in item.parts)
            else None
        ),
        url=storage.authorize_download(item.object_key),
    )
    record_event(
        database,
        actor=identity.actor,
        action="transfer.client_download_object_authorized",
        object_type="transfer",
        object_id=transfer.public_id,
        metadata={"object_id": str(item.id), "expires_in_seconds": storage.url_lifetime},
    )
    database.commit()
    return result


@client.post("/transfers", response_model=TransferResponse, status_code=status.HTTP_201_CREATED)
def create_transfer(
    payload: TransferCreate,
    database: Database,
    identity: CourierIdentity,
    response: Response,
    settings: Configuration,
) -> Transfer:
    if identity.invitation.purpose != "upload":
        raise HTTPException(status_code=403, detail="download invitations are read-only")
    if payload.file_count > settings.maximum_transfer_files:
        raise HTTPException(status_code=413, detail="transfer exceeds Registry file-count limit")
    if identity.invitation.sso_purpose is not None:
        database.scalar(
            select(UploadInvitation.id)
            .where(UploadInvitation.id == identity.invitation_id)
            .with_for_update()
        )
        database.expire(identity.invitation, ["projects"])
        owner = Transfer.invitation_id == identity.invitation_id
    else:
        owner = Transfer.client_session_id == identity.id
    selector = payload.project_id or payload.project_code
    project = next(
        (
            candidate
            for candidate in identity.invitation.accessible_projects
            if (candidate.public_id if payload.project_id else candidate.project_code) == selector
        ),
        None,
    )
    if project is None:
        raise HTTPException(status_code=403, detail="project not allowed by invitation")
    if (
        identity.invitation.maximum_transfer_bytes is not None
        and payload.original_bytes > identity.invitation.maximum_transfer_bytes
    ):
        raise HTTPException(status_code=413, detail="transfer exceeds invitation size limit")
    existing = database.scalar(
        select(Transfer).where(
            owner,
            Transfer.idempotency_key == payload.idempotency_key,
        )
    )
    if existing is not None:
        if existing.project_id != project.id:
            raise HTTPException(
                status_code=409, detail="idempotency key belongs to another project"
            )
        response.status_code = status.HTTP_200_OK
        return existing
    if payload.manifest_version != 3:
        raise HTTPException(status_code=422, detail="unsupported manifest version")
    if payload.hash_algorithm != settings.hash_algorithm:
        raise HTTPException(
            status_code=409,
            detail=f"Registry requires {settings.hash_algorithm} file digests",
        )
    transfer = Transfer(
        public_id=new_transfer_id(),
        project=project,
        invitation_id=identity.invitation_id,
        client_session_id=identity.id,
        idempotency_key=payload.idempotency_key,
        courier_version=payload.courier_version,
        manifest_version=payload.manifest_version,
        source_name=payload.source_name,
        file_count=payload.file_count,
        original_bytes=payload.original_bytes,
        status="draft",
        hash_algorithm=payload.hash_algorithm,
    )
    database.add(transfer)
    database.flush()
    record_event(
        database,
        actor=identity.actor,
        action="transfer.created",
        object_type="transfer",
        object_id=transfer.public_id,
        metadata={"project_code": project.project_code, "project_id": project.public_id},
    )
    database.commit()
    database.refresh(transfer)
    return transfer


@client.put("/transfers/{transfer_id}/manifest", response_model=ManifestResponse)
def submit_manifest(
    transfer_id: str,
    payload: TransferManifest,
    database: Database,
    identity: CourierIdentity,
    response: Response,
) -> ManifestResponse:
    transfer = owned_transfer(database, identity, transfer_id)
    canonical = payload.model_dump(mode="json", by_alias=True, exclude_none=True)
    canonical_bytes = json.dumps(
        canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()
    digest = hashlib.sha256(canonical_bytes).hexdigest()
    if transfer.manifest_sha256 is not None:
        if transfer.manifest_sha256 != digest:
            raise HTTPException(status_code=409, detail="manifest is immutable")
        response.status_code = status.HTTP_200_OK
        return ManifestResponse(
            transfer_id=transfer.public_id,
            manifest_sha256=transfer.manifest_sha256,
            submitted_at=transfer.manifest_submitted_at,
            files=transfer.files,
            transport_objects=transfer.transport_objects,
        )
    if payload.transfer_id != transfer.public_id:
        raise HTTPException(status_code=422, detail="manifest transfer_id does not match")
    if payload.version != transfer.manifest_version:
        raise HTTPException(status_code=422, detail="manifest version does not match transfer")
    if payload.project != transfer.project.project_code:
        raise HTTPException(status_code=422, detail="manifest project does not match")
    if payload.source.name != transfer.source_name:
        raise HTTPException(status_code=422, detail="manifest source does not match")
    if payload.summary.file_count != transfer.file_count:
        raise HTTPException(status_code=422, detail="manifest file count does not match")
    if payload.summary.original_bytes != transfer.original_bytes:
        raise HTTPException(status_code=422, detail="manifest byte count does not match")
    if payload.courier.version != transfer.courier_version:
        raise HTTPException(status_code=422, detail="manifest Courier version does not match")
    algorithms = {item.digest.algorithm for item in payload.files}
    if payload.files and algorithms != {transfer.hash_algorithm}:
        raise HTTPException(status_code=422, detail="manifest hash algorithm does not match")

    object_ids = [item.id for item in payload.transport_objects]
    if database.scalar(select(TransferObject.id).where(TransferObject.id.in_(object_ids))):
        raise HTTPException(status_code=409, detail="transport object ID is already registered")

    now = datetime.now(UTC)
    transfer.manifest = canonical
    transfer.manifest_sha256 = digest
    transfer.manifest_submitted_at = now
    transfer.status = "ready"
    for item in payload.transport_objects:
        transfer.transport_objects.append(
            TransferObject(
                id=item.id,
                kind=item.kind,
                compression=item.compression,
                encoding_version=item.encoding_version,
                original_bytes=item.original_bytes,
                object_key=(
                    f"incoming/{transfer.project.project_code}/{transfer.public_id}/"
                    f"{item.id}/payload"
                ),
                status="pending",
            )
        )
    objects = {item.id: item for item in transfer.transport_objects}
    for item in payload.files:
        file_id = uuid.uuid4()
        transport_object = objects[item.transport.object_id]
        transfer.files.append(
            TransferFile(
                id=file_id,
                relative_path=item.path,
                original_size=item.size,
                original_sha256=item.digest.value,
                hash_algorithm=item.digest.algorithm,
                modified_at=item.mtime,
                compression=transport_object.compression,
                transport_encoding_version=transport_object.encoding_version,
                object_key=transport_object.object_key,
                transport_object_id=transport_object.id,
                member_index=item.transport.member_index,
                status="pending",
            )
        )
    record_event(
        database,
        actor=identity.actor,
        action="manifest.submitted",
        object_type="transfer",
        object_id=transfer.public_id,
        metadata={"sha256": digest, "file_count": len(transfer.files)},
    )
    database.commit()
    database.refresh(transfer)
    return ManifestResponse(
        transfer_id=transfer.public_id,
        manifest_sha256=digest,
        submitted_at=now,
        files=transfer.files,
        transport_objects=transfer.transport_objects,
    )


@client.post(
    "/transfers/{transfer_id}/objects/{object_id}/multipart",
    response_model=MultipartResponse,
    status_code=status.HTTP_201_CREATED,
)
def initiate_multipart(
    transfer_id: str,
    object_id: uuid.UUID,
    database: Database,
    identity: CourierIdentity,
    storage: Storage,
    response: Response,
) -> MultipartResponse:
    _, transport_object = owned_object(database, identity, transfer_id, object_id)
    if transport_object.status == "uploaded":
        raise HTTPException(status_code=409, detail="transport object upload is already complete")
    if transport_object.multipart_upload_id is None:
        transport_object.multipart_upload_id = storage.create_multipart(transport_object.object_key)
        transport_object.status = "uploading"
        record_event(
            database,
            actor=f"courier:{identity.id}",
            action="transfer.multipart_started",
            object_type="transfer",
            object_id=transfer_id,
            metadata={"object_id": str(object_id)},
        )
        database.commit()
    else:
        response.status_code = status.HTTP_200_OK
    return MultipartResponse(
        file_id=transport_object.id,
        upload_id=transport_object.multipart_upload_id,
        status=transport_object.status,
    )


@client.get(
    "/transfers/{transfer_id}/objects/{object_id}/multipart/parts", response_model=PartsResponse
)
def list_multipart_parts(
    transfer_id: str,
    object_id: uuid.UUID,
    database: Database,
    identity: CourierIdentity,
    storage: Storage,
) -> PartsResponse:
    _, transport_object = owned_object(database, identity, transfer_id, object_id)
    if transport_object.multipart_upload_id is None:
        raise HTTPException(status_code=409, detail="multipart upload has not been initiated")
    parts = storage.list_parts(transport_object.object_key, transport_object.multipart_upload_id)
    return PartsResponse(
        file_id=object_id,
        parts=[
            UploadedPart(
                part_number=int(part["PartNumber"]),
                etag=str(part["ETag"]),
                size=int(part["Size"]),
            )
            for part in parts
        ],
    )


@client.get(
    "/transfers/{transfer_id}/objects/{object_id}/object",
    response_model=ObjectStatusResponse,
)
def object_status(
    transfer_id: str,
    object_id: uuid.UUID,
    database: Database,
    identity: CourierIdentity,
    storage: Storage,
) -> ObjectStatusResponse:
    _, transport_object = owned_object(database, identity, transfer_id, object_id)
    return ObjectStatusResponse(exists=storage.object_exists(transport_object.object_key))


@client.post(
    "/transfers/{transfer_id}/objects/{object_id}/multipart/parts/{part_number}/authorize",
    response_model=PartAuthorizationResponse,
)
def authorize_part(
    transfer_id: str,
    object_id: uuid.UUID,
    part_number: int,
    database: Database,
    identity: CourierIdentity,
    storage: Storage,
) -> PartAuthorizationResponse:
    if part_number < 1 or part_number > 10_000:
        raise HTTPException(status_code=422, detail="part number must be between 1 and 10000")
    _, transport_object = owned_object(database, identity, transfer_id, object_id)
    if transport_object.multipart_upload_id is None or transport_object.status != "uploading":
        raise HTTPException(status_code=409, detail="transport object is not accepting parts")
    return PartAuthorizationResponse(
        file_id=object_id,
        part_number=part_number,
        url=storage.authorize_part(
            transport_object.object_key, transport_object.multipart_upload_id, part_number
        ),
        expires_in_seconds=storage.url_lifetime,
    )


@client.post(
    "/transfers/{transfer_id}/objects/{object_id}/multipart/complete",
    response_model=CompleteMultipartResponse,
)
def complete_multipart(
    transfer_id: str,
    object_id: uuid.UUID,
    payload: CompleteMultipartRequest,
    database: Database,
    identity: CourierIdentity,
    storage: Storage,
) -> CompleteMultipartResponse:
    _, transport_object = owned_object(database, identity, transfer_id, object_id)
    if transport_object.status == "uploaded":
        return CompleteMultipartResponse(file_id=object_id, status="uploaded", etag="")
    if transport_object.multipart_upload_id is None:
        raise HTTPException(status_code=409, detail="multipart upload has not been initiated")
    parts = [{"PartNumber": part.part_number, "ETag": part.etag} for part in payload.parts]
    etag = storage.complete_multipart(
        transport_object.object_key, transport_object.multipart_upload_id, parts
    )
    for item in payload.parts:
        transport_object.parts.append(
            TransportPart(part_number=item.part_number, etag=item.etag, size=item.size)
        )
    transport_object.status = "uploaded"
    transport_object.completed_at = datetime.now(UTC)
    for transfer_file in transport_object.files:
        transfer_file.status = "uploaded"
    if all(
        item.status in {"uploaded", "verified"}
        for item in transport_object.transfer.transport_objects
    ):
        sizes = [
            part.size for item in transport_object.transfer.transport_objects for part in item.parts
        ]
        if all(size is not None for size in sizes):
            transport_object.transfer.transport_bytes = sum(
                size for size in sizes if size is not None
            )
    record_event(
        database,
        actor=f"courier:{identity.id}",
        action="transfer.multipart_completed",
        object_type="transfer",
        object_id=transfer_id,
        metadata={
            "object_id": str(object_id),
            "part_count": len(payload.parts),
            "recorded_bytes": sum(part.size or 0 for part in payload.parts),
        },
    )
    database.commit()
    return CompleteMultipartResponse(file_id=object_id, status="uploaded", etag=etag)


@client.post("/transfers/{transfer_id}/finalize", response_model=FinalizeTransferResponse)
def finalize_transfer(
    transfer_id: str, database: Database, identity: CourierIdentity
) -> FinalizeTransferResponse:
    transfer = owned_transfer(database, identity, transfer_id)
    if transfer.status in {"finalizing", "verifying", "complete"}:
        return FinalizeTransferResponse(transfer_id=transfer.public_id, status=transfer.status)
    if transfer.status == "failed":
        raise HTTPException(status_code=409, detail="transfer verification failed")
    if transfer.manifest_version != 3:
        raise HTTPException(status_code=409, detail="legacy transfer versions cannot be finalized")
    if transfer.manifest_sha256 is None:
        raise HTTPException(status_code=409, detail="manifest has not been submitted")
    if any(item.status != "uploaded" for item in transfer.transport_objects):
        raise HTTPException(status_code=409, detail="not all transport objects are uploaded")
    transfer.status = "finalizing"
    transfer.completed_at = datetime.now(UTC)
    record_event(
        database,
        actor=identity.actor,
        action="transfer.uploaded",
        object_type="transfer",
        object_id=transfer.public_id,
        metadata={"manifest_sha256": transfer.manifest_sha256},
    )
    database.commit()
    return FinalizeTransferResponse(transfer_id=transfer.public_id, status=transfer.status)


@client.get("/transfers/{transfer_id}", response_model=TransferStatusResponse)
def get_transfer_status(
    transfer_id: str, database: Database, identity: CourierIdentity
) -> TransferStatusResponse:
    transfer = owned_transfer(database, identity, transfer_id)
    return TransferStatusResponse(
        transfer_id=transfer.public_id,
        status=transfer.status,
        courier_version=transfer.courier_version,
        manifest_sha256=transfer.manifest_sha256,
        completed_at=transfer.completed_at,
        verification_started_at=transfer.verification_started_at,
        verified_at=transfer.verified_at,
        verification_attempt_count=transfer.verification_attempt_count,
        verification_error=transfer.verification_error,
        files=transfer.files,
        hash_algorithm=transfer.hash_algorithm,
    )


router.include_router(admin)
router.include_router(client)
