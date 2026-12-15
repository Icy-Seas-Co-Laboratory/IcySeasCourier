//! Registry-backed upload orchestration shared by headless Courier clients.

use std::{
    collections::{HashMap, HashSet},
    fs, io,
    path::Path,
    sync::atomic::{AtomicU64, Ordering},
    time::UNIX_EPOCH,
};

use courier_core::{
    CourierError, FileRecord, FileStatus, HashAlgorithm, InventoryOptions, RetryPolicy, Transfer,
    TransferStatus, TransferStore, TransportMemberRecord, TransportObjectKind,
    TransportObjectRecord, inventory_transfer,
};
use courier_pack::{PackError, PackOptions, encode_pack, plan_packs};
use courier_transfer::{
    MultipartLimits, PartUploadEvent, PlanError, StoreError, UploadError, UploadObserver,
    complete_uploaded_file, plan_parts, upload_missing_parts_observed,
};
use reqwest::StatusCode;
use serde::Serialize;
use tempfile::NamedTempFile;
use uuid::Uuid;

use crate::{
    ManifestSnapshotContext, ManifestTransportPlan, RegistryClient, RegistryError,
    RegistryMultipartStore, RegistryObjectBinding, RegistryTransferStatus,
};

#[derive(Debug, thiserror::Error)]
pub enum TransferEngineError {
    #[error(transparent)]
    Local(#[from] CourierError),
    #[error(transparent)]
    Registry(#[from] RegistryError),
    #[error(transparent)]
    Upload(#[from] UploadError),
    #[error(transparent)]
    Plan(#[from] PlanError),
    #[error(transparent)]
    Storage(#[from] StoreError),
    #[error(transparent)]
    Pack(#[from] PackError),
    #[error(transparent)]
    Io(#[from] io::Error),
    #[error("{0}")]
    Invalid(String),
}

impl TransferEngineError {
    /// Stable categories for the SDK and other applications.
    pub fn kind(&self) -> &'static str {
        match self {
            Self::Local(CourierError::TransferNotFound(_)) => "not_found",
            Self::Local(CourierError::SourceModified(_))
            | Self::Upload(UploadError::Local(CourierError::SourceModified(_)))
            | Self::Pack(PackError::Courier(CourierError::SourceModified(_)))
            | Self::Pack(PackError::SizeChanged(_)) => "source_changed",
            Self::Registry(RegistryError::Rejected { status, .. })
                if matches!(*status, StatusCode::FORBIDDEN | StatusCode::UNAUTHORIZED) =>
            {
                "authorization"
            }
            Self::Registry(RegistryError::Rejected { status, .. })
                if *status == StatusCode::NOT_FOUND =>
            {
                "not_found"
            }
            Self::Registry(RegistryError::Rejected { status, .. })
                if *status == StatusCode::CONFLICT =>
            {
                "conflict"
            }
            Self::Storage(StoreError::AuthorizationExpired)
            | Self::Upload(UploadError::Remote(StoreError::AuthorizationExpired)) => {
                "authorization"
            }
            Self::Registry(_) => "registry",
            Self::Upload(_) | Self::Storage(_) => "upload",
            Self::Local(CourierError::InvalidTransition { .. }) | Self::Invalid(_) => "state",
            Self::Local(CourierError::InvalidSource(_)) | Self::Plan(_) => "invalid_request",
            Self::Local(_) | Self::Io(_) | Self::Pack(_) => "io",
        }
    }
}

#[derive(Debug, Clone, Serialize, PartialEq, Eq)]
pub struct UploadStatus {
    pub transfer_id: Uuid,
    pub server_transfer_id: Option<String>,
    pub status: TransferStatus,
    pub confirmed_bytes: u64,
    pub total_bytes: u64,
}

pub fn prepare(
    store: &mut TransferStore,
    source: &Path,
    project: &str,
    algorithm: HashAlgorithm,
) -> Result<Uuid, TransferEngineError> {
    if project.trim().is_empty() {
        return Err(TransferEngineError::Invalid("a project is required".into()));
    }
    let source = source.canonicalize().map_err(|error| CourierError::Io {
        path: source.to_path_buf(),
        source: error,
    })?;
    let transfer = Transfer::draft(source, Some(project.to_owned()));
    store.create_transfer(&transfer)?;
    store.transition(transfer.id, TransferStatus::Inventorying)?;

    let result = (|| -> Result<(), TransferEngineError> {
        let files = inventory_transfer(
            transfer.id,
            &transfer.source_root,
            &InventoryOptions {
                hash_algorithm: algorithm,
                ..InventoryOptions::default()
            },
        )?;
        store.replace_inventory(transfer.id, &files)?;
        let options = PackOptions::default();
        let mut plan = plan_packs(&files, options)?;
        let mut objects = Vec::with_capacity(plan.standalone.len() + plan.packs.len());
        let mut members = Vec::with_capacity(files.len());
        for group in plan.packs {
            if let [file] = group.as_slice() {
                plan.standalone.push(file);
                continue;
            }
            let mut size = PackSize::default();
            encode_pack(&group, &mut size, options.zstd_level)?;
            let object_id = Uuid::new_v4();
            objects.push(TransportObjectRecord {
                id: object_id,
                transfer_id: transfer.id,
                kind: TransportObjectKind::Pack,
                compression: "zstd".into(),
                encoding_version: 2,
                original_bytes: group.iter().map(|file| file.size).sum(),
                transport_bytes: Some(size.0),
                cache_path: None,
            });
            for (member_index, file) in group.iter().enumerate() {
                let member_index = u32::try_from(member_index).map_err(|_| {
                    TransferEngineError::Invalid("pack has too many members".into())
                })?;
                members.push(TransportMemberRecord {
                    file_id: file.id,
                    object_id,
                    member_index,
                });
            }
        }
        for file in plan.standalone {
            objects.push(TransportObjectRecord {
                id: file.id,
                transfer_id: transfer.id,
                kind: TransportObjectKind::File,
                compression: "none".into(),
                encoding_version: 1,
                original_bytes: file.size,
                transport_bytes: Some(file.size),
                cache_path: None,
            });
            members.push(TransportMemberRecord {
                file_id: file.id,
                object_id: file.id,
                member_index: 0,
            });
        }
        store.replace_transport_plan(transfer.id, &objects, &members)?;
        for object in objects {
            let size = object.transport_bytes.unwrap_or(object.original_bytes);
            let parts = plan_parts(object.id, size, MultipartLimits::default())?;
            store.replace_part_plan(object.id, &parts)?;
        }
        Ok(())
    })();

    if let Err(error) = result {
        store.transition(transfer.id, TransferStatus::Failed)?;
        return Err(error);
    }
    store.transition(transfer.id, TransferStatus::Ready)?;
    Ok(transfer.id)
}

pub fn status(
    store: &TransferStore,
    transfer_id: Uuid,
) -> Result<UploadStatus, TransferEngineError> {
    let transfer = load_transfer(store, transfer_id)?;
    Ok(UploadStatus {
        transfer_id,
        server_transfer_id: transfer.server_transfer_id,
        status: transfer.status,
        confirmed_bytes: store.confirmed_logical_bytes(transfer_id)?,
        total_bytes: transfer.original_bytes,
    })
}

pub async fn refresh_status(
    store: &TransferStore,
    client: &RegistryClient,
    transfer_id: Uuid,
) -> Result<UploadStatus, TransferEngineError> {
    let transfer = load_transfer(store, transfer_id)?;
    check_endpoint(store, client, transfer_id)?;
    if matches!(
        transfer.status,
        TransferStatus::Finalizing | TransferStatus::Verifying
    ) && let Some(server_id) = &transfer.server_transfer_id
    {
        let remote = client.transfer_status(server_id).await?;
        reconcile_verification(store, transfer_id, server_id, &remote)?;
    }
    status(store, transfer_id)
}

pub async fn resume(
    store: &TransferStore,
    client: &RegistryClient,
    transfer_id: Uuid,
    stop_after_parts: Option<u64>,
) -> Result<UploadStatus, TransferEngineError> {
    let transfer = load_transfer(store, transfer_id)?;
    check_endpoint(store, client, transfer_id)?;
    match transfer.status {
        TransferStatus::Ready | TransferStatus::Paused | TransferStatus::Interrupted => {
            store.transition(transfer_id, TransferStatus::Uploading)?;
        }
        TransferStatus::Uploading => {}
        TransferStatus::Finalizing | TransferStatus::Verifying => {
            return refresh_status(store, client, transfer_id).await;
        }
        TransferStatus::Complete => return status(store, transfer_id),
        other => {
            return Err(TransferEngineError::Invalid(format!(
                "cannot upload a transfer in state {other}"
            )));
        }
    }

    let budget = PartBudget {
        limit: stop_after_parts,
        confirmed: AtomicU64::new(0),
    };
    match upload(store, client, &transfer, &budget).await {
        Ok(()) => {}
        Err(TransferEngineError::Upload(UploadError::Paused)) => {
            store.transition(transfer_id, TransferStatus::Paused)?;
        }
        Err(error) => {
            if load_transfer(store, transfer_id)?.status == TransferStatus::Uploading {
                store.transition(transfer_id, TransferStatus::Interrupted)?;
            }
            return Err(error);
        }
    }
    status(store, transfer_id)
}

struct PartBudget {
    limit: Option<u64>,
    confirmed: AtomicU64,
}

impl UploadObserver for PartBudget {
    fn should_pause(&self) -> bool {
        self.limit
            .is_some_and(|limit| self.confirmed.load(Ordering::Relaxed) >= limit)
    }

    fn part_confirmed(&self, _: PartUploadEvent) {
        self.confirmed.fetch_add(1, Ordering::Relaxed);
    }
}

fn load_transfer(store: &TransferStore, id: Uuid) -> Result<Transfer, TransferEngineError> {
    Ok(store
        .get_transfer(id)?
        .ok_or_else(|| CourierError::TransferNotFound(id.to_string()))?)
}

fn check_endpoint(
    store: &TransferStore,
    client: &RegistryClient,
    transfer_id: Uuid,
) -> Result<(), TransferEngineError> {
    if store
        .transfer_registry(transfer_id)?
        .is_some_and(|registry| registry.trim_end_matches('/') != client.base_url)
    {
        return Err(TransferEngineError::Invalid(
            "the transfer is bound to a different Registry endpoint".into(),
        ));
    }
    Ok(())
}

fn verification_status(remote_status: &str) -> Option<TransferStatus> {
    match remote_status {
        "verifying" => Some(TransferStatus::Verifying),
        "complete" => Some(TransferStatus::Complete),
        "failed" => Some(TransferStatus::Failed),
        _ => None,
    }
}

fn reconcile_verification(
    store: &TransferStore,
    id: Uuid,
    server_id: &str,
    remote: &RegistryTransferStatus,
) -> Result<(), TransferEngineError> {
    if remote.transfer_id != server_id {
        return Err(TransferEngineError::Invalid(
            "Registry returned status for a different transfer".into(),
        ));
    }
    if let Some(status) = verification_status(&remote.status) {
        store.reconcile_registry_status(id, status)?;
    }
    Ok(())
}

/// Remote registration and immutable manifest binding shared by upload adapters.
pub enum PreparedRegistryUpload {
    AlreadyFinalized(RegistryTransferStatus),
    Multipart {
        server_transfer_id: String,
        remote: RegistryMultipartStore,
        completed_objects: HashSet<Uuid>,
    },
}

/// Persist the server transfer identity, exact manifest snapshot, and storage
/// bindings before the upload executor sends any bytes.
pub async fn prepare_registry_transfer(
    store: &TransferStore,
    client: &RegistryClient,
    transfer: &Transfer,
    files: &[FileRecord],
    transport: ManifestTransportPlan<'_>,
) -> Result<PreparedRegistryUpload, TransferEngineError> {
    check_endpoint(store, client, transfer.id)?;
    if transfer.manifest_version != 3 {
        return Err(TransferEngineError::Invalid(
            "upload requires a v3 manifest".into(),
        ));
    }
    let project = transfer
        .project_id
        .as_deref()
        .ok_or_else(|| TransferEngineError::Invalid("transfer has no Registry project".into()))?;
    let name = transfer
        .source_root
        .file_name()
        .and_then(|value| value.to_str())
        .unwrap_or("dataset");
    let objects = transport.objects;
    let server_id = if let Some(id) = &transfer.server_transfer_id {
        id.clone()
    } else {
        let algorithm = match files.first() {
            Some(file) => file.hash_algorithm,
            None => client.system_config().await?.hash_algorithm,
        };
        let registered = client
            .register_transfer(transfer, project, name, algorithm)
            .await?;
        store.bind_registry_transfer(transfer.id, &registered.public_id)?;
        registered.public_id
    };
    let remote_status = client.transfer_status(&server_id).await?;
    if remote_status.transfer_id != server_id {
        return Err(TransferEngineError::Invalid(
            "Registry returned status for a different transfer".into(),
        ));
    }
    if remote_status.status == "finalizing" || verification_status(&remote_status.status).is_some()
    {
        return Ok(PreparedRegistryUpload::AlreadyFinalized(remote_status));
    }
    let snapshot = match store.manifest_snapshot(transfer.id)? {
        Some(snapshot) => snapshot,
        None => {
            let version = match remote_status.courier_version.as_deref() {
                Some(version) => version,
                None if remote_status.manifest_sha256.is_none() => env!("CARGO_PKG_VERSION"),
                None => {
                    return Err(TransferEngineError::Invalid(
                        "Registry does not report the transfer's original Courier version".into(),
                    ));
                }
            };
            let project_code = client.manifest_project_code(project).await?;
            let candidate = client.build_manifest_snapshot(
                transfer,
                files,
                transport,
                ManifestSnapshotContext {
                    server_transfer_id: &server_id,
                    project_code: &project_code,
                    source_name: name,
                    courier_version: version,
                },
            )?;
            store.ensure_manifest_snapshot(transfer.id, &candidate)?
        }
    };
    let receipt = client.submit_manifest(&server_id, &snapshot).await?;
    if receipt.transfer_id != server_id {
        return Err(TransferEngineError::Invalid(
            "Registry returned a manifest receipt for a different transfer".into(),
        ));
    }
    let registered = receipt
        .transport_objects
        .iter()
        .map(|object| (object.id, object))
        .collect::<HashMap<_, _>>();
    let mut bindings = Vec::with_capacity(objects.len());
    if objects.len() != registered.len() || objects.len() != receipt.transport_objects.len() {
        return Err(TransferEngineError::Invalid(
            "Registry returned a different transport plan".into(),
        ));
    }
    let mut completed_objects = HashSet::new();
    for local in objects {
        let object = registered.get(&local.id).ok_or_else(|| {
            TransferEngineError::Invalid(format!("Registry omitted transport object {}", local.id))
        })?;
        store.bind_registry_object(local.id, object.id, &object.object_key)?;
        if matches!(object.status.as_str(), "uploaded" | "verified") {
            completed_objects.insert(local.id);
        }
        bindings.push(RegistryObjectBinding {
            server_object_id: object.id,
            object_key: object.object_key.clone(),
        });
    }
    Ok(PreparedRegistryUpload::Multipart {
        remote: RegistryMultipartStore::new(client.clone(), &server_id, bindings),
        server_transfer_id: server_id,
        completed_objects,
    })
}

async fn upload(
    store: &TransferStore,
    client: &RegistryClient,
    transfer: &Transfer,
    budget: &PartBudget,
) -> Result<(), TransferEngineError> {
    if budget.should_pause() {
        return Err(UploadError::Paused.into());
    }
    let files = store.files_for_transfer(transfer.id)?;
    let objects = store.transport_objects(transfer.id)?;
    let members = store.transport_members(transfer.id)?;
    if members.len() != files.len() || (objects.is_empty() && !files.is_empty()) {
        return Err(TransferEngineError::Invalid(
            "transfer has no complete transport plan".into(),
        ));
    }

    let prepared = prepare_registry_transfer(
        store,
        client,
        transfer,
        &files,
        ManifestTransportPlan {
            objects: &objects,
            members: &members,
        },
    )
    .await?;
    let (server_id, remote, completed_objects) = match prepared {
        PreparedRegistryUpload::AlreadyFinalized(remote_status) => {
            // Recover a process loss after finalization but before updating SQLite.
            store.transition(transfer.id, TransferStatus::Finalizing)?;
            return reconcile_verification(
                store,
                transfer.id,
                &remote_status.transfer_id,
                &remote_status,
            );
        }
        PreparedRegistryUpload::Multipart {
            server_transfer_id,
            remote,
            completed_objects,
        } => (server_transfer_id, remote, completed_objects),
    };
    let files_by_id = files
        .iter()
        .map(|file| (file.id, file))
        .collect::<HashMap<_, _>>();
    let mut by_object = HashMap::<Uuid, Vec<&TransportMemberRecord>>::new();
    for member in &members {
        by_object.entry(member.object_id).or_default().push(member);
    }
    let retry = RetryPolicy::default();
    for object in &objects {
        let mut object_members = by_object.remove(&object.id).ok_or_else(|| {
            TransferEngineError::Invalid(format!("object {} has no manifest members", object.id))
        })?;
        object_members.sort_by_key(|member| member.member_index);
        let member_files = object_members
            .iter()
            .map(|member| {
                files_by_id.get(&member.file_id).copied().ok_or_else(|| {
                    TransferEngineError::Invalid(format!(
                        "missing manifest file {}",
                        member.file_id
                    ))
                })
            })
            .collect::<Result<Vec<_>, _>>()?;
        if completed_objects.contains(&object.id) {
            for file in member_files {
                store.mark_file_uploaded(file.id)?;
            }
            continue;
        }
        if budget.should_pause() {
            return Err(UploadError::Paused.into());
        }
        let (source, _temp) = match object.kind {
            TransportObjectKind::File => match member_files.as_slice() {
                [file] if file.id == object.id => ((*file).clone(), None),
                _ => {
                    return Err(TransferEngineError::Invalid(format!(
                        "standalone object {} has invalid manifest membership",
                        object.id
                    )));
                }
            },
            TransportObjectKind::Pack => pack_source(object, &member_files)?,
        };
        upload_missing_parts_observed(store, &remote, &source, &retry, budget).await?;
        if budget.should_pause() {
            return Err(UploadError::Paused.into());
        }
        complete_uploaded_file(store, &remote, &source, &retry).await?;
        for file in member_files {
            store.mark_file_uploaded(file.id)?;
        }
    }
    if !by_object.is_empty() {
        return Err(TransferEngineError::Invalid(
            "manifest references a missing transport object".into(),
        ));
    }
    let finalized = client.finalize_transfer(&server_id).await?;
    if finalized.public_id != server_id {
        return Err(TransferEngineError::Invalid(
            "Registry finalized a different transfer".into(),
        ));
    }
    store.transition(transfer.id, TransferStatus::Finalizing)?;
    if let Some(verified) = verification_status(&finalized.status) {
        store.reconcile_registry_status(transfer.id, verified)?;
    }
    Ok(())
}

#[derive(Default)]
struct PackSize(u64);

impl io::Write for PackSize {
    fn write(&mut self, buffer: &[u8]) -> io::Result<usize> {
        self.0 = self
            .0
            .checked_add(buffer.len() as u64)
            .ok_or_else(|| io::Error::other("transport pack size overflow"))?;
        Ok(buffer.len())
    }

    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

fn pack_source(
    object: &TransportObjectRecord,
    members: &[&FileRecord],
) -> Result<(FileRecord, Option<NamedTempFile>), TransferEngineError> {
    let expected_size = object.transport_bytes.ok_or_else(|| {
        TransferEngineError::Invalid("transport pack has no immutable size".into())
    })?;
    let (path, temporary) = match object.cache_path.as_deref() {
        Some(path) if path.is_file() => (path.to_path_buf(), None),
        _ => {
            let mut staged = NamedTempFile::new()?;
            encode_pack(
                members,
                BoundedPackWriter {
                    file: staged.as_file_mut(),
                    remaining: expected_size,
                },
                PackOptions::default().zstd_level,
            )?;
            (staged.path().to_path_buf(), Some(staged))
        }
    };
    let metadata = fs::metadata(&path)?;
    if expected_size != metadata.len() {
        return Err(TransferEngineError::Invalid(format!(
            "transport pack {} differs from the immutable upload plan",
            object.id
        )));
    }
    let elapsed = metadata
        .modified()?
        .duration_since(UNIX_EPOCH)
        .map_err(|_| CourierError::InvalidSystemTime)?;
    let mtime_ns =
        i64::try_from(elapsed.as_nanos()).map_err(|_| CourierError::InvalidSystemTime)?;
    Ok((
        FileRecord {
            id: object.id,
            transfer_id: object.transfer_id,
            relative_path: format!("Courier pack {}", object.id).into(),
            absolute_path: path,
            size: metadata.len(),
            mtime_ns,
            hash_algorithm: HashAlgorithm::Sha256,
            sha256: String::new(),
            status: FileStatus::Ready,
            bytes_completed: 0,
        },
        temporary,
    ))
}

struct BoundedPackWriter<'a> {
    file: &'a mut fs::File,
    remaining: u64,
}

impl io::Write for BoundedPackWriter<'_> {
    fn write(&mut self, buffer: &[u8]) -> io::Result<usize> {
        if buffer.len() as u64 > self.remaining {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "reproduced transport pack exceeds its immutable size",
            ));
        }
        let written = self.file.write(buffer)?;
        self.remaining -= written as u64;
        Ok(written)
    }

    fn flush(&mut self) -> io::Result<()> {
        self.file.flush()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn multipart_progress_survives_reopening_headless_state() {
        let temp = tempfile::tempdir().unwrap();
        let source = temp.path().join("source.dat");
        let database = temp.path().join("state.sqlite");
        let part_bytes = MultipartLimits::default().target_part_size;
        fs::File::create(&source)
            .unwrap()
            .set_len(part_bytes + 7)
            .unwrap();
        let mut store = TransferStore::open(&database).unwrap();
        let id = prepare(&mut store, &source, "P12345", HashAlgorithm::Sha256).unwrap();
        assert_eq!(status(&store, id).unwrap().status, TransferStatus::Ready);
        let object = store.transport_objects(id).unwrap().pop().unwrap();
        assert_eq!(store.parts_for_file(object.id).unwrap().len(), 2);
        store
            .confirm_part(object.id, 1, "accepted", None, part_bytes)
            .unwrap();
        drop(store);

        let store = TransferStore::open(&database).unwrap();
        let client = RegistryClient::unauthenticated("http://127.0.0.1");
        let paused = resume(&store, &client, id, Some(0)).await.unwrap();
        assert_eq!(paused.status, TransferStatus::Paused);
        assert_eq!(paused.confirmed_bytes, part_bytes);
        assert_eq!(paused.total_bytes, part_bytes + 7);
        assert!(paused.server_transfer_id.is_none());
    }

    #[tokio::test]
    async fn mismatched_registry_is_rejected_before_starting_the_upload() {
        let temp = tempfile::tempdir().unwrap();
        let source = temp.path().join("source.dat");
        fs::write(&source, b"test").unwrap();
        let mut store = TransferStore::open_in_memory().unwrap();
        let id = prepare(&mut store, &source, "P12345", HashAlgorithm::Sha256).unwrap();
        store
            .bind_transfer_registry_session(id, "https://first.example", "local-session")
            .unwrap();
        let client = RegistryClient::unauthenticated("https://second.example");
        let error = resume(&store, &client, id, None).await.unwrap_err();
        assert_eq!(error.kind(), "state");
        assert_eq!(status(&store, id).unwrap().status, TransferStatus::Ready);
    }

    #[test]
    fn uncached_pack_is_regenerated_within_its_persisted_size() {
        let temp = tempfile::tempdir().unwrap();
        let transfer_id = Uuid::new_v4();
        fs::write(temp.path().join("one.txt"), b"hello").unwrap();
        fs::write(temp.path().join("two.txt"), b"world").unwrap();
        let files =
            inventory_transfer(transfer_id, temp.path(), &InventoryOptions::default()).unwrap();
        let members = files.iter().collect::<Vec<_>>();
        let mut original = Vec::new();
        encode_pack(&members, &mut original, PackOptions::default().zstd_level).unwrap();
        let mut object = TransportObjectRecord {
            id: Uuid::new_v4(),
            transfer_id,
            kind: TransportObjectKind::Pack,
            compression: "zstd".into(),
            encoding_version: 2,
            original_bytes: files.iter().map(|file| file.size).sum(),
            transport_bytes: Some(original.len() as u64),
            cache_path: None,
        };

        let (file, guard) = pack_source(&object, &members).unwrap();
        assert_eq!(fs::read(file.absolute_path).unwrap(), original);
        assert!(guard.is_some());
        object.transport_bytes = Some(original.len() as u64 - 1);
        assert!(pack_source(&object, &members).is_err());
    }

    #[test]
    fn preparation_plans_packed_and_standalone_objects() {
        let temp = tempfile::tempdir().unwrap();
        fs::write(temp.path().join("a.txt"), b"ice").unwrap();
        fs::write(temp.path().join("b.txt"), b"sea").unwrap();
        fs::File::create(temp.path().join("large.dat"))
            .unwrap()
            .set_len(PackOptions::default().maximum_member_size + 1)
            .unwrap();
        let mut store = TransferStore::open_in_memory().unwrap();
        let id = prepare(&mut store, temp.path(), "P12345", HashAlgorithm::Sha256).unwrap();
        let objects = store.transport_objects(id).unwrap();
        assert_eq!(objects.len(), 2);
        let pack = objects
            .iter()
            .find(|object| object.kind == TransportObjectKind::Pack)
            .unwrap();
        let members = store.transport_members(id).unwrap();
        let files = store.files_for_transfer(id).unwrap();
        let mut packed_members = members
            .iter()
            .filter(|member| member.object_id == pack.id)
            .collect::<Vec<_>>();
        packed_members.sort_by_key(|member| member.member_index);
        assert_eq!(packed_members.len(), 2);
        let packed_files = packed_members
            .iter()
            .map(|member| files.iter().find(|file| file.id == member.file_id).unwrap())
            .collect::<Vec<_>>();
        let (source, _guard) = pack_source(pack, &packed_files).unwrap();
        assert_eq!(Some(source.size), pack.transport_bytes);
        assert_eq!(pack.original_bytes, 6);
    }
}
