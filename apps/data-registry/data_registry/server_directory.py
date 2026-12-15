"""Directory visibility for verified SSO accounts. Destinations grant project access."""

import uuid
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Path, Response
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from .audit import record_event
from .dependencies import AdminActor, Configuration, CourierIdentity, Database
from .models import CourierServer, User, courier_server_users

router = APIRouter(prefix="/api/v1")
ServerId = Annotated[str, Path(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")]


def endpoint_origin(value: str) -> str:
    if any(char.isspace() or ord(char) < 32 for char in value) or any(
        char in value for char in "\\?#"
    ):
        raise ValueError("Use an HTTPS origin with no path, query, or credentials")
    parsed = urlsplit(value)
    if parsed.scheme != "https" or not parsed.netloc or "@" in parsed.netloc:
        raise ValueError("Use an HTTPS origin with no path, query, or credentials")
    if parsed.path not in {"", "/"}:
        raise ValueError("Use an HTTPS origin with no path, query, or credentials")
    url = HttpUrl(value)
    return str(url).removesuffix("/")


class ServerResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    url: str


class ServerRegistration(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    url: str = Field(max_length=512)
    user_ids: list[uuid.UUID] = Field(max_length=1000)

    @field_validator("url")
    @classmethod
    def valid_origin(cls, value: str) -> str:
        return endpoint_origin(value)


@router.get("/auth/sso/servers", response_model=list[ServerResponse])
def list_servers(
    identity: CourierIdentity, database: Database, response: Response
) -> list[CourierServer]:
    if identity.invitation.sso_purpose is None:
        raise HTTPException(403, "Icy Seas sign-in is required for server discovery")
    response.headers["Cache-Control"] = "no-store"
    return list(
        database.scalars(
            select(CourierServer)
            .join(courier_server_users)
            .where(courier_server_users.c.user_id == identity.invitation.user_id)
            .order_by(CourierServer.name, CourierServer.id)
        )
    )


@router.put("/admin/sso/servers/{server_id}", response_model=ServerResponse)
def register_server(
    server_id: ServerId,
    payload: ServerRegistration,
    database: Database,
    settings: Configuration,
    actor: AdminActor,
) -> CourierServer:
    if not settings.sso_enabled:
        raise HTTPException(409, "Enable Icy Seas sign-in on the directory Registry")
    users = list(
        database.scalars(
            select(User).where(
                User.id.in_(set(payload.user_ids)),
                User.active.is_(True),
                User.oidc_issuer == settings.sso_issuer,
                User.oidc_subject.is_not(None),
            )
        )
    )
    if len(users) != len(set(payload.user_ids)):
        raise HTTPException(422, "Unknown or inactive Icy Seas account")
    server = database.get(CourierServer, server_id, with_for_update=True)
    if server is None:
        server = CourierServer(id=server_id)
        database.add(server)
    server.name = payload.name
    server.url = payload.url
    server.users = users
    record_event(
        database,
        actor=actor,
        action="server.directory_updated",
        object_type="courier_server",
        object_id=server_id,
        metadata={"url": payload.url, "user_ids": [str(user.id) for user in users]},
    )
    try:
        database.commit()
    except IntegrityError as error:
        database.rollback()
        raise HTTPException(409, "Server ID or URL is already registered") from error
    return server
