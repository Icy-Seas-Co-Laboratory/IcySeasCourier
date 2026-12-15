//! Versioned, portable catalogs for materialized Courier datasets.

use std::{
    collections::HashSet,
    fs::{self, File, OpenOptions},
    io::{self, BufRead, BufReader, Write},
    path::{Path, PathBuf},
};

use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};
use thiserror::Error;

use crate::{CourierError, HashAlgorithm, digest_file};

const SCHEMA: &str = "icy-seas-courier-dataset";
const VERSION: u32 = 1;

type Result<T> = std::result::Result<T, DatasetError>;

#[derive(Debug, Error)]
pub enum DatasetError {
    #[error(transparent)]
    Io(#[from] io::Error),
    #[error(transparent)]
    Json(#[from] serde_json::Error),
    #[error(transparent)]
    Digest(#[from] CourierError),
    #[error("invalid dataset: {0}")]
    Invalid(String),
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DatasetManifest {
    pub schema: String,
    pub version: u32,
    pub dataset_id: String,
    pub project: String,
    pub source_name: String,
    pub source_transfer_id: String,
    pub source_manifest_sha256: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub registry_manifest_sha256: Option<String>,
    pub inventory_sha256: String,
    pub file_count: u64,
    pub original_bytes: u64,
}

#[derive(Debug, PartialEq, Eq, Serialize, Deserialize)]
struct FileDigest {
    algorithm: HashAlgorithm,
    value: String,
}

#[derive(Debug, PartialEq, Eq, Serialize, Deserialize)]
struct InventoryEntry {
    // Field order defines the compact JSON Lines v1 representation.
    digest: FileDigest,
    mtime: String,
    path: String,
    size: u64,
}

#[derive(Deserialize)]
struct SourceManifest {
    schema: String,
    version: u32,
    project: String,
    transfer_id: String,
    source: Source,
    files: Vec<InventoryEntry>,
}

#[derive(Deserialize)]
struct Source {
    name: String,
}

#[derive(Serialize, Deserialize)]
struct Receipt {
    schema: String,
    version: u32,
    dataset_id: String,
    source_manifest_sha256: String,
    inventory_sha256: String,
    events_sha256: String,
    verified_at: DateTime<Utc>,
    file_count: u64,
    original_bytes: u64,
}

fn invalid(message: impl Into<String>) -> DatasetError {
    DatasetError::Invalid(message.into())
}

fn valid_sha256(value: &str) -> bool {
    value.len() == 64
        && value
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

fn components(value: &str) -> Result<Vec<&str>> {
    let parts: Vec<_> = value.split('/').collect();
    if value.contains(['\\', '\0', ':'])
        || parts.iter().any(|part| matches!(*part, "" | "." | ".."))
    {
        return Err(invalid(format!("unsafe path {value:?}")));
    }
    Ok(parts)
}

fn regular_file(root: &Path, relative: &str) -> Result<PathBuf> {
    if !fs::symlink_metadata(root)?.is_dir() {
        return Err(invalid(format!("expected directory {}", root.display())));
    }
    let parts = components(relative)?;
    let mut path = root.to_path_buf();
    for (index, part) in parts.iter().enumerate() {
        path.push(part);
        let metadata = fs::symlink_metadata(&path)?;
        let expected_type = if index + 1 == parts.len() {
            metadata.is_file()
        } else {
            metadata.is_dir()
        };
        if !expected_type {
            return Err(invalid(format!("unexpected file type at {relative:?}")));
        }
    }
    Ok(path)
}

fn entry_bytes(record: &InventoryEntry) -> Result<Vec<u8>> {
    let mut bytes = serde_json::to_vec(record)?;
    bytes.push(b'\n');
    Ok(bytes)
}

fn validate_entry(record: &InventoryEntry, previous_path: Option<&str>) -> Result<()> {
    components(&record.path)?;
    if previous_path.is_some_and(|previous| previous >= record.path.as_str()) {
        return Err(invalid(format!(
            "duplicate or unsorted path {:?}",
            record.path
        )));
    }
    if DateTime::parse_from_rfc3339(&record.mtime).is_err() {
        return Err(invalid(format!(
            "invalid modification time for {:?}",
            record.path
        )));
    }
    Ok(())
}

fn verify_entry(root: &Path, record: &InventoryEntry) -> Result<()> {
    let path = regular_file(root, &format!("data/{}", record.path))?;
    if fs::metadata(&path)?.len() != record.size
        || digest_file(&path, record.digest.algorithm)? != record.digest.value
    {
        return Err(invalid(format!(
            "file does not match inventory: {:?}",
            record.path
        )));
    }
    Ok(())
}

fn create_file(path: &Path) -> Result<File> {
    Ok(OpenOptions::new().write(true).create_new(true).open(path)?)
}

fn write_file(path: &Path, bytes: &[u8]) -> Result<()> {
    let mut file = create_file(path)?;
    file.write_all(bytes)?;
    file.sync_all()?;
    Ok(())
}

fn add_size(total: u64, size: u64) -> Result<u64> {
    total
        .checked_add(size)
        .ok_or_else(|| invalid("inventory byte count overflow"))
}

/// Write a v1 catalog into a private staging directory after its v3 files were restored.
/// The caller publishes the whole directory once this operation succeeds.
pub fn write_metadata(
    root: &Path,
    source_manifest: &Value,
    registry_manifest_sha256: Option<&str>,
) -> Result<DatasetManifest> {
    let source_bytes = serde_json::to_vec(source_manifest)?;
    let mut source: SourceManifest = serde_json::from_value(source_manifest.clone())?;
    if source.schema != "icy-seas-transfer-manifest" || source.version != 3 {
        return Err(invalid("expected a Courier v3 transfer manifest"));
    }
    if registry_manifest_sha256.is_some_and(|digest| !valid_sha256(digest)) {
        return Err(invalid("invalid Registry manifest digest"));
    }
    if !fs::symlink_metadata(root.join("data"))?.is_dir() {
        return Err(invalid("expected a private data directory"));
    }
    source.files.sort_unstable_by(|a, b| a.path.cmp(&b.path));
    let mut inventory = create_file(&root.join("files.jsonl"))?;
    let mut inventory_digest = Sha256::new();
    let mut previous = None;
    let mut original_bytes = 0;
    for file in &source.files {
        validate_entry(file, previous)?;
        verify_entry(root, file)?;
        File::open(regular_file(root, &format!("data/{}", file.path))?)?.sync_all()?;
        let bytes = entry_bytes(file)?;
        inventory_digest.update(&bytes);
        inventory.write_all(&bytes)?;
        original_bytes = add_size(original_bytes, file.size)?;
        previous = Some(&file.path);
    }
    let paths = source
        .files
        .iter()
        .map(|file| Path::new(&file.path))
        .collect();
    verify_tree(root, &paths)?;
    inventory.sync_all()?;

    let inventory_sha256 = hex::encode(inventory_digest.finalize());
    let manifest = DatasetManifest {
        schema: SCHEMA.into(),
        version: VERSION,
        dataset_id: inventory_sha256.clone(),
        project: source.project,
        source_name: source.source.name,
        source_transfer_id: source.transfer_id,
        source_manifest_sha256: hex::encode(Sha256::digest(&source_bytes)),
        registry_manifest_sha256: registry_manifest_sha256.map(str::to_owned),
        inventory_sha256,
        file_count: source.files.len() as u64,
        original_bytes,
    };
    let provenance = root.join("provenance");
    fs::create_dir(&provenance)?;
    write_file(&provenance.join("source-manifest-v3.json"), &source_bytes)?;
    let verified_at = Utc::now();
    let event = serde_json::json!({
        "event": "dataset.restored",
        "occurred_at": verified_at,
        "source_transfer_id": manifest.source_transfer_id,
        "file_count": manifest.file_count,
    });
    let mut event_bytes = serde_json::to_vec(&event)?;
    event_bytes.push(b'\n');
    write_file(&provenance.join("events.jsonl"), &event_bytes)?;
    let receipt = Receipt {
        schema: SCHEMA.into(),
        version: VERSION,
        dataset_id: manifest.dataset_id.clone(),
        source_manifest_sha256: manifest.source_manifest_sha256.clone(),
        inventory_sha256: manifest.inventory_sha256.clone(),
        events_sha256: hex::encode(Sha256::digest(&event_bytes)),
        verified_at,
        file_count: manifest.file_count,
        original_bytes,
    };
    write_file(
        &provenance.join("receipt.json"),
        &serde_json::to_vec(&receipt)?,
    )?;
    write_file(&root.join("manifest.json"), &serde_json::to_vec(&manifest)?)?;
    Ok(manifest)
}

/// Read the local folder's metadata without verifying its bytes.
pub fn inspect(root: &Path) -> Result<DatasetManifest> {
    let manifest: DatasetManifest =
        serde_json::from_reader(File::open(regular_file(root, "manifest.json")?)?)?;
    if manifest.schema != SCHEMA || manifest.version != VERSION {
        return Err(invalid("unsupported dataset folder version"));
    }
    if !valid_sha256(&manifest.inventory_sha256)
        || !valid_sha256(&manifest.source_manifest_sha256)
        || manifest.dataset_id != manifest.inventory_sha256
        || manifest
            .registry_manifest_sha256
            .as_deref()
            .is_some_and(|digest| !valid_sha256(digest))
    {
        return Err(invalid("invalid folder manifest digests"));
    }
    Ok(manifest)
}

/// Verify the inventory, archived source manifest, receipt and materialized files.
pub fn verify(root: &Path) -> Result<DatasetManifest> {
    let manifest = inspect(root)?;
    let source = fs::read(regular_file(root, "provenance/source-manifest-v3.json")?)?;
    if hex::encode(Sha256::digest(&source)) != manifest.source_manifest_sha256 {
        return Err(invalid("source manifest digest differs from catalog"));
    }
    let source: SourceManifest = serde_json::from_slice(&source)?;
    if source.schema != "icy-seas-transfer-manifest"
        || source.version != 3
        || source.transfer_id != manifest.source_transfer_id
        || source.project != manifest.project
        || source.source.name != manifest.source_name
    {
        return Err(invalid("source manifest identity differs from catalog"));
    }
    let receipt: Receipt =
        serde_json::from_reader(File::open(regular_file(root, "provenance/receipt.json")?)?)?;
    if receipt.schema != SCHEMA
        || receipt.version != VERSION
        || receipt.dataset_id != manifest.dataset_id
        || receipt.source_manifest_sha256 != manifest.source_manifest_sha256
        || receipt.inventory_sha256 != manifest.inventory_sha256
        || receipt.file_count != manifest.file_count
        || receipt.original_bytes != manifest.original_bytes
    {
        return Err(invalid("receipt differs from catalog"));
    }
    let events = regular_file(root, "provenance/events.jsonl")?;
    if digest_file(&events, HashAlgorithm::Sha256)? != receipt.events_sha256 {
        return Err(invalid("events digest differs from receipt"));
    }
    let mut inventory = BufReader::new(File::open(regular_file(root, "files.jsonl")?)?);
    let mut line = Vec::new();
    let mut digest = Sha256::new();
    let mut paths = Vec::new();
    let mut original_bytes = 0;
    while inventory.read_until(b'\n', &mut line)? != 0 {
        let record: InventoryEntry = serde_json::from_slice(&line)?;
        validate_entry(&record, paths.last().map(String::as_str))?;
        if entry_bytes(&record)? != line {
            return Err(invalid("inventory row uses a noncanonical encoding"));
        }
        digest.update(&line);
        verify_entry(root, &record)?;
        original_bytes = add_size(original_bytes, record.size)?;
        paths.push(record.path);
        line.clear();
    }
    if hex::encode(digest.finalize()) != manifest.inventory_sha256
        || paths.len() as u64 != manifest.file_count
        || original_bytes != manifest.original_bytes
    {
        return Err(invalid("inventory differs from catalog"));
    }
    verify_tree(root, &paths.iter().map(Path::new).collect())?;
    Ok(manifest)
}

fn verify_tree(root: &Path, paths: &HashSet<&Path>) -> Result<()> {
    let data_root = root.join("data");
    if !fs::symlink_metadata(&data_root)?.is_dir() {
        return Err(invalid("expected a data directory"));
    }
    for item in walkdir::WalkDir::new(&data_root) {
        let item = item.map_err(io::Error::other)?;
        if !item.file_type().is_dir() {
            let relative = item
                .path()
                .strip_prefix(&data_root)
                .map_err(io::Error::other)?;
            if !item.file_type().is_file() || !paths.contains(relative) {
                return Err(invalid(format!("unlisted entry {}", relative.display())));
            }
        }
    }
    Ok(())
}
