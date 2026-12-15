//! Reconstruct and verify logical files from Courier v3 transport objects.

use std::{
    collections::{HashMap, HashSet},
    fs::{self, File},
    io::{self, Read},
    path::{Component, Path, PathBuf},
};

use chrono::{DateTime, Utc};
use courier_core::{
    HashAlgorithm,
    dataset::{DatasetError, DatasetManifest, verify, write_metadata},
    digest_file,
};
use courier_pack::{PackError, decode_pack};
use serde::Deserialize;
use serde_json::Value;
use tempfile::{NamedTempFile, TempDir};
use uuid::Uuid;

#[derive(Debug, Deserialize)]
pub struct Manifest {
    pub files: Vec<ManifestFile>,
}

#[derive(Debug, Deserialize)]
pub struct ManifestFile {
    pub path: String,
    pub size: u64,
    pub mtime: DateTime<Utc>,
    pub digest: Digest,
    pub transport: Transport,
}

#[derive(Debug, Deserialize)]
pub struct Digest {
    pub algorithm: HashAlgorithm,
    pub value: String,
}

#[derive(Debug, Deserialize)]
pub struct Transport {
    pub object_id: Uuid,
    pub member_index: u32,
}

#[derive(Debug, thiserror::Error)]
pub enum RestoreError {
    #[error("unsafe manifest path: {0}")]
    UnsafePath(String),
    #[error("duplicate or case-colliding manifest path: {0}")]
    DuplicatePath(String),
    #[error("a file and directory have the same manifest path: {0}")]
    FileDirectoryConflict(String),
    #[error("invalid manifest member indexes for object {0}")]
    InvalidMemberIndexes(Uuid),
    #[error("invalid standalone object membership")]
    StandaloneMembership,
    #[error("unsupported transport object kind: {0}")]
    UnsupportedObjectKind(String),
    #[error("pack omitted manifest members")]
    IncompletePack,
    #[error("restored size mismatch for {0}")]
    SizeMismatch(String),
    #[error("restored digest mismatch for {0}")]
    DigestMismatch(String),
    #[error("destination already exists with different or unverifiable contents: {0}")]
    DestinationConflict(PathBuf),
    #[error("expected exactly one transport object for {0}")]
    MissingTransport(Uuid),
    #[error(transparent)]
    Dataset(#[from] DatasetError),
    #[error(transparent)]
    Json(#[from] serde_json::Error),
    #[error(transparent)]
    Courier(#[from] courier_core::CourierError),
    #[error(transparent)]
    Pack(#[from] PackError),
    #[error("restore I/O failed: {0}")]
    Io(#[from] io::Error),
}

impl Manifest {
    /// Validate paths and build the ordered manifest membership for every object.
    pub fn files_by_object(&self) -> Result<HashMap<Uuid, Vec<&ManifestFile>>, RestoreError> {
        let mut paths = HashSet::new();
        let mut objects = HashMap::<Uuid, Vec<&ManifestFile>>::new();
        for file in &self.files {
            safe_path(Path::new("."), &file.path)?;
            if !paths.insert(file.path.to_lowercase()) {
                return Err(RestoreError::DuplicatePath(file.path.clone()));
            }
            objects
                .entry(file.transport.object_id)
                .or_default()
                .push(file);
        }
        for path in &paths {
            if path
                .match_indices('/')
                .any(|(offset, _)| paths.contains(&path[..offset]))
            {
                return Err(RestoreError::FileDirectoryConflict(path.clone()));
            }
        }
        for (id, files) in &mut objects {
            files.sort_by_key(|file| file.transport.member_index);
            if files
                .iter()
                .enumerate()
                .any(|(index, file)| file.transport.member_index as usize != index)
            {
                return Err(RestoreError::InvalidMemberIndexes(*id));
            }
        }
        Ok(objects)
    }
}

pub fn safe_path(root: &Path, value: &str) -> Result<PathBuf, RestoreError> {
    let path = Path::new(value);
    if value.contains(['\\', '\0'])
        || value.split('/').any(|part| {
            part.is_empty()
                || part == "."
                || part == ".."
                || (cfg!(windows) && !windows_path_component(part))
        })
        || path
            .components()
            .any(|part| !matches!(part, Component::Normal(_)))
    {
        return Err(RestoreError::UnsafePath(value.to_owned()));
    }
    Ok(root.join(path))
}

fn windows_path_component(part: &str) -> bool {
    if part.ends_with(['.', ' '])
        || part
            .chars()
            .any(|character| character < ' ' || ":<>\"|?*".contains(character))
    {
        return false;
    }
    let stem = part
        .split('.')
        .next()
        .unwrap_or(part)
        .trim_end()
        .to_ascii_uppercase();
    if matches!(stem.as_str(), "CON" | "PRN" | "AUX" | "NUL") {
        return false;
    }
    !stem
        .strip_prefix("COM")
        .or_else(|| stem.strip_prefix("LPT"))
        .is_some_and(|suffix| {
            matches!(
                suffix,
                "1" | "2" | "3" | "4" | "5" | "6" | "7" | "8" | "9" | "¹" | "²" | "³"
            )
        })
}

/// Create a staging directory or reuse it after checking that it is a real directory.
pub fn ensure_directory(path: &Path) -> io::Result<()> {
    match fs::create_dir(path) {
        Ok(()) => Ok(()),
        Err(error) if error.kind() == io::ErrorKind::AlreadyExists => real_directory(path),
        Err(error) => Err(error),
    }
}

fn real_directory(path: &Path) -> io::Result<()> {
    if fs::symlink_metadata(path)?.is_dir() {
        Ok(())
    } else {
        Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            format!(
                "restore staging path is not a directory: {}",
                path.display()
            ),
        ))
    }
}

fn staged_path(root: &Path, relative: &str, create: bool) -> Result<PathBuf, RestoreError> {
    let path = safe_path(root, relative)?;
    real_directory(root)?;
    let mut parent = root.to_path_buf();
    let mut parts = relative.split('/').peekable();
    while let Some(part) = parts.next() {
        if parts.peek().is_some() {
            parent.push(part);
            if create {
                ensure_directory(&parent)?;
            } else {
                real_directory(&parent)?;
            }
        }
    }
    Ok(path)
}

fn verify_file(path: &Path, file: &ManifestFile) -> Result<(), RestoreError> {
    let metadata = fs::symlink_metadata(path)?;
    if !metadata.is_file() || metadata.len() != file.size {
        return Err(RestoreError::SizeMismatch(file.path.clone()));
    }
    if digest_file(path, file.digest.algorithm)? != file.digest.value {
        return Err(RestoreError::DigestMismatch(file.path.clone()));
    }
    Ok(())
}

/// Check that a previously staged file is reusable without opening symlinks.
pub fn restored_file_matches(root: &Path, file: &ManifestFile) -> bool {
    staged_path(root, &file.path, false)
        .and_then(|path| verify_file(&path, file))
        .is_ok()
}

fn restore_file(reader: impl Read, root: &Path, file: &ManifestFile) -> Result<(), RestoreError> {
    let path = staged_path(root, &file.path, true)?;
    let mut temporary = NamedTempFile::new_in(path.parent().unwrap_or(root))?;
    let copied = io::copy(
        &mut reader.take(file.size.saturating_add(1)),
        temporary.as_file_mut(),
    )?;
    if copied != file.size {
        return Err(RestoreError::SizeMismatch(file.path.clone()));
    }
    verify_file(temporary.path(), file)?;
    filetime::set_file_mtime(
        temporary.path(),
        filetime::FileTime::from_unix_time(
            file.mtime.timestamp(),
            file.mtime.timestamp_subsec_nanos(),
        ),
    )?;
    temporary.as_file().sync_all()?;
    temporary.persist(path).map_err(|error| error.error)?;
    Ok(())
}

/// Reconstruct one downloaded object into a private staging tree. Success
/// means all logical bytes in the object have been checked against the manifest.
pub fn restore_object(
    kind: &str,
    source: &Path,
    root: &Path,
    expected: &[&ManifestFile],
    mut on_file: impl FnMut(&ManifestFile),
) -> Result<(), RestoreError> {
    match kind {
        "file" => {
            let [file] = expected else {
                return Err(RestoreError::StandaloneMembership);
            };
            if file.transport.member_index != 0 {
                return Err(RestoreError::StandaloneMembership);
            }
            on_file(file);
            restore_file(File::open(source)?, root, file)?;
        }
        "pack" => {
            let mut seen = 0;
            decode_pack(File::open(source)?, |header, reader| {
                let file = expected.get(seen).ok_or_else(|| {
                    io::Error::new(io::ErrorKind::InvalidData, "pack has extra members")
                })?;
                if header.path != file.path
                    || header.size != file.size
                    || header.digest_algorithm != file.digest.algorithm
                    || header.digest != file.digest.value
                    || file.transport.member_index as usize != seen
                {
                    return Err(io::Error::new(
                        io::ErrorKind::InvalidData,
                        "pack member does not match the immutable manifest",
                    )
                    .into());
                }
                on_file(file);
                restore_file(reader, root, file).map_err(io::Error::other)?;
                seen += 1;
                Ok(())
            })?;
            if seen != expected.len() {
                return Err(RestoreError::IncompletePack);
            }
        }
        other => return Err(RestoreError::UnsupportedObjectKind(other.to_owned())),
    }
    Ok(())
}

/// Validate that an existing destination is a verified copy of this source.
pub fn existing_portable_dataset(
    destination: &Path,
    source_manifest: &Value,
    registry_manifest_sha256: Option<&str>,
) -> Result<Option<DatasetManifest>, RestoreError> {
    match fs::symlink_metadata(destination) {
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(error) => return Err(error.into()),
        Ok(_) => {}
    }
    let conflict = || RestoreError::DestinationConflict(destination.to_path_buf());
    let existing = verify(destination).map_err(|_| conflict())?;
    let has_registry_conflict = existing
        .registry_manifest_sha256
        .as_deref()
        .zip(registry_manifest_sha256)
        .is_some_and(|(existing, expected)| existing != expected);
    if has_registry_conflict
        || fs::read(destination.join("provenance/source-manifest-v3.json"))?
            != serde_json::to_vec(source_manifest)?
    {
        return Err(conflict());
    }
    Ok(Some(existing))
}

/// Write the portable catalog at the end of a private staging operation.
/// Desktop can rebuild owned metadata after an interrupted publication.
pub fn finish_portable_stage(
    staging: &Path,
    source_manifest: &Value,
    registry_manifest_sha256: Option<&str>,
) -> Result<DatasetManifest, RestoreError> {
    real_directory(staging)?;
    for name in ["files.jsonl", "manifest.json"] {
        match fs::remove_file(staging.join(name)) {
            Ok(()) => {}
            Err(error) if error.kind() == io::ErrorKind::NotFound => {}
            Err(error) => return Err(error.into()),
        }
    }
    let provenance = staging.join("provenance");
    match fs::symlink_metadata(&provenance) {
        Ok(metadata) if metadata.is_dir() => fs::remove_dir_all(provenance)?,
        Ok(_) => {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "restore provenance is not a directory",
            )
            .into());
        }
        Err(error) if error.kind() == io::ErrorKind::NotFound => {}
        Err(error) => return Err(error.into()),
    }
    Ok(write_metadata(
        staging,
        source_manifest,
        registry_manifest_sha256,
    )?)
}

/// Publish a portable folder, accepting a concurrent publication of the same source.
pub fn publish_portable_directory(
    staged: &Path,
    destination: &Path,
    source_manifest: &Value,
    registry_manifest_sha256: Option<&str>,
) -> Result<(), RestoreError> {
    match publish_directory(staged, destination) {
        Ok(()) => Ok(()),
        Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {
            if existing_portable_dataset(destination, source_manifest, registry_manifest_sha256)?
                .is_some()
            {
                Ok(())
            } else {
                Err(error.into())
            }
        }
        Err(error) => Err(error.into()),
    }
}

/// Restore locally downloaded v3 transport objects into a fresh destination.
pub fn restore_local_transport(
    transport: &Path,
    destination: &Path,
    portable: bool,
) -> Result<u64, RestoreError> {
    let source_manifest: Value =
        serde_json::from_reader(File::open(transport.join("manifest.json"))?)?;
    if portable
        && let Some(existing) = existing_portable_dataset(destination, &source_manifest, None)?
    {
        return Ok(existing.file_count);
    }
    if destination.symlink_metadata().is_ok() {
        return Err(RestoreError::DestinationConflict(destination.to_path_buf()));
    }
    let parent = destination
        .parent()
        .filter(|path| !path.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    let manifest: Manifest = serde_json::from_value(source_manifest.clone())?;
    let objects = manifest.files_by_object()?;
    let staged = TempDir::new_in(parent)?;
    let data = if portable {
        let data = staged.path().join("data");
        fs::create_dir(&data)?;
        data
    } else {
        staged.path().to_path_buf()
    };
    for (id, files) in objects {
        let pack = transport.join(format!("{id}.iscpack.zst"));
        let payload = transport.join(format!("{id}.payload"));
        let (kind, source) = match (pack.is_file(), payload.is_file()) {
            (true, false) => ("pack", pack),
            (false, true) => ("file", payload),
            _ => return Err(RestoreError::MissingTransport(id)),
        };
        restore_object(kind, &source, &data, &files, |_| {})?;
    }
    if portable {
        finish_portable_stage(staged.path(), &source_manifest, None)?;
        publish_portable_directory(staged.path(), destination, &source_manifest, None)?;
    } else {
        publish_directory(staged.path(), destination)?;
    }
    Ok(manifest.files.len() as u64)
}

/// Commit a staged directory without replacing a destination created by
/// another writer.
pub fn publish_directory(staged: &Path, destination: &Path) -> io::Result<()> {
    #[cfg(any(target_os = "linux", target_os = "macos"))]
    {
        use rustix::fs::{CWD, RenameFlags, renameat_with};
        let parent = destination
            .parent()
            .filter(|path| !path.as_os_str().is_empty())
            .unwrap_or(Path::new("."));
        let parent = File::open(parent)?;
        sync_directories(staged)?;
        parent.sync_all()?;
        renameat_with(CWD, staged, CWD, destination, RenameFlags::NOREPLACE)?;
        parent.sync_all().map_err(|error| {
            io::Error::new(
                error.kind(),
                format!(
                    "published {} but could not sync its parent directory: {error}",
                    destination.display()
                ),
            )
        })
    }
    #[cfg(not(any(target_os = "linux", target_os = "macos")))]
    {
        // Windows refuses to replace an existing directory during rename.
        if fs::symlink_metadata(destination).is_ok() {
            return Err(io::Error::new(
                io::ErrorKind::AlreadyExists,
                "destination exists",
            ));
        }
        fs::rename(staged, destination)
    }
}

/// Directory entries must be durable before the parent rename is committed.
#[cfg(any(target_os = "linux", target_os = "macos"))]
fn sync_directories(path: &Path) -> io::Result<()> {
    for entry in fs::read_dir(path)? {
        let entry = entry?;
        if entry.file_type()?.is_dir() {
            sync_directories(&entry.path())?;
        }
    }
    File::open(path)?.sync_all()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn manifest_file(path: &str, object_id: Uuid, member_index: u32) -> ManifestFile {
        ManifestFile {
            path: path.to_owned(),
            size: 0,
            mtime: Utc::now(),
            digest: Digest {
                algorithm: HashAlgorithm::Sha256,
                value: "0".repeat(64),
            },
            transport: Transport {
                object_id,
                member_index,
            },
        }
    }

    #[test]
    fn validates_manifest_paths_and_object_memberships_before_restore() {
        let id = Uuid::new_v4();
        for (first, second) in [("file", "FILE"), ("data", "data/file")] {
            let manifest = Manifest {
                files: vec![manifest_file(first, id, 0), manifest_file(second, id, 1)],
            };
            assert!(manifest.files_by_object().is_err());
        }
        let manifest = Manifest {
            files: vec![manifest_file("a", id, 0), manifest_file("b", id, 0)],
        };
        assert!(matches!(
            manifest.files_by_object(),
            Err(RestoreError::InvalidMemberIndexes(_))
        ));
    }

    #[test]
    fn publication_never_replaces_even_an_empty_destination() {
        let root = TempDir::new().unwrap();
        let staged = root.path().join("staged");
        let destination = root.path().join("destination");
        fs::create_dir(&staged).unwrap();
        fs::create_dir(&destination).unwrap();
        assert!(publish_directory(&staged, &destination).is_err());
        assert!(staged.is_dir());
        assert!(destination.is_dir());
    }

    #[cfg(unix)]
    #[test]
    fn restore_never_follows_a_symlink_in_recovery_state() {
        let root = TempDir::new().unwrap();
        let outside = TempDir::new().unwrap();
        let source = root.path().join("payload");
        fs::write(&source, []).unwrap();
        std::os::unix::fs::symlink(outside.path(), root.path().join("data")).unwrap();
        let file = manifest_file("data/unexpected", Uuid::new_v4(), 0);
        assert!(restore_object("file", &source, root.path(), &[&file], |_| {}).is_err());
        assert!(!outside.path().join("unexpected").exists());
    }
}
