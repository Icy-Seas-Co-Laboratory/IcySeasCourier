use std::{
    env, fs,
    io::Read,
    process::Command,
    time::{Duration, Instant},
};

use courier_core::{
    InventoryOptions, RetryPolicy, Transfer, TransferStore, TransportMemberRecord,
    TransportObjectKind, TransportObjectRecord, dataset, inventory_transfer,
};
use courier_pack::encode_pack;
use courier_registry::{
    ManifestSnapshotContext, ManifestTransportPlan, RegistryClient, RegistryMultipartStore,
    RegistryObjectBinding,
};
use courier_transfer::{
    MultipartLimits, MultipartStore, complete_uploaded_file, plan_parts, upload_missing_parts,
};

const PART_BYTES: u64 = 5 * 1024 * 1024;

#[tokio::test]
#[ignore = "requires a development Registry, ingest worker, SeaweedFS, and two test invitations"]
async fn interrupted_upload_is_verified_and_restored_to_a_portable_folder() -> anyhow::Result<()> {
    let registry =
        env::var("COURIER_REGISTRY_URL").unwrap_or_else(|_| "http://127.0.0.1:8020".into());
    let upload_invitation = env::var("COURIER_TEST_INVITATION")?;
    let download_invitation = env::var("COURIER_TEST_DOWNLOAD_INVITATION")?;
    let session = RegistryClient::unauthenticated(&registry)
        .exchange_invitation(&upload_invitation, "courier-portable-e2e")
        .await?;
    let project = &session.projects[0].project_code;
    let client = RegistryClient::authenticated(&registry, session.access_token);
    let hash_algorithm = client.system_config().await?.hash_algorithm;
    let options = InventoryOptions {
        hash_algorithm,
        ..InventoryOptions::default()
    };

    let directory = tempfile::tempdir()?;
    let source = directory.path().join("source");
    let pack_directory = directory.path().join("pack");
    fs::create_dir_all(source.join("casts"))?;
    fs::create_dir(&pack_directory)?;
    fs::write(
        source.join("casts/cast.csv"),
        b"temperature,salinity\n-1.2,31.4\n",
    )?;
    fs::File::create(source.join("empty.txt"))?;
    fs::File::create(source.join("image.bin"))?.set_len(11 * 1024 * 1024)?;

    let state_path = directory.path().join("courier.sqlite");
    let mut store = TransferStore::open(&state_path)?;
    let transfer = Transfer::draft(source, Some(project.clone()));
    store.create_transfer(&transfer)?;
    let files = inventory_transfer(transfer.id, &transfer.source_root, &options)?;
    store.replace_inventory(transfer.id, &files)?;
    let standalone = files
        .iter()
        .find(|file| file.relative_path == std::path::Path::new("image.bin"))
        .unwrap();
    let pack_members: Vec<_> = files
        .iter()
        .filter(|file| file.id != standalone.id)
        .collect();
    let pack_path = pack_directory.join("payload.pack");
    encode_pack(&pack_members, fs::File::create(&pack_path)?, 3)?;
    let pack = inventory_transfer(transfer.id, &pack_directory, &options)?
        .pop()
        .unwrap();

    let objects = [
        TransportObjectRecord {
            id: standalone.id,
            transfer_id: transfer.id,
            kind: TransportObjectKind::File,
            compression: "none".into(),
            encoding_version: 1,
            original_bytes: standalone.size,
            transport_bytes: Some(standalone.size),
            cache_path: None,
        },
        TransportObjectRecord {
            id: pack.id,
            transfer_id: transfer.id,
            kind: TransportObjectKind::Pack,
            compression: "zstd".into(),
            encoding_version: 2,
            original_bytes: pack_members.iter().map(|file| file.size).sum(),
            transport_bytes: Some(pack.size),
            cache_path: Some(pack_path),
        },
    ];
    let mut members = vec![TransportMemberRecord {
        object_id: standalone.id,
        file_id: standalone.id,
        member_index: 0,
    }];
    members.extend(
        pack_members
            .iter()
            .zip(0..)
            .map(|(file, index)| TransportMemberRecord {
                object_id: pack.id,
                file_id: file.id,
                member_index: index,
            }),
    );
    store.replace_transport_plan(transfer.id, &objects, &members)?;
    let limits = MultipartLimits {
        target_part_size: PART_BYTES,
        ..MultipartLimits::default()
    };
    for file in [standalone, &pack] {
        store.replace_part_plan(file.id, &plan_parts(file.id, file.size, limits)?)?;
    }

    let transfer = store.get_transfer(transfer.id)?.unwrap();
    let source_name = "mixed-portable-fixture";
    let registered = client
        .register_transfer(&transfer, project, source_name, hash_algorithm)
        .await?;
    let version = client
        .transfer_status(&registered.public_id)
        .await?
        .courier_version
        .unwrap();
    let manifest = client.build_manifest_snapshot(
        &transfer,
        &files,
        ManifestTransportPlan {
            objects: &objects,
            members: &members,
        },
        ManifestSnapshotContext {
            server_transfer_id: &registered.public_id,
            project_code: project,
            source_name,
            courier_version: &version,
        },
    )?;
    let confirmed = client
        .submit_manifest(&registered.public_id, &manifest)
        .await?;
    for object in &confirmed.transport_objects {
        store.bind_registry_object(object.id, object.id, &object.object_key)?;
    }
    let remote = RegistryMultipartStore::new(
        client.clone(),
        &registered.public_id,
        confirmed
            .transport_objects
            .iter()
            .map(|object| RegistryObjectBinding {
                server_object_id: object.id,
                object_key: object.object_key.clone(),
            }),
    );

    // Simulate process loss after S3 accepts the first part, before saving its ETag.
    let session = remote
        .begin(&store.object_key(standalone.id)?.unwrap())
        .await?;
    store.set_upload_session(standalone.id, &session.object_key, &session.upload_id)?;
    let mut accepted_bytes = Vec::new();
    fs::File::open(&standalone.absolute_path)?
        .take(PART_BYTES)
        .read_to_end(&mut accepted_bytes)?;
    remote.upload_part(&session, 1, accepted_bytes).await?;
    drop(store);

    let store = TransferStore::open(&state_path)?;
    let retry = RetryPolicy::default();
    let resumed = upload_missing_parts(&store, &remote, standalone, &retry).await?;
    assert_eq!(resumed.parts_already_present, 1);
    assert_eq!(resumed.parts_uploaded, 2);
    complete_uploaded_file(&store, &remote, standalone, &retry).await?;
    upload_missing_parts(&store, &remote, &pack, &retry).await?;
    complete_uploaded_file(&store, &remote, &pack, &retry).await?;

    client.finalize_transfer(&registered.public_id).await?;
    let deadline = Instant::now() + Duration::from_secs(30);
    loop {
        let status = client.transfer_status(&registered.public_id).await?;
        if status.status == "complete" {
            break;
        }
        anyhow::ensure!(status.status != "failed", "Registry verification failed");
        anyhow::ensure!(Instant::now() < deadline, "Registry verification timed out");
        tokio::time::sleep(Duration::from_millis(250)).await;
    }

    let restored = directory.path().join("restored");
    let output = Command::new(env!("CARGO_BIN_EXE_courier"))
        .args([
            "retrieve",
            "--registry",
            &registry,
            "--transfer",
            &registered.public_id,
            "--destination",
        ])
        .arg(&restored)
        .arg("--portable")
        .env("COURIER_DOWNLOAD_INVITATION", download_invitation)
        .output()?;
    anyhow::ensure!(
        output.status.success(),
        "Courier retrieval exited with {}",
        output.status
    );
    let portable = dataset::verify(&restored)?;
    assert_eq!(portable.file_count, 3);
    assert_eq!(portable.source_transfer_id, registered.public_id);
    assert_eq!(
        portable.registry_manifest_sha256.as_deref(),
        Some(confirmed.manifest_sha256.as_str())
    );
    for file in files {
        assert_eq!(
            fs::read(restored.join("data").join(file.relative_path))?,
            fs::read(file.absolute_path)?,
        );
    }
    Ok(())
}
