use std::{
    env, fs,
    path::{Path, PathBuf},
    sync::{Arc, atomic::AtomicBool},
};

use anyhow::{Context, Result, ensure};
use courier_registry::{RegistryClient, RegistryDownloadPlan, RegistryInvitationPurpose};
use courier_transfer::restore::{
    Manifest, existing_portable_dataset, finish_portable_stage, publish_directory,
    publish_portable_directory, restore_local_transport, restore_object,
};
use tempfile::TempDir;

async fn restore(
    client: &RegistryClient,
    plan: &RegistryDownloadPlan,
    partial: &Path,
    cache: &Path,
) -> Result<()> {
    let manifest: Manifest = serde_json::from_value(plan.manifest.clone())?;
    ensure!(
        manifest.files.len() as u64 == plan.dataset.file_count,
        "manifest file count differs from verified dataset"
    );
    let mut by_object = manifest.files_by_object()?;
    for (index, object) in plan.objects.iter().enumerate() {
        let files = by_object
            .remove(&object.object_id)
            .with_context(|| format!("manifest does not reference object {}", object.object_id))?;
        eprintln!(
            "Retrieving object {} of {} ({} files)",
            index + 1,
            plan.objects.len(),
            files.len()
        );
        let authorized = client
            .authorize_download_object(&plan.dataset.transfer_id, object.object_id)
            .await?;
        let url = authorized
            .url
            .context("Registry omitted authorized object URL")?;
        let cache_path = cache.join(object.object_id.to_string());
        let received = client
            .download_object_resumable(
                &url,
                &cache_path,
                object.transport_bytes,
                Arc::new(AtomicBool::new(false)),
                |_| {},
            )
            .await?;
        if let Some(expected) = object.transport_bytes {
            ensure!(
                received == expected,
                "downloaded object has unexpected size"
            );
        }
        restore_object(&object.kind, &cache_path, partial, &files, |_| {})?;
        fs::remove_file(cache_path)?;
    }
    ensure!(
        by_object.is_empty(),
        "download plan omitted manifest objects"
    );
    Ok(())
}

