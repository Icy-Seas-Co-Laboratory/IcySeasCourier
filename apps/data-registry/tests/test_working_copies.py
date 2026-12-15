import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from test_control_plane import ADMIN, create_invitation, create_project, exchange
from test_publication import verified_transfer

from data_registry.copy_worker import run_one
from data_registry.models import Transfer

ENDPOINT = "/api/v1/admin/working-copies"


def test_working_copy_lifecycle_preserves_verified_source(
    client, database_factory, fake_storage, settings, tmp_path
):
    assert client.get(ENDPOINT).status_code == 401
    assert client.get(ENDPOINT, headers=ADMIN).json() == {"enabled": False, "copies": []}
    settings.working_copies_enabled = True
    settings.working_copy_root = tmp_path

    create_project(client)
    upload = exchange(client, create_invitation(client)["invitation_code"])
    headers = {"Authorization": f"Bearer {upload['access_token']}"}
    fixture, storage = verified_transfer()
    response = client.post(
        "/api/v1/transfers",
        headers=headers,
        json={
            "project_code": "P26014",
            "source_name": "mixed",
            "file_count": fixture.file_count,
            "original_bytes": fixture.original_bytes,
            "courier_version": "0.4.1",
            "idempotency_key": "working-copy-test",
        },
    )
    assert response.status_code == 201
    transfer_id = response.json()["public_id"]
    payload = {"transfer_id": fixture.public_id, "name": "Cast analysis"}
    assert (
        client.post(
            ENDPOINT, json={**payload, "transfer_id": transfer_id}, headers=ADMIN
        ).status_code
        == 409
    )

    with database_factory.begin() as database:
        row = database.scalar(select(Transfer).where(Transfer.public_id == transfer_id))
        row.public_id = fixture.public_id
        row.status = "complete"
        row.verified_at = datetime.now(UTC)
        row.manifest = fixture.manifest
        row.manifest_sha256 = fixture.manifest_sha256
        for item in list(fixture.transport_objects):
            item.transfer = row
            for file in item.files:
                file.transfer = row
                file.compression = item.compression
                file.transport_encoding_version = item.encoding_version
                file.object_key = item.object_key
                file.status = "verified"
            database.add(item)
    fake_storage.objects.update(storage.objects)

    def queue(body):
        response = client.post(ENDPOINT, json=body, headers=ADMIN)
        assert response.status_code == 202, response.text
        return response.json()["id"]

    def work():
        with database_factory() as database:
            assert run_one(database, settings, fake_storage)

    first = queue(payload)
    second = queue({**payload, "name": "Second analysis"})
    work()
    work()
    first_root = tmp_path / uuid.UUID(first).hex
    second_root = tmp_path / uuid.UUID(second).hex
    assert (first_root / "data/casts/nested/ice.dat").read_bytes() == b"ice"
    assert (first_root / "provenance/source-manifest-v3.json").is_file()
    assert (
        client.delete(f"/api/v1/admin/transfers/{fixture.public_id}", headers=ADMIN).status_code
        == 409
    )

    files = f"{ENDPOINT}/{first}/files"
    edit = f"{ENDPOINT}/{first}/edit"
    response = client.get(files, params={"path": "casts/nested"}, headers=ADMIN)
    assert [(item["name"], item["size"]) for item in response.json()["entries"]] == [("ice.dat", 3)]
    assert client.get(files, params={"path": "../"}, headers=ADMIN).status_code == 422
    assert (
        client.post(
            edit, json={"path": "casts", "new_name": "../escape"}, headers=ADMIN
        ).status_code
        == 409
    )
    assert (
        client.post(
            edit, json={"path": "casts", "new_name": "Field casts"}, headers=ADMIN
        ).status_code
        == 204
    )
    assert (first_root / "data/Field casts/nested/ice.dat").is_file()
    assert (second_root / "data/casts/nested/ice.dat").is_file()

    collision = queue({"name": "Merge", "copy_ids": [first, second]})
    work()
    failed = next(
        row
        for row in client.get(ENDPOINT, headers=ADMIN).json()["copies"]
        if row["id"] == collision
    )
    assert failed["status"] == "failed"
    assert "Merge conflict" in failed["error"]
    assert not (tmp_path / uuid.UUID(collision).hex).exists()

    removed_path = "déploiement/900.tsv"
    assert client.post(edit, json={"path": removed_path}, headers=ADMIN).status_code == 204
    assert not (first_root / "data" / removed_path).exists()
    assert [item.read_bytes() for item in (first_root / "removed").iterdir()] == [b"ocean"]
    assert (
        client.patch(f"{ENDPOINT}/{collision}", json={"retry": True}, headers=ADMIN).status_code
        == 200
    )
    work()
    result = tmp_path / uuid.UUID(collision).hex
    assert (result / "data/Field casts/nested/ice.dat").read_bytes() == b"ice"
    assert (result / "data" / removed_path).read_bytes() == b"ocean"

    assert (
        client.patch(f"{ENDPOINT}/{first}", json={"removed": True}, headers=ADMIN).status_code
        == 200
    )
    assert client.get(files, headers=ADMIN).status_code == 404
    assert (
        client.patch(
            f"{ENDPOINT}/{first}", json={"removed": False, "name": "Restored"}, headers=ADMIN
        ).status_code
        == 200
    )
    assert client.get(files, headers=ADMIN).status_code == 200
    assert (first_root / "data/Field casts/nested/ice.dat").is_file()
    assert fake_storage.objects == storage.objects
    with database_factory() as database:
        original = database.scalar(select(Transfer).where(Transfer.public_id == fixture.public_id))
        assert original.manifest == fixture.manifest
        assert original.manifest_sha256 == fixture.manifest_sha256
