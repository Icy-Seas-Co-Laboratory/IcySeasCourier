import hashlib
import io
import json
import uuid
from datetime import UTC, datetime

import pytest
from test_retrieval import encoded_pack

from data_registry.models import Transfer, TransferFile, TransferObject
from data_registry.publication import (
    MULTIPART_CHUNK_SIZE,
    DiskPublication,
    PublicationError,
    SeaweedPublication,
    publish_transfer,
)

MTIME = "2026-12-15T12:34:56.123456-09:00"


class MemoryStorage:
    bucket = "test"

    def __init__(self, objects=None) -> None:
        self.objects = dict(objects or {})
        self.internal = self
        self.uploads = {}

    def ensure_bucket(self):
        pass

    def open_object(self, key):
        return io.BytesIO(self.objects[key])

    def delete_object(self, key):
        del self.objects[key]

    def authorize_download(self, key):
        return f"https://objects.test/{key}?download=1"

    def put_object(self, **request):
        key = request["Key"]
        assert request["IfNoneMatch"] == "*"
        if key in self.objects:
            raise FileExistsError(key)
        self.objects[key] = request["Body"]

    def create_multipart(self, key):
        upload_id = uuid.uuid4().hex
        self.uploads[upload_id] = (key, {})
        return upload_id

    def upload_part(self, **request):
        key, parts = self.uploads[request["UploadId"]]
        assert key == request["Key"]
        parts[request["PartNumber"]] = request["Body"].read()
        return {"ETag": str(request["PartNumber"])}

    def complete_multipart_upload(self, **request):
        key, parts = self.uploads.pop(request["UploadId"])
        assert key == request["Key"]
        assert request["IfNoneMatch"] == "*"
        self.put_object(Key=key, IfNoneMatch="*", Body=b"".join(parts.values()))

    def abort_multipart(self, key, upload_id):
        self.uploads.pop(upload_id)


def compact(payload):
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()


def verified_transfer(standalone=b"ocean", path="déploiement/900.tsv"):
    standalone_object = uuid.uuid4()
    pack_object = uuid.uuid4()
    files = [
        (standalone_object, path, standalone),
        (pack_object, "casts/empty.csv", b""),
        (pack_object, "casts/nested/ice.dat", b"ice"),
    ]
    objects = []
    manifest_objects = []
    manifest_files = []
    source = {}
    for object_id, kind, compression, encoding in (
        (standalone_object, "file", "none", 1),
        (pack_object, "pack", "zstd", 2),
    ):
        key = f"incoming/{object_id.hex}/payload"
        members = [(path, content) for owner, path, content in files if owner == object_id]
        source[key] = members[0][1] if kind == "file" else encoded_pack(members)
        original_bytes = sum(len(content) for _, content in members)
        item = TransferObject(
            id=object_id,
            object_key=key,
            kind=kind,
            compression=compression,
            encoding_version=encoding,
            original_bytes=original_bytes,
        )
        objects.append(item)
        manifest_objects.append(
            {
                "id": str(object_id),
                "kind": kind,
                "compression": compression,
                "encoding_version": encoding,
                "original_bytes": original_bytes,
            }
        )
        for index, (path, content) in enumerate(members):
            digest = hashlib.sha256(content).hexdigest()
            item.files.append(
                TransferFile(
                    relative_path=path,
                    original_size=len(content),
                    original_sha256=digest,
                    hash_algorithm="sha256",
                    transport_object_id=object_id,
                    member_index=index,
                    modified_at=datetime.fromisoformat(MTIME),
                )
            )
            manifest_files.append(
                {
                    "path": path,
                    "mtime": MTIME,
                    "digest": {"algorithm": "sha256", "value": digest},
                    "size": len(content),
                    "transport": {"object_id": str(object_id), "member_index": index},
                }
            )
    total = sum(len(content) for _, _, content in files)
    manifest = {
        "schema": "icy-seas-transfer-manifest",
        "version": 3,
        "transfer_id": "ISC-TR-PORTABLE",
        "project": "P26014",
        "created_at": datetime.now(UTC).isoformat(),
        "courier": {"version": "0.4.1", "platform": "test", "transport_encoding_version": 2},
        "source": {"name": "mixed"},
        "summary": {"file_count": len(files), "original_bytes": total},
        "transport_objects": manifest_objects,
        "files": manifest_files,
    }
    transfer = Transfer(
        public_id=manifest["transfer_id"],
        status="complete",
        file_count=len(files),
        original_bytes=total,
        manifest=manifest,
        manifest_sha256=hashlib.sha256(compact(manifest)).hexdigest(),
        transport_objects=objects,
    )
    return transfer, MemoryStorage(source)