fn destination_parent(destination: &Path, portable: bool) -> Result<&Path> {
    ensure!(
        portable || !destination.exists(),
        "destination already exists: {}",
        destination.display()
    );
    ensure!(
        destination.file_name().is_some(),
        "destination must name a new directory"
    );
    let parent = destination
        .parent()
        .filter(|path| !path.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    ensure!(
        parent.is_dir(),
        "destination parent does not exist: {}",
        parent.display()
    );
    Ok(parent)
}

fn restore_root(staging: &Path, portable: bool) -> Result<PathBuf> {
    if portable {
        let data = staging.join("data");
        fs::create_dir(&data)?;
        Ok(data)
    } else {
        Ok(staging.to_path_buf())
    }
}

pub fn restore_local(
    transport: &Path,
    destination: &Path,
    portable: bool,
    json: bool,
) -> Result<()> {
    destination_parent(destination, portable)?;
    let file_count = restore_local_transport(transport, destination, portable)?;
    if json {
        println!(
            "{}",
            serde_json::json!({"destination": destination.display().to_string(), "file_count": file_count, "verified": true})
        );
    } else {
        println!(
            "Restored and verified {} files to {}",
            file_count,
            destination.display()
        );
    }
    Ok(())
}

pub async fn run(
    registry: &str,
    transfer: &str,
    destination: &Path,
    portable: bool,
    json: bool,
) -> Result<()> {
    let url = url::Url::parse(registry).context("invalid Registry URL")?;
    ensure!(
        url.scheme() == "https"
            || (url.scheme() == "http"
                && matches!(url.host_str(), Some("localhost" | "127.0.0.1" | "[::1]"))),
        "Registry URL must use HTTPS except on loopback"
    );
    ensure!(
        url.username().is_empty()
            && url.password().is_none()
            && url.query().is_none()
            && url.fragment().is_none(),
        "Registry URL must not contain credentials, a query, or a fragment"
    );
    let parent = destination_parent(destination, portable)?;
    let invitation = env::var("COURIER_DOWNLOAD_INVITATION")
        .context("set COURIER_DOWNLOAD_INVITATION to a read-only download invitation")?;
    let anonymous = RegistryClient::unauthenticated(registry);
    let session = anonymous
        .exchange_invitation(invitation.trim(), "courier-cli-retrieve")
        .await?;
    ensure!(
        session.purpose == RegistryInvitationPurpose::Download,
        "the invitation does not grant read-only download access"
    );
    let client = RegistryClient::renewable(
        registry,
        session.access_token,
        session.refresh_token,
        Arc::new(|_| Ok(())),
    );
    let plan = client.download_plan(transfer).await?;
    ensure!(
        plan.dataset.transfer_id == transfer,
        "Registry returned a different transfer"
    );
    let registry_digest = plan.manifest_sha256.as_deref();
    if !portable
        || existing_portable_dataset(destination, &plan.manifest, registry_digest)?.is_none()
    {
        let staging = TempDir::new_in(parent)?;
        let cache = TempDir::new_in(parent)?;
        let data = restore_root(staging.path(), portable)?;
        restore(&client, &plan, &data, cache.path()).await?;
        if portable {
            finish_portable_stage(staging.path(), &plan.manifest, registry_digest)?;
            publish_portable_directory(
                staging.path(),
                destination,
                &plan.manifest,
                registry_digest,
            )?;
        } else {
            publish_directory(staging.path(), destination)?;
        }
    }
    if json {
        println!(
            "{}",
            serde_json::json!({
                "transfer_id": plan.dataset.transfer_id,
                "destination": destination.display().to_string(),
                "file_count": plan.dataset.file_count,
                "verified": true,
            })
        );
    } else {
        println!(
            "Restored and verified {} files to {}",
            plan.dataset.file_count,
            destination.display()
        );
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use chrono::Utc;
    use courier_core::{InventoryOptions, inventory_transfer};
    use courier_pack::encode_pack;
    use courier_transfer::restore::{Digest, ManifestFile, Transport, safe_path};
    use uuid::Uuid;

    #[test]
    fn manifest_paths_reject_traversal_and_duplicates() {
        let root = Path::new("/tmp/dataset");
        for path in [
            "",
            "../escape",
            "/absolute",
            "a/../b",
            "a\\b",
            "a//b",
            "a/./b",
        ] {
            assert!(safe_path(root, path).is_err(), "{path}");
        }
        assert!(safe_path(root, "folder/file.bin").is_ok());
    }

    #[test]
    fn restores_pack_and_rejects_changed_logical_bytes() {
        let root = tempfile::tempdir().unwrap();
        let source = root.path().join("source");
        let destination = root.path().join("destination");
        fs::create_dir_all(source.join("nested")).unwrap();
        fs::create_dir(&destination).unwrap();
        fs::write(source.join("nested/a.txt"), b"original").unwrap();
        let files =
            inventory_transfer(Uuid::new_v4(), &source, &InventoryOptions::default()).unwrap();
        let mut pack = Vec::new();
        encode_pack(&files.iter().collect::<Vec<_>>(), &mut pack, 3).unwrap();
        let cache = root.path().join("pack.zst");
        fs::write(&cache, pack).unwrap();
        let file = ManifestFile {
            path: "nested/a.txt".into(),
            size: files[0].size,
            mtime: Utc::now(),
            digest: Digest {
                algorithm: files[0].hash_algorithm,
                value: files[0].sha256.clone(),
            },
            transport: Transport {
                object_id: Uuid::new_v4(),
                member_index: 0,
            },
        };
        restore_object("pack", &cache, &destination, &[&file], |_| {}).unwrap();
        assert_eq!(
            fs::read(destination.join("nested/a.txt")).unwrap(),
            b"original"
        );
        fs::remove_file(destination.join("nested/a.txt")).unwrap();
        let changed = ManifestFile {
            digest: Digest {
                algorithm: file.digest.algorithm,
                value: "0".repeat(64),
            },
            ..file
        };
        assert!(restore_object("pack", &cache, &destination, &[&changed], |_| {}).is_err());
    }

    #[test]
    fn local_restore_verifies_and_publishes_only_valid_data() {
        let root = tempfile::tempdir().unwrap();
        let source = root.path().join("source");
        let transport = root.path().join("transport");
        let destination = root.path().join("restored");
        fs::create_dir(&source).unwrap();
        fs::create_dir(&transport).unwrap();
        fs::write(source.join("file.txt"), b"original").unwrap();
        let files =
            inventory_transfer(Uuid::new_v4(), &source, &InventoryOptions::default()).unwrap();
        let id = Uuid::new_v4();
        let payload = transport.join(format!("{id}.payload"));
        fs::write(&payload, b"changed").unwrap();
        let manifest = serde_json::json!({"files": [{
            "path": "file.txt", "size": files[0].size, "mtime": Utc::now(),
            "digest": {"algorithm": files[0].hash_algorithm, "value": files[0].sha256},
            "transport": {"object_id": id, "member_index": 0}
        }]});
        fs::write(
            transport.join("manifest.json"),
            serde_json::to_vec(&manifest).unwrap(),
        )
        .unwrap();
        assert!(restore_local(&transport, &destination, false, false).is_err());
        assert!(!destination.exists());
        fs::write(payload, b"original").unwrap();
        restore_local(&transport, &destination, false, false).unwrap();
        assert_eq!(fs::read(destination.join("file.txt")).unwrap(), b"original");
        assert!(restore_local(&transport, &destination, false, false).is_err());
    }

    #[test]
    fn portable_restore_verifies_mixed_objects_and_reuses_a_matching_destination() {
        let root = tempfile::tempdir().unwrap();
        let source = root.path().join("source");
        let transport = root.path().join("transport");
        let destination = root.path().join("portable");
        fs::create_dir_all(source.join("nested")).unwrap();
        fs::create_dir(&transport).unwrap();
        fs::write(source.join("nested/packed.txt"), b"packed").unwrap();
        fs::write(source.join("standalone.txt"), b"standalone").unwrap();
        let files =
            inventory_transfer(Uuid::new_v4(), &source, &InventoryOptions::default()).unwrap();
        let packed = files
            .iter()
            .find(|file| file.relative_path.starts_with("nested"))
            .unwrap();
        let standalone = files
            .iter()
            .find(|file| file.relative_path == Path::new("standalone.txt"))
            .unwrap();
        let pack_id = Uuid::new_v4();
        let payload_id = Uuid::new_v4();
        let pack_path = transport.join(format!("{pack_id}.iscpack.zst"));
        let payload_path = transport.join(format!("{payload_id}.payload"));
        encode_pack(&[packed], fs::File::create(&pack_path).unwrap(), 3).unwrap();
        fs::copy(&standalone.absolute_path, &payload_path).unwrap();

        let entry = |file: &courier_core::FileRecord, id| {
            serde_json::json!({
                "path": file.relative_path,
                "size": file.size,
                "mtime": Utc::now(),
                "digest": {"algorithm": file.hash_algorithm, "value": file.sha256},
                "transport": {"object_id": id, "member_index": 0}
            })
        };
        let mut manifest = serde_json::json!({
            "schema": "icy-seas-transfer-manifest",
            "version": 3,
            "project": "P26014",
            "transfer_id": "ISC-TR-MIXED",
            "source": {"name": "source"},
            "files": [entry(packed, pack_id), entry(standalone, payload_id)]
        });
        let source_manifest = transport.join("manifest.json");
        fs::write(&source_manifest, serde_json::to_vec(&manifest).unwrap()).unwrap();

        restore_local(&transport, &destination, true, false).unwrap();
        let verified = courier_core::dataset::verify(&destination).unwrap();
        assert_eq!(verified.file_count, 2);
        assert_eq!(
            fs::read(destination.join("data/nested/packed.txt")).unwrap(),
            b"packed"
        );
        assert_eq!(
            fs::read(destination.join("data/standalone.txt")).unwrap(),
            b"standalone"
        );

        fs::remove_file(pack_path).unwrap();
        fs::remove_file(payload_path).unwrap();
        restore_local(&transport, &destination, true, false).unwrap();

        manifest["transfer_id"] = serde_json::json!("ISC-TR-OTHER");
        fs::write(source_manifest, serde_json::to_vec(&manifest).unwrap()).unwrap();
        assert!(restore_local(&transport, &destination, true, false).is_err());
        assert_eq!(
            courier_core::dataset::verify(&destination).unwrap(),
            verified
        );
    }
}
