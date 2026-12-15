import re
import uuid
from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from data_registry.identity import project_public_id
from data_registry.models import Project

ADMIN = {"X-Admin-Key": "test-admin-key"}


def create_project(client: TestClient) -> dict:
    response = client.post(
        "/api/v1/admin/projects",
        headers=ADMIN,
        json={"name": "Autumn shelf survey", "short_name": "Shelf"},
    )
    assert response.status_code == 201, response.text
    return response.json()


def create_invitation(client: TestClient, project_id: str, **fields) -> dict:
    response = client.post(
        "/api/v1/admin/invitations",
        headers=ADMIN,
        json={
            "project_ids": [project_id],
            "created_by": "identity-test",
            "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            **fields,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def exchange_request(code: str) -> dict:
    return {
        "invitation_code": code,
        "client_identifier": "The same visible client name",
        "courier_version": "0.4.1",
    }


def exchange(client: TestClient, invitation: dict) -> dict:
    response = client.post(
        "/api/v1/auth/invitations/exchange",
        json=exchange_request(invitation["invitation_code"]),
    )
    assert response.status_code == 200, response.text
    return response.json()


def bearer(session: dict) -> dict[str, str]:
    return {"Authorization": f"Bearer {session['access_token']}"}


def test_project_public_id_retains_leading_zeros(
    client: TestClient, database_factory: sessionmaker[Session]
) -> None:
    identity = uuid.UUID("00000000-0000-4000-8000-00000000a1b2")
    with database_factory() as database:
        database.add(Project(id=identity, project_code="P10327", name="Legacy project"))
        database.commit()
    project = client.get("/api/v1/admin/projects", headers=ADMIN).json()[0]
    assert project["project_id"] == project_public_id(identity) == "000000000000a1b2"
    assert project["short_name"] == "P10327"
    invitation = create_invitation(client, project["project_id"])
    assert invitation["project_codes"] == ["P10327"]
    assert invitation["project_ids"] == ["000000000000a1b2"]


def test_project_rename_preserves_both_selectors_and_transfer_identity(client: TestClient) -> None:
    project = create_project(client)
    assert re.fullmatch(r"P[0-9]{5}", project["project_code"])
    assert project["project_id"] == project_public_id(uuid.UUID(project["id"]))
    invitation = create_invitation(client, project["project_id"])
    headers = bearer(exchange(client, invitation))
    body = {
        "source_name": "autumn-cast-001",
        "file_count": 1,
        "original_bytes": 23,
        "idempotency_key": "identity-regression",
        "courier_version": "0.4.1",
    }
    registered = client.post(
        "/api/v1/transfers", headers=headers, json={**body, "project_id": project["project_id"]}
    )
    assert registered.status_code == 201, registered.text
    transfer = registered.json()
    assert uuid.UUID(transfer["public_id"]).version == 7
    assert transfer["project_id"] == project["id"]
    assert transfer["project_public_id"] == project["project_id"]
    assert transfer["project_code"] == project["project_code"]

    renamed = client.patch(
        f"/api/v1/admin/projects/{project['project_id']}",
        headers=ADMIN,
        json={"name": "Autumn shelf transect", "short_name": "Transect"},
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["project_id"] == project["project_id"]
    assert renamed.json()["short_name"] == "Transect"
    assert renamed.json()["project_code"] == project["project_code"]
    current = client.get("/api/v1/auth/session", headers=headers)
    assert current.json()["projects"][0]["name"] == "Autumn shelf transect"

    updated = client.patch(
        f"/api/v1/admin/invitations/{invitation['id']}",
        headers=ADMIN,
        json={"project_codes": [project["project_code"]]},
    )
    assert updated.status_code == 200, updated.text
    resumed = client.post(
        "/api/v1/transfers", headers=headers, json={**body, "project_code": project["project_code"]}
    )
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["public_id"] == transfer["public_id"]

    both = client.post(
        "/api/v1/transfers",
        headers=headers,
        json={**body, "project_code": project["project_code"], "project_id": project["project_id"]},
    )
    assert both.status_code == 422
    denied = client.post(
        "/api/v1/transfers", headers=headers, json={**body, "project_id": "0" * 16}
    )
    assert denied.status_code == 403
    project_summary = client.get(
        f"/api/v1/admin/projects/{project['project_id']}/summary", headers=ADMIN
    )
    assert project_summary.status_code == 200, project_summary.text
    assert project_summary.json()["project"]["short_name"] == "Transect"


def test_named_profile_requires_the_bound_invitation(client: TestClient) -> None:
    project = create_project(client)
    created = client.post(
        "/api/v1/admin/users", headers=ADMIN, json={"display_name": "Shelf researcher"}
    )
    assert created.status_code == 201, created.text
    user = created.json()
    assert uuid.UUID(user["id"]).version == 4

    guest_invitation = create_invitation(client, project["project_id"])
    impersonation = client.post(
        "/api/v1/auth/invitations/exchange",
        json={**exchange_request(guest_invitation["invitation_code"]), "user_id": user["id"]},
    )
    assert impersonation.status_code == 422
    guest = exchange(client, guest_invitation)
    assert guest["user"] is None
    assert client.get("/api/v1/auth/profile", headers=bearer(guest)).status_code == 403

    named_invitation = create_invitation(client, project["project_id"], user_id=user["id"])
    multiple_uses = client.patch(
        f"/api/v1/admin/invitations/{named_invitation['id']}",
        headers=ADMIN,
        json={"maximum_uses": 2},
    )
    assert multiple_uses.status_code == 422
    named = exchange(client, named_invitation)
    assert named["user"] == user
    reused = client.post(
        "/api/v1/auth/invitations/exchange",
        json=exchange_request(named_invitation["invitation_code"]),
    )
    assert reused.status_code == 401
    renamed = client.patch(
        "/api/v1/auth/profile",
        headers=bearer(named),
        json={"display_name": "Preferred name"},
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json() == {"id": user["id"], "display_name": "Preferred name"}
    renewed = client.post(
        "/api/v1/auth/sessions/refresh", json={"refresh_token": named["refresh_token"]}
    )
    assert renewed.status_code == 200
    assert renewed.json()["user"] == renamed.json()
    audit = client.get("/api/v1/admin/audit-events", headers=ADMIN).json()
    event = next(event for event in audit if event["action"] == "user.display_name_updated")
    assert event["actor"] == f"user:{user['id']}"
