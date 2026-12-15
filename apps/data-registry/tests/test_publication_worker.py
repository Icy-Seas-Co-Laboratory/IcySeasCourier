from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from test_admin_projects import prepare
from test_control_plane import ADMIN, create_project, exchange

from data_registry.models import DatasetPublication, Transfer
from data_registry.publication import PublishedDataset
from data_registry.publication_worker import (
    claim_publication,
    finish_publication,
    renew_publication,
)


def _completed(client, database_factory, fake_storage):
    public_id, _, _ = prepare(client, database_factory, fake_storage)
    with database_factory() as session:
        transfer = session.scalar(select(Transfer).where(Transfer.public_id == public_id))
        transfer.status = "complete"
        transfer.verified_at = datetime.now(UTC)
        transfer.manifest = {"version": 3}
        session.commit()
        return public_id, transfer.id


def _invite_download(client, project):
    response = client.post(
        "/api/v1/admin/invitations",
        headers=ADMIN,
        json={
            "project_codes": [project],
            "purpose": "download",
            "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            "created_by": "publication-test",
        },
    )
    assert response.status_code == 201
    access_token = exchange(client, response.json()["invitation_code"])["access_token"]
    return {"Authorization": f"Bearer {access_token}"}


def test_recovery_and_project_scoped_publication_reads(
    client, database_factory, fake_storage, settings
):
    public_id, internal_id = _completed(client, database_factory, fake_storage)
    settings.publication_backend = "seaweedfs"
    with database_factory() as session:
        first = claim_publication(session, settings)
        assert first is not None
        assert claim_publication(session, settings) is None
        assert renew_publication(session, settings, first)
        job = session.get(DatasetPublication, (internal_id, "seaweedfs"))
        job.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        session.commit()
        assert not renew_publication(session, settings, first)
        second = claim_publication(session, settings)
        assert second is not None and first.lease_id != second.lease_id
    published = PublishedDataset(
        manifest={"dataset_id": "inventory-digest"},
        locator=f"published/{second.lease_id.hex}",
    )
    with database_factory() as session:
        assert not finish_publication(session, settings, first, published)
        assert finish_publication(session, settings, second, published)
        assert claim_publication(session, settings) is None

    owner = _invite_download(client, "P26014")
    create_project(client, "P26015")
    other = _invite_download(client, "P26015")
    path = f"/api/v1/downloads/{public_id}/publication"
    assert client.get(path, headers=other).json() == []
    published_status = client.get(path, headers=owner).json()
    assert published_status[0]["manifest"]["dataset_id"] == "inventory-digest"
    assert "locator" not in published_status[0]
    file = {"path": "folder/ready.txt"}
    response = client.post(f"{path}/authorize", json=file, headers=owner)
    assert response.status_code == 200
    assert response.json()["url"].endswith("/data/folder/ready.txt?download=1")
    assert client.post(f"{path}/authorize", json=file, headers=other).status_code == 404
    assert (
        client.post(
            f"{path}/authorize", json={"path": "../manifest.json"}, headers=owner
        ).status_code
        == 422
    )
    assert client.post(f"{path}/metadata/inventory", headers=owner).status_code == 200
    assert client.post(f"{path}/metadata/inventory", headers=other).status_code == 404


def test_exhaustion_and_manual_retry(client, database_factory, fake_storage, settings):
    public_id, internal_id = _completed(client, database_factory, fake_storage)
    settings.publication_backend = "disk"
    settings.publication_max_attempts = 1
    with database_factory() as session:
        claim = claim_publication(session, settings)
        assert claim is not None
        job = session.get(DatasetPublication, (internal_id, "disk"))
        job.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        session.commit()
        assert claim_publication(session, settings) is None
        session.expire_all()
        assert job.status == "failed"
    response = client.post(
        f"/api/v1/admin/transfers/{public_id}/publication/disk/retry", headers=ADMIN
    )
    assert response.status_code == 200
    assert response.json()["status"] == "pending"
    with database_factory() as session:
        assert claim_publication(session, settings) is not None
