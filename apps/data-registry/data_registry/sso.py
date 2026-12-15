"""Registry-mediated OpenID Connect login for the public Courier desktop client."""

import base64
import hashlib
import secrets
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Literal
from urllib.parse import urlencode, urlsplit

import httpx
import jwt
from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from .audit import record_event
from .dependencies import AdminActor, Configuration, Database
from .models import CourierSession, Project, UploadInvitation, User
from .schemas import ProjectResponse, SessionResponse
from .security import generate_refresh_token, generate_session_token, hash_token

REDIRECT_URI = "http://127.0.0.1:47822/callback"
FLOW_SECONDS = 300
Purpose = Literal["upload", "download"]
router = APIRouter(prefix="/api/v1")


class StartRequest(BaseModel):
    purpose: Purpose


class StartResponse(BaseModel):
    authorization_url: str
    state: str
    handle: str


class FinishRequest(BaseModel):
    code: str = Field(min_length=1, max_length=4096)
    handle: str = Field(min_length=1, max_length=256)
    courier_version: str = Field(min_length=1, max_length=40)


class GrantRequest(BaseModel):
    project_ids: list[str] = Field(max_length=1000)


def _origin(url: str) -> tuple:
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or parsed.query
    ):
        raise ValueError("invalid SSO URL")
    return parsed.scheme, parsed.hostname, parsed.port or 443


def _metadata(client: httpx.Client, issuer: str) -> dict:
    origin = _origin(issuer)
    response = client.get(f"{issuer}/.well-known/openid-configuration")
    response.raise_for_status()
    metadata = response.json()
    if metadata["issuer"] != issuer or any(
        _origin(metadata[field]) != origin
        for field in ("authorization_endpoint", "token_endpoint", "jwks_uri")
    ):
        raise ValueError("invalid provider metadata")
    return metadata


def _derived(handle: str, label: str, settings: Configuration) -> str:
    return hash_token(
        f"courier-oidc:{settings.sso_issuer}:{settings.sso_client_id}:{label}:{handle}", settings
    )


def _handle_purpose(handle: str, settings: Configuration) -> Purpose:
    try:
        purpose, created, nonce, signature = handle.split(".")
        age = int(time.time()) - int(created)
        if (
            purpose not in {"upload", "download"}
            or not 0 <= age <= FLOW_SECONDS
            or not secrets.compare_digest(
                signature, _derived(f"{purpose}.{created}.{nonce}", "handle", settings)
            )
        ):
            raise ValueError
    except ValueError:
        raise HTTPException(401, "SSO sign-in expired or invalid") from None
    return purpose


@router.get("/auth/sso")
def sso_availability(settings: Configuration) -> dict:
    return {"enabled": settings.sso_enabled}


@router.post("/auth/sso/start", response_model=StartResponse)
def start(payload: StartRequest, settings: Configuration, response: Response) -> StartResponse:
    if not settings.sso_enabled:
        raise HTTPException(404, "SSO is unavailable")
    try:
        with httpx.Client(timeout=8, trust_env=False) as client:
            metadata = _metadata(client, settings.sso_issuer)
    except (ValueError, KeyError, TypeError, httpx.HTTPError):
        raise HTTPException(502, "SSO provider is unavailable") from None
    unsigned = f"{payload.purpose}.{int(time.time())}.{secrets.token_urlsafe(32)}"
    handle = f"{unsigned}.{_derived(unsigned, 'handle', settings)}"
    state = _derived(handle, "state", settings)
    verifier = _derived(handle, "verifier", settings)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    params = urlencode(
        {
            "client_id": settings.sso_client_id,
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "scope": "openid profile",
            "state": state,
            "nonce": _derived(handle, "nonce", settings),
            "code_challenge_method": "S256",
            "code_challenge": challenge.rstrip(b"=").decode(),
        }
    )
    response.headers["Cache-Control"] = "no-store"
    return StartResponse(
        authorization_url=f"{metadata['authorization_endpoint']}?{params}",
        state=state,
        handle=handle,
    )


def _verify_identity(payload: FinishRequest, settings: Configuration) -> dict:
    with httpx.Client(timeout=8, trust_env=False) as client:
        metadata = _metadata(client, settings.sso_issuer)
        response = client.post(
            metadata["token_endpoint"],
            data={
                "grant_type": "authorization_code",
                "client_id": settings.sso_client_id,
                "redirect_uri": REDIRECT_URI,
                "code": payload.code,
                "code_verifier": _derived(payload.handle, "verifier", settings),
            },
        )
        response.raise_for_status()
        token = response.json()["id_token"]
        header = jwt.get_unverified_header(token)
        if header.get("alg") != "RS256" or not isinstance(header.get("kid"), str):
            raise ValueError("invalid signing algorithm")
        keys = client.get(metadata["jwks_uri"])
        keys.raise_for_status()
        matches = [
            key
            for key in keys.json()["keys"]
            if key.get("kid") == header["kid"]
            and key.get("kty") == "RSA"
            and key.get("alg", "RS256") == "RS256"
            and key.get("use", "sig") == "sig"
        ]
        if len(matches) != 1:
            raise ValueError("invalid signing key")
    claims = jwt.decode(
        token,
        jwt.PyJWK.from_dict(matches[0], algorithm="RS256"),
        algorithms=["RS256"],
        issuer=settings.sso_issuer,
        audience=settings.sso_client_id,
        options={"require": ["iss", "sub", "aud", "exp", "iat", "nonce"]},
    )
    audience = claims["aud"]
    azp = claims.get("azp")
    if (
        claims.get("typ") not in (None, "ID")
        or azp not in (None, settings.sso_client_id)
        or (isinstance(audience, list) and len(audience) > 1 and azp is None)
        or claims["nonce"] != _derived(payload.handle, "nonce", settings)
        or not 0 < len(claims["sub"]) <= 255
    ):
        raise ValueError("invalid identity claims")
    return claims