def test_disk_and_seaweedfs_publish_the_same_portable_inventory(tmp_path):
    transfer, source = verified_transfer()
    generation = uuid.uuid4().hex
    disk = DiskPublication(tmp_path)
    remote = MemoryStorage()
    seaweed = SeaweedPublication(remote, "published/v1")

    local_dataset = publish_transfer(transfer, source, disk, generation)
    remote_dataset = publish_transfer(transfer, source, seaweed, generation)

    directory = tmp_path / local_dataset.locator
    inventory = (directory / "files.jsonl").read_bytes()
    assert inventory == remote.objects[f"{remote_dataset.locator}/files.jsonl"]
    expected_first_row = (
        b'{"digest":{"algorithm":"sha256","value":'
        b'"e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"},'
        b'"mtime":"2026-12-15T12:34:56.123456-09:00","path":"casts/empty.csv","size":0}'
    )
    assert inventory.splitlines()[0] == expected_first_row
    assert b"d\xc3\xa9ploiement/900.tsv" in inventory
    assert local_dataset.manifest == remote_dataset.manifest
    assert local_dataset.manifest["dataset_id"] == hashlib.sha256(inventory).hexdigest()
    assert local_dataset.manifest["registry_manifest_sha256"] == transfer.manifest_sha256
    assert disk.file_path(local_dataset.locator, "casts/empty.csv").read_bytes() == b""
    assert disk.file_path(local_dataset.locator, "casts/nested/ice.dat").read_bytes() == b"ice"
    assert remote.objects[f"{remote_dataset.locator}/data/déploiement/900.tsv"] == b"ocean"
    assert remote.objects[f"{remote_dataset.locator}/data/casts/empty.csv"] == b""
    receipt = json.loads((directory / "provenance/receipt.json").read_bytes())
    assert (
        receipt["events_sha256"]
        == hashlib.sha256((directory / "provenance/events.jsonl").read_bytes()).hexdigest()
    )
    assert seaweed.authorize_download(remote_dataset.locator, "casts/nested/ice.dat").endswith(
        f"/{generation}/data/casts/nested/ice.dat?download=1"
    )
    with pytest.raises(PublicationError):
        seaweed.authorize_download(remote_dataset.locator, "../manifest.json")
    with pytest.raises(FileExistsError):
        publish_transfer(transfer, source, disk, generation)
    with pytest.raises(FileExistsError):
        publish_transfer(transfer, source, seaweed, generation)
    assert disk.file_path(local_dataset.locator, "casts/nested/ice.dat").read_bytes() == b"ice"


def test_failed_verification_cleans_private_disk_and_s3_staging(tmp_path):
    transfer, source = verified_transfer()
    generation = uuid.uuid4().hex
    remote = MemoryStorage()
    for item in transfer.transport_objects:
        if item.kind == "file":
            source.objects[item.object_key] = b"wrong"

    for target in (DiskPublication(tmp_path), SeaweedPublication(remote, "published")):
        with pytest.raises(PublicationError, match="does not match the manifest"):
            publish_transfer(transfer, source, target, generation)
    assert not any(tmp_path.iterdir())
    assert not remote.objects


def test_seaweedfs_validates_large_object_before_completing_multipart():
    data = b"x" * (MULTIPART_CHUNK_SIZE + 1)
    transfer, source = verified_transfer(data)
    remote = MemoryStorage()
    target = SeaweedPublication(remote, "published")
    dataset = publish_transfer(transfer, source, target, uuid.uuid4().hex)
    assert remote.objects[f"{dataset.locator}/data/déploiement/900.tsv"] == data
    assert not remote.uploads

    for item in transfer.transport_objects:
        if item.kind == "file":
            source.objects[item.object_key] = b"y" + data[1:]
    with pytest.raises(PublicationError, match="does not match the manifest"):
        publish_transfer(transfer, source, target, uuid.uuid4().hex)
    assert not remote.uploads
    assert set(key.split("/")[1] for key in remote.objects) == {dataset.locator.split("/")[1]}


def test_publication_rejects_unsafe_path_before_opening_staging(tmp_path):
    transfer, source = verified_transfer(path="nested/a:invalid")
    root = tmp_path / "publication"
    with pytest.raises(PublicationError, match="unsafe publication path"):
        publish_transfer(transfer, source, DiskPublication(root), uuid.uuid4().hex)
    assert not root.exists()
