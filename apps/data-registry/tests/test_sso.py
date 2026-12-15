import base64
import hashlib
import json
import time
import uuid
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from data_registry import sso

ADMIN = {"X-Admin-Key": "test-admin-key"}


@pytest.fixture
def provider(monkeypatch, settings):
    settings.sso_enabled = True
    settings.sso_session_lifetime_seconds = 600
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    metadata = {
        name: settings.sso_issuer + f"/{name}"
        for name in ("authorization_endpoint", "token_endpoint", "jwks_uri")
    }
    metadata["issuer"] = settings.sso_issuer
    pending = {}
    public_key = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    public_key.update(kid="test", alg="RS256", use="sig")
    client = httpx.Client

    def provider_response(request):
        if request.url.path.endswith("/.well-known/openid-configuration"):
            return httpx.Response(200, json=metadata)
        if str(request.url) == metadata["jwks_uri"]:
            return httpx.Response(200, json={"keys": [public_key]})
        assert str(request.url) == metadata["token_endpoint"]
        form = parse_qs(request.content.decode())
        assert form["client_id"] == ["courier-desktop"]
        assert form["redirect_uri"] == [sso.REDIRECT_URI]
        entry = pending.pop(form["code"][0], None)
        if entry is None:
            return httpx.Response(400, json={"error": "invalid_grant"})
        verifier = form["code_verifier"][0]
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        assert challenge.rstrip(b"=").decode() == entry.pop("expected_challenge")
        return httpx.Response(
            200,
            json={"id_token": jwt.encode(entry, key, algorithm="RS256", headers={"kid": "test"})},
        )

    monkeypatch.setattr(
        sso.httpx,
        "Client",
        lambda **options: client(transport=httpx.MockTransport(provider_response), **options),
    )

    def authorize(desktop, purpose="upload", **overrides):
        started = desktop.post("/api/v1/auth/sso/start", json={"purpose": purpose})
        assert started.status_code == 200, started.text
        data = started.json()
        query = parse_qs(urlsplit(data["authorization_url"]).query)
        assert query["state"] == [data["state"]]
        assert query["code_challenge_method"] == ["S256"]
        assert "handle" not in query
        code = str(uuid.uuid4())
        pending[code] = {
            "iss": settings.sso_issuer,
            "sub": "member-1",
            "aud": "courier-desktop",
            "azp": "courier-desktop",
            "typ": "ID",
            "name": "SSO Member",
            "iat": int(time.time()),
            "exp": int(time.time()) + 60,
            "nonce": query["nonce"][0],
            "expected_challenge": query["code_challenge"][0],
            **overrides,
        }
        return {"code": code, "handle": data["handle"], "courier_version": "test"}

    return authorize


def bearer(session):
    return {"Authorization": "Bearer " + session["access_token"]}


def test_sso_grants_and_reauthentication(client, provider):
    payload = provider(client)
    login = client.post("/api/v1/auth/sso/finish", json=payload)
    assert login.status_code == 200, login.text
    assert client.post("/api/v1/auth/sso/finish", json=payload).status_code == 401
    first = login.json()
    assert first["projects"] == []
    user_id = first["user"]["id"]
    project = client.post("/api/v1/admin/projects", headers=ADMIN, json={"name": "Test"}).json()
    grant = f"/api/v1/admin/sso/users/{user_id}/projects/upload"
    new_transfer = {
        "project_id": project["project_id"],
        "source_name": "test",
        "file_count": 1,
        "original_bytes": 1,
        "courier_version": "test",
        "idempotency_key": "sso-fixture",
    }
    assert (
        client.post("/api/v1/transfers", headers=bearer(first), json=new_transfer).status_code
        == 403
    )
    assert (
        client.put(grant, headers=ADMIN, json={"project_ids": [project["project_id"]]}).status_code
        == 200
    )
    transfer = client.post("/api/v1/transfers", headers=bearer(first), json=new_transfer)
    assert transfer.status_code == 201, transfer.text
    status_url = f"/api/v1/transfers/{transfer.json()['public_id']}"

    second = client.post("/api/v1/auth/sso/finish", json=provider(client)).json()
    assert second["user"]["id"] == user_id
    assert client.get(status_url, headers=bearer(second)).status_code == 200
    retry = client.post("/api/v1/transfers", headers=bearer(second), json=new_transfer)
    assert retry.status_code == 200 and retry.json()["public_id"] == transfer.json()["public_id"]
    other = client.post("/api/v1/auth/sso/finish", json=provider(client, sub="other")).json()
    assert other["user"]["id"] != user_id
    assert client.get(status_url, headers=bearer(other)).status_code == 403
    refresh = client.post(
        "/api/v1/auth/sessions/refresh", json={"refresh_token": first["refresh_token"]}
    )
    assert refresh.status_code == 200
    assert refresh.json()["refresh_expires_at"] == first["refresh_expires_at"]
    assert client.put(grant, headers=ADMIN, json={"project_ids": []}).status_code == 200
    assert client.get(status_url, headers=bearer(second)).status_code == 403
    assert client.get("/api/v1/admin/invitations", headers=ADMIN).json() == []


@pytest.mark.parametrize(
    "claims",
    [{"nonce": "wrong"}, {"aud": "portal"}, {"sub": ""}, {"typ": "Bearer"}, {"exp": 1}],
)
def test_sso_rejects_invalid_identity_claims(client, provider, claims):
    response = client.post("/api/v1/auth/sso/finish", json=provider(client, **claims))
    assert response.status_code == 401


def test_sso_disabled_by_default(client):
    assert client.get("/api/v1/auth/sso").json() == {"enabled": False}
    assert client.post("/api/v1/auth/sso/start", json={"purpose": "upload"}).status_code == 404


def test_directory_only_returns_registered_servers_for_the_signed_in_account(client, provider):
    def sign_in(**claims):
        response = client.post(
            "/api/v1/auth/sso/finish", json=provider(client, purpose="download", **claims)
        )
        assert response.status_code == 200
        return response.json()

    member, other = sign_in(), sign_in(sub="member-2")
    listing = "/api/v1/auth/sso/servers"
    server = "/api/v1/admin/sso/servers/plankline-7"
    assert client.get(listing).status_code == 401
    assert client.get(listing, headers=bearer(member)).json() == []
    registration = {
        "name": "Plankline 7",
        "url": "https://plankline-7.example.test/",
        "user_ids": [member["user"]["id"]],
    }
    assert client.put(server, headers=bearer(member), json=registration).status_code == 401
    response = client.put(server, headers=ADMIN, json=registration)
    assert response.status_code == 200, response.text
    assert client.get(listing, headers=bearer(member)).json() == [
        {
            "id": "plankline-7",
            "name": "Plankline 7",
            "url": "https://plankline-7.example.test",
        }
    ]
    assert client.get(listing, headers=bearer(other)).json() == []
    assert client.get("/api/v1/auth/session", headers=bearer(member)).json()["projects"] == []
    for invalid in (
        "http://plankline-7.example.test",
        "https://user:pass@plankline-7.example.test",
        "https://plankline-7.example.test/subpath",
    ):
        assert (
            client.put(server, headers=ADMIN, json={**registration, "url": invalid}).status_code
            == 422
        )
    assert (
        client.put(server, headers=ADMIN, json={**registration, "user_ids": []}).status_code == 200
    )
    assert client.get(listing, headers=bearer(member)).json() == []