def _grant(database: Database, user: User, purpose: Purpose, settings: Configuration):
    grant = database.scalar(
        select(UploadInvitation)
        .where(UploadInvitation.user_id == user.id, UploadInvitation.sso_purpose == purpose)
        .with_for_update(of=UploadInvitation)
    )
    if grant is None:
        grant = UploadInvitation(
            user=user,
            purpose=purpose,
            sso_purpose=purpose,
            projects=[],
            token_hash=hash_token(generate_session_token(), settings),
            expires_at=datetime.now(UTC),
            created_by="registry:sso",
        )
        database.add(grant)
    return grant


@router.post("/auth/sso/finish", response_model=SessionResponse)
def finish(
    payload: FinishRequest, database: Database, settings: Configuration, response: Response
) -> SessionResponse:
    if not settings.sso_enabled:
        raise HTTPException(404, "SSO is unavailable")
    purpose = _handle_purpose(payload.handle, settings)
    try:
        claims = _verify_identity(payload, settings)
    except (ValueError, KeyError, TypeError, jwt.PyJWTError, httpx.HTTPError):
        raise HTTPException(401, "SSO identity could not be verified") from None
    query = (
        select(User)
        .where(User.oidc_issuer == settings.sso_issuer, User.oidc_subject == claims["sub"])
        .with_for_update()
    )
    user = database.scalar(query)
    if user is None:
        try:
            with database.begin_nested():
                name = claims.get("name")
                user = User(
                    oidc_issuer=settings.sso_issuer,
                    oidc_subject=claims["sub"],
                    display_name=(name.strip()[:200] if isinstance(name, str) else "")
                    or "Icy Seas member",
                )
                database.add(user)
                database.flush()
        except IntegrityError:
            user = database.scalar(query)
    if user is None or not user.active:
        raise HTTPException(403, "Courier account is inactive")
    grant = _grant(database, user, purpose, settings)
    now = datetime.now(UTC)
    deadline = now + timedelta(seconds=settings.sso_session_lifetime_seconds)
    token, refresh = generate_session_token(), generate_refresh_token()
    session = CourierSession(
        invitation=grant,
        token_hash=hash_token(token, settings),
        refresh_token_hash=hash_token(refresh, settings),
        client_identifier="courier-desktop-sso",
        courier_version=payload.courier_version,
        refresh_expires_at=deadline,
        expires_at=min(deadline, now + timedelta(seconds=settings.session_lifetime_seconds)),
    )
    database.add(session)
    database.flush()
    record_event(
        database,
        actor=session.actor,
        action="session.sso_authenticated",
        object_type="courier_session",
        object_id=str(session.id),
    )
    database.commit()
    response.headers["Cache-Control"] = "no-store"
    return SessionResponse(
        access_token=token,
        refresh_token=refresh,
        expires_at=session.expires_at,
        refresh_expires_at=deadline,
        projects=[ProjectResponse.model_validate(p) for p in grant.accessible_projects],
        purpose=purpose,
        user=user,
    )


@router.put("/admin/sso/users/{user_id}/projects/{purpose}", response_model=list[ProjectResponse])
def set_projects(
    user_id: uuid.UUID,
    purpose: Purpose,
    payload: GrantRequest,
    database: Database,
    settings: Configuration,
    actor: AdminActor,
) -> list[ProjectResponse]:
    user = database.get(User, user_id, with_for_update=True)
    if user is None or user.oidc_subject is None:
        raise HTTPException(404, "SSO account not found")
    projects = list(
        database.scalars(
            select(Project).where(
                Project.public_id.in_(payload.project_ids), Project.status == "active"
            )
        )
    )
    if len(projects) != len(set(payload.project_ids)):
        raise HTTPException(422, "Unknown or inactive project")
    grant = _grant(database, user, purpose, settings)
    grant.projects = projects
    record_event(
        database,
        actor=actor,
        action="user.sso_projects_updated",
        object_type="user",
        object_id=str(user_id),
        metadata={"purpose": purpose, "project_ids": payload.project_ids},
    )
    database.commit()
    return [ProjectResponse.model_validate(project) for project in projects]
