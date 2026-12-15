use std::{fs, path::Path};

use courier_core::dataset::{inspect, verify, write_metadata};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

const MTIME: &str = "2026-12-15T12:34:56.123456Z";
const FIRST_PATH: &str = "casts/échantillon.txt";
const FIRST_CONTENT: &[u8] = b"temperature,salinity\n-1.2,31.4\n";

fn sha256(bytes: &[u8]) -> String {
    hex::encode(Sha256::digest(bytes))
}

fn create_files(root: &Path) {
    fs::create_dir_all(root.join("data/casts")).unwrap();
    fs::write(root.join("data").join(FIRST_PATH), FIRST_CONTENT).unwrap();
    fs::write(root.join("data/empty.dat"), []).unwrap();
}

fn source_manifest() -> Value {
    let object_id = "4e784eb4-0000-4000-8000-000000000001";
    json!({
        "schema": "icy-seas-transfer-manifest",
        "version": 3,
        "project": "P26014",
        "transfer_id": "ISC-TR-012345ABCDEF",
        "created_at": MTIME,
        "courier": {
            "version": "0.4.1",
            "platform": "test",
            "transport_encoding_version": 2
        },
        "source": {"name": "December casts"},
        "summary": {"file_count": 2, "original_bytes": FIRST_CONTENT.len()},
        "transport_objects": [{
            "id": object_id,
            "kind": "pack",
            "compression": "zstd",
            "encoding_version": 2,
            "original_bytes": FIRST_CONTENT.len()
        }],
        "files": [
            {
                "path": "empty.dat",
                "size": 0,
                "mtime": "2026-12-15T12:34:00Z",
                "digest": {"algorithm": "sha256", "value": sha256(b"")},
                "transport": {"object_id": object_id, "member_index": 0}
            },
            {
                "path": FIRST_PATH,
                "size": FIRST_CONTENT.len(),
                "mtime": MTIME,
                "digest": {"algorithm": "sha256", "value": sha256(FIRST_CONTENT)},
                "transport": {"object_id": object_id, "member_index": 1}
            }
        ]
    })
}

#[test]
fn catalog_preserves_metadata_and_records_restoration() {
    let temp = tempfile::tempdir().unwrap();
    let root = temp.path();
    create_files(root);
    let source = source_manifest();
    let registry_digest = "a".repeat(64);
    let manifest = write_metadata(root, &source, Some(&registry_digest)).unwrap();

    assert_eq!(manifest.project, "P26014");
    assert_eq!(manifest.source_name, "December casts");
    assert_eq!(manifest.source_transfer_id, "ISC-TR-012345ABCDEF");
    assert_eq!(manifest.registry_manifest_sha256, Some(registry_digest));
    assert_eq!(manifest.file_count, 2);
    assert_eq!(manifest.original_bytes, FIRST_CONTENT.len() as u64);
    assert_eq!(inspect(root).unwrap(), manifest);
    assert_eq!(verify(root).unwrap(), manifest);

    let expected_first = format!(
        "{{\"digest\":{{\"algorithm\":\"sha256\",\"value\":\"{}\"}},\"mtime\":\"{MTIME}\",\"path\":\"{FIRST_PATH}\",\"size\":{}}}\n",
        sha256(FIRST_CONTENT),
        FIRST_CONTENT.len()
    );
    let inventory = fs::read_to_string(root.join("files.jsonl")).unwrap();
    assert!(inventory.starts_with(&expected_first));
    assert!(inventory.ends_with('\n'));
    assert_eq!(manifest.inventory_sha256, sha256(inventory.as_bytes()));
    assert_eq!(manifest.dataset_id, manifest.inventory_sha256);

    let provenance = root.join("provenance");
    let archived = fs::read(provenance.join("source-manifest-v3.json")).unwrap();
    assert_eq!(serde_json::from_slice::<Value>(&archived).unwrap(), source);
    assert_eq!(manifest.source_manifest_sha256, sha256(&archived));
    let receipt: Value =
        serde_json::from_slice(&fs::read(provenance.join("receipt.json")).unwrap()).unwrap();
    let event_bytes = fs::read(provenance.join("events.jsonl")).unwrap();
    let event: Value = serde_json::from_slice(&event_bytes).unwrap();
    assert_eq!(receipt["inventory_sha256"], manifest.inventory_sha256);
    assert_eq!(receipt["events_sha256"], sha256(&event_bytes));
    assert_eq!(event["event"], "dataset.restored");
    assert_eq!(event["source_transfer_id"], manifest.source_transfer_id);
    assert_eq!(event["occurred_at"], receipt["verified_at"]);
}

