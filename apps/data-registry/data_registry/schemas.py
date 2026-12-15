import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)


class ORMModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


HashAlgorithm = Literal["sha256", "xxhash3", "blake3"]
ProjectCode = Annotated[str, StringConstraints(pattern=r"^P[0-9]{5}$")]
ProjectId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{16}$")]
ProjectName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
ProjectShortName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)
]
DisplayName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class SystemConfigResponse(BaseModel):
    hash_algorithm: HashAlgorithm


class BuildInfoResponse(BaseModel):
    service: str
    version: str
    build: str


class AdminAuthenticationStatus(BaseModel):
    configured: bool


class AdminSetupStart(BaseModel):
    admin_key: str = Field(min_length=1, max_length=1024)


class AdminSetupResponse(BaseModel):
    secret: str
    provisioning_uri: str
    expires_at: datetime


class AdminSetupConfirm(BaseModel):
    admin_key: str = Field(min_length=1, max_length=1024)
    totp_code: str = Field(pattern=r"^[0-9]{6}$")


class AdminAuthenticationRequest(AdminSetupConfirm):
    pass


class AdminSessionResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_at: datetime


class ProjectCreate(BaseModel):
    project_code: ProjectCode | None = None
    name: ProjectName
    short_name: ProjectShortName | None = None
    description: str | None = None


class ProjectUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: ProjectName | None = None
    short_name: ProjectShortName | None = None
    description: str | None = None

    @model_validator(mode="after")
    def validate_changes(self) -> "ProjectUpdate":
        if not self.model_fields_set:
            raise ValueError("project update requires at least one field")
        for field in ("name", "short_name"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        return self


class ProjectResponse(ORMModel):
    id: uuid.UUID
    project_id: ProjectId = Field(validation_alias="public_id")
    project_code: str
    name: str
    short_name: str
    description: str | None
    status: str
    created_at: datetime


class ProjectSelection(BaseModel):
    project_codes: list[str] | None = Field(default=None, min_length=1)
    project_ids: list[ProjectId] | None = Field(default=None, min_length=1)

    @field_validator("project_codes", "project_ids")
    @classmethod
    def unique_projects(cls, values: list[str] | None) -> list[str] | None:
        if values is not None and len(values) != len(set(values)):
            raise ValueError("project selectors must be unique")
        return values

    @model_validator(mode="after")
    def selectors_are_exclusive(self) -> "ProjectSelection":
        if self.project_codes is not None and self.project_ids is not None:
            raise ValueError("use either project_ids or project_codes")
        return self


class InvitationCreate(ProjectSelection):
    purpose: Literal["upload", "download"] = "upload"
    expires_at: datetime
    maximum_transfer_bytes: int | None = Field(default=None, ge=0)
    maximum_uses: int | None = Field(default=1, ge=1)
    created_by: str = Field(min_length=1, max_length=320)
    user_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def validate_invitation(self) -> "InvitationCreate":
        if self.project_codes is None and self.project_ids is None:
            raise ValueError("provide project_ids or project_codes")
        if self.purpose == "download" and self.maximum_transfer_bytes is not None:
            raise ValueError("download invitations cannot set an upload size limit")
        if self.user_id is not None and self.maximum_uses != 1:
            raise ValueError("named invitations are single-use")
        return self


class InvitationUpdate(ProjectSelection):
    model_config = ConfigDict(extra="forbid")

    purpose: Literal["upload", "download"] | None = None
    expires_at: datetime | None = None
    maximum_transfer_bytes: int | None = Field(default=None, ge=0)
    maximum_uses: int | None = Field(default=None, ge=1)
    created_by: str | None = Field(default=None, min_length=1, max_length=320)

    @model_validator(mode="after")
    def validate_settings(self) -> "InvitationUpdate":
        for field in ("purpose", "project_codes", "project_ids", "expires_at", "created_by"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        if self.expires_at is not None and self.expires_at.utcoffset() is None:
            raise ValueError("expiration must include a timezone")
        return self


class InvitationResponse(BaseModel):
    id: uuid.UUID
    invitation_code: str
    expires_at: datetime
    project_codes: list[str]
    project_ids: list[ProjectId]
    user_id: uuid.UUID | None = None
    maximum_uses: int | None
    purpose: Literal["upload", "download"]


class AdminInvitationResponse(BaseModel):
    id: uuid.UUID
    invitation_code: str | None = None
    expires_at: datetime
    project_codes: list[str]
    project_ids: list[ProjectId]
    user_id: uuid.UUID | None = None
    maximum_transfer_bytes: int | None
    maximum_uses: int | None
    use_count: int
    created_by: str
    created_at: datetime
    revoked_at: datetime | None
    purpose: Literal["upload", "download"]


class AdminTransferSummary(BaseModel):
    transfer_id: str
    project_code: str
    project_id: ProjectId
    project_short_name: str
    source_name: str
    status: str
    file_count: int
    original_bytes: int
    transport_bytes: int | None
    courier_version: str
    created_at: datetime
    completed_at: datetime | None
    verified_at: datetime | None
    verification_attempt_count: int
    verification_error: str | None
    hash_algorithm: str


class AdminTransferDetail(AdminTransferSummary):
    manifest_sha256: str | None
    verification_started_at: datetime | None
    files: list["VerificationFileResponse"]


class AdminDownloadObject(BaseModel):
    object_id: uuid.UUID
    kind: str
    compression: str
    original_bytes: int
    transport_bytes: int | None
    filename: str
    url: str


class AdminDownloadPlan(BaseModel):
    transfer_id: str
    expires_in_seconds: int
    contains_packs: bool
    server_retrieve_command: str
    shell_command: str
    objects: list[AdminDownloadObject]


class AuditEventResponse(ORMModel):
    id: uuid.UUID
    timestamp: datetime
    actor: str
    action: str
    object_type: str
    object_id: str
    event_metadata: dict


class AdminOverviewResponse(BaseModel):
    projects: int
    active_invitations: int
    total_transfers: int
    active_transfers: int
    failed_transfers: int
    completed_transfers: int
    original_bytes: int
    transport_bytes: int
    hash_algorithm: str


class InvitationExchange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    invitation_code: str = Field(min_length=8, max_length=40)
    client_identifier: str = Field(min_length=1, max_length=200)
    courier_version: str = Field(min_length=1, max_length=40)


class UserProfileUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    display_name: DisplayName


class UserProfile(ORMModel):
    id: uuid.UUID
    display_name: str


class SessionResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_at: datetime
    refresh_expires_at: datetime
    projects: list[ProjectResponse]
    purpose: Literal["upload", "download"]
    user: UserProfile | None = None


class SessionAuthorization(BaseModel):
    projects: list[ProjectResponse]
    purpose: Literal["upload", "download"]
    user: UserProfile | None = None


class DownloadDatasetSummary(BaseModel):
    transfer_id: str
    project_code: str
    project_id: ProjectId
    project_short_name: str
    source_name: str
    file_count: int
    original_bytes: int
    transport_bytes: int | None
    verified_at: datetime
    hash_algorithm: HashAlgorithm


class DatasetPublicationStatus(ORMModel):
    backend: Literal["disk", "seaweedfs"]
    status: Literal["pending", "running", "published", "failed"]
    attempt_count: int
    error: str | None
    manifest: dict | None
    published_at: datetime | None


class PublishedFileRequest(BaseModel):
    path: str = Field(min_length=1, max_length=4096)

    @field_validator("path")
    @classmethod
    def normalized_path(cls, value: str) -> str:
        if ":" in value:
            raise ValueError("path must be a normalized relative path")
        return ManifestFile.safe_relative_path(value)


class PublishedFileAuthorization(BaseModel):
    url: str
    size: int | None = None
    expires_in_seconds: int


class DownloadObject(BaseModel):
    object_id: uuid.UUID
    kind: str
    compression: str
    encoding_version: int
    original_bytes: int
    transport_bytes: int | None
    url: str | None = None


class DownloadPlan(BaseModel):
    dataset: DownloadDatasetSummary
    expires_in_seconds: int
    manifest: dict
    manifest_sha256: str | None = None
    objects: list[DownloadObject]


class SessionRefresh(BaseModel):
    refresh_token: str = Field(min_length=32, max_length=200)


class TransferCreate(BaseModel):
    project_code: ProjectCode | None = None
    project_id: ProjectId | None = None
    source_name: str = Field(min_length=1, max_length=512)
    file_count: int = Field(ge=0)
    original_bytes: int = Field(ge=0)
    manifest_version: Literal[3] = 3
    courier_version: str = Field(min_length=1, max_length=40)
    idempotency_key: str = Field(min_length=8, max_length=100)
    hash_algorithm: HashAlgorithm = "sha256"

    @model_validator(mode="after")
    def validate_project_selector(self) -> "TransferCreate":
        if (self.project_code is None) == (self.project_id is None):
            raise ValueError("provide exactly one of project_id or project_code")
        return self


class TransferResponse(ORMModel):
    public_id: str
    project_id: uuid.UUID
    project_public_id: ProjectId
    project_code: str
    source_name: str
    file_count: int
    original_bytes: int
    manifest_version: int
    status: str
    created_at: datetime


class ManifestCourier(BaseModel):
    version: str = Field(min_length=1, max_length=40)
    platform: str = Field(min_length=1, max_length=100)
    transport_encoding_version: Literal[2]


class ManifestSource(BaseModel):
    name: str = Field(min_length=1, max_length=512)


class ManifestSummary(BaseModel):
    file_count: int = Field(ge=0)
    original_bytes: int = Field(ge=0)


class ManifestTransportObject(BaseModel):
    id: uuid.UUID
    kind: Literal["file", "pack"]
    compression: Literal["none", "zstd"]
    encoding_version: Literal[1, 2]
    original_bytes: int = Field(ge=0)


class ManifestFileTransport(BaseModel):
    object_id: uuid.UUID
    member_index: int = Field(ge=0)


class ManifestFile(BaseModel):
    path: str = Field(min_length=1, max_length=4096)
    size: int = Field(ge=0)
    mtime: datetime
    digest: "ManifestDigest"
    transport: ManifestFileTransport

    @field_validator("path")
    @classmethod
    def safe_relative_path(cls, value: str) -> str:
        components = value.split("/")
        if (
            value.startswith("/")
            or "\\" in value
            or "\x00" in value
            or any(component in {"", ".", ".."} for component in components)
            or (len(value) >= 2 and value[0].isalpha() and value[1] == ":")
        ):
            raise ValueError("path must be a normalized relative path")
        return value


class ManifestDigest(BaseModel):
    algorithm: HashAlgorithm
    value: str = Field(pattern=r"^[a-f0-9]+$")

    @model_validator(mode="after")
    def validate_length(self) -> "ManifestDigest":
        expected = 32 if self.algorithm == "xxhash3" else 64
        if len(self.value) != expected:
            raise ValueError(f"{self.algorithm} digest must contain {expected} hex characters")
        return self


class TransferManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    schema_name: Literal["icy-seas-transfer-manifest"] = Field(alias="schema")
    version: Literal[3]
    transfer_id: str = Field(min_length=1, max_length=80)
    project: str = Field(pattern=r"^P[0-9]{5}$")
    created_at: datetime
    courier: ManifestCourier
    source: ManifestSource
    summary: ManifestSummary
    transport_objects: list[ManifestTransportObject]
    files: list[ManifestFile]

    @model_validator(mode="after")
    def validate_summary(self) -> "TransferManifest":
        if len(self.files) != self.summary.file_count:
            raise ValueError("summary file_count does not match files")
        if sum(file.size for file in self.files) != self.summary.original_bytes:
            raise ValueError("summary original_bytes does not match files")
        paths = [file.path for file in self.files]
        if len(paths) != len(set(paths)):
            raise ValueError("file paths must be unique")
        objects = {item.id: item for item in self.transport_objects}
        if len(objects) != len(self.transport_objects):
            raise ValueError("transport object IDs must be unique")
        members: dict[uuid.UUID, list[ManifestFile]] = {object_id: [] for object_id in objects}
        for file in self.files:
            if file.transport.object_id not in objects:
                raise ValueError("file references an unknown transport object")
            members[file.transport.object_id].append(file)
        for object_id, item in objects.items():
            object_members = members[object_id]
            if not object_members:
                raise ValueError("every transport object must contain at least one file")
            indexes = sorted(file.transport.member_index for file in object_members)
            if indexes != list(range(len(object_members))):
                raise ValueError("transport member indexes must be contiguous from zero")
            if sum(file.size for file in object_members) != item.original_bytes:
                raise ValueError("transport object byte count does not match its files")
            if item.kind == "file" and (
                len(object_members) != 1
                or indexes != [0]
                or item.compression != "none"
                or item.encoding_version != 1
            ):
                raise ValueError(
                    "file transport objects require one uncompressed member at index zero"
                )
            if item.kind == "pack" and (item.compression != "zstd" or item.encoding_version != 2):
                raise ValueError("pack transport objects require zstd encoding version 2")
        return self


class TransferFileResponse(ORMModel):
    id: uuid.UUID
    relative_path: str
    original_size: int
    original_sha256: str
    object_key: str
    status: str


class TransferObjectResponse(ORMModel):
    id: uuid.UUID
    kind: str
    compression: str
    encoding_version: int
    original_bytes: int
    object_key: str
    status: str


class ManifestResponse(BaseModel):
    transfer_id: str
    manifest_sha256: str
    submitted_at: datetime
    files: list[TransferFileResponse]
    transport_objects: list[TransferObjectResponse]


class MultipartResponse(BaseModel):
    file_id: uuid.UUID
    upload_id: str
    status: str


class UploadedPart(BaseModel):
    part_number: int
    etag: str
    size: int | None = None


class PartsResponse(BaseModel):
    file_id: uuid.UUID
    parts: list[UploadedPart]


class ObjectStatusResponse(BaseModel):
    exists: bool


class PartAuthorizationResponse(BaseModel):
    file_id: uuid.UUID
    part_number: int
    method: Literal["PUT"] = "PUT"
    url: str
    expires_in_seconds: int


class CompleteMultipartRequest(BaseModel):
    parts: list[UploadedPart] = Field(min_length=1, max_length=10_000)

    @model_validator(mode="after")
    def validate_parts(self) -> "CompleteMultipartRequest":
        numbers = [part.part_number for part in self.parts]
        if any(number < 1 or number > 10_000 for number in numbers):
            raise ValueError("part numbers must be between 1 and 10000")
        if numbers != sorted(numbers) or len(numbers) != len(set(numbers)):
            raise ValueError("parts must be unique and ordered")
        return self


class CompleteMultipartResponse(BaseModel):
    file_id: uuid.UUID
    status: str
    etag: str


class FinalizeTransferResponse(BaseModel):
    transfer_id: str
    status: str


class VerificationFileResponse(ORMModel):
    id: uuid.UUID
    relative_path: str
    status: str
    original_size: int
    original_sha256: str
    verified_size: int | None
    verified_sha256: str | None
    verified_at: datetime | None
    verification_error: str | None
    hash_algorithm: str


class TransferStatusResponse(BaseModel):
    transfer_id: str
    status: str
    courier_version: str
    manifest_sha256: str | None
    completed_at: datetime | None
    verification_started_at: datetime | None
    verified_at: datetime | None
    verification_attempt_count: int
    verification_error: str | None
    files: list[VerificationFileResponse]
    hash_algorithm: str


class HealthResponse(BaseModel):
    status: str