#[test]
fn catalog_identity_survives_transfer_and_transport_changes() {
    let first = tempfile::tempdir().unwrap();
    let second = tempfile::tempdir().unwrap();
    create_files(first.path());
    create_files(second.path());
    let original = source_manifest();
    let mut repacked = original.clone();
    repacked["transfer_id"] = json!("ISC-TR-999999ABCDEF");
    let object_ids = [
        "4e784eb4-0000-4000-8000-000000000002",
        "4e784eb4-0000-4000-8000-000000000003",
    ];
    repacked["transport_objects"] = json!([
        {
            "id": object_ids[0], "kind": "file", "compression": "none",
            "encoding_version": 1, "original_bytes": 0
        },
        {
            "id": object_ids[1], "kind": "file", "compression": "none",
            "encoding_version": 1, "original_bytes": FIRST_CONTENT.len()
        }
    ]);
    let files = repacked["files"].as_array_mut().unwrap();
    for (file, object_id) in files.iter_mut().zip(object_ids) {
        file["transport"] = json!({"object_id": object_id, "member_index": 0});
    }
    files.reverse();

    let before = write_metadata(first.path(), &original, None).unwrap();
    let after = write_metadata(second.path(), &repacked, None).unwrap();
    assert_eq!(before.dataset_id, after.dataset_id);
    assert_eq!(before.inventory_sha256, after.inventory_sha256);
    assert_ne!(before.source_transfer_id, after.source_transfer_id);
    assert_ne!(before.source_manifest_sha256, after.source_manifest_sha256);
    assert_eq!(verify(first.path()).unwrap(), before);
    assert_eq!(verify(second.path()).unwrap(), after);
}

#[test]
fn verify_rejects_corruption_and_unlisted_files() {
    let temp = tempfile::tempdir().unwrap();
    let root = temp.path();
    create_files(root);
    write_metadata(root, &source_manifest(), None).unwrap();
    let file = root.join("data").join(FIRST_PATH);
    fs::write(&file, vec![b'x'; FIRST_CONTENT.len()]).unwrap();
    assert!(
        verify(root)
            .unwrap_err()
            .to_string()
            .contains("file does not match inventory")
    );

    fs::write(file, FIRST_CONTENT).unwrap();
    fs::write(root.join("data/casts/unlisted.txt"), b"unexpected").unwrap();
    assert!(
        verify(root)
            .unwrap_err()
            .to_string()
            .contains("unlisted entry")
    );
}

#[test]
fn verify_rejects_altered_provenance() {
    let temp = tempfile::tempdir().unwrap();
    let root = temp.path();
    create_files(root);
    write_metadata(root, &source_manifest(), None).unwrap();
    fs::write(
        root.join("provenance/events.jsonl"),
        b"{\"event\":\"altered\"}\n",
    )
    .unwrap();
    assert!(verify(root).unwrap_err().to_string().contains("event"));
}

#[test]
fn catalog_rejects_unsafe_paths() {
    for unsafe_path in [
        "../outside.txt",
        "/absolute.txt",
        "casts/../escape.txt",
        "casts//double.txt",
        "casts\\backslash.txt",
        "C:/drive.txt",
    ] {
        let temp = tempfile::tempdir().unwrap();
        create_files(temp.path());
        let mut source = source_manifest();
        source["files"][0]["path"] = json!(unsafe_path);
        let error = write_metadata(temp.path(), &source, None).unwrap_err();
        assert!(error.to_string().contains("unsafe path"), "{error}");
        assert!(!temp.path().join("manifest.json").exists());
    }
}

#[test]
fn catalog_rejects_unlisted_staged_files() {
    let temp = tempfile::tempdir().unwrap();
    create_files(temp.path());
    fs::write(temp.path().join("data/leftover"), b"not in this transfer").unwrap();
    let error = write_metadata(temp.path(), &source_manifest(), None).unwrap_err();
    assert!(error.to_string().contains("unlisted entry"), "{error}");
    assert!(!temp.path().join("manifest.json").exists());
}

#[test]
fn verify_compares_catalog_identity_to_source() {
    let temp = tempfile::tempdir().unwrap();
    create_files(temp.path());
    let mut catalog = write_metadata(temp.path(), &source_manifest(), None).unwrap();
    catalog.project = "P99999".into();
    fs::write(
        temp.path().join("manifest.json"),
        serde_json::to_vec(&catalog).unwrap(),
    )
    .unwrap();
    let error = verify(temp.path()).unwrap_err();
    assert!(error.to_string().contains("identity differs"), "{error}");
}
