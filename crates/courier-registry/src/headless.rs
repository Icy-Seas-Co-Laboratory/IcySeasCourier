//! Durable, noninteractive Registry workspace for the CLI and language SDKs.

use std::{
    fs, io,
    path::{Path, PathBuf},
    sync::Arc,
    time::Duration,
};

#[cfg(unix)]
use std::io::Write;

use courier_core::{RegistrySessionRecord, TransferStore};
use reqwest::Url;
use rusqlite::{Connection, ErrorCode};
use serde::{Deserialize, Serialize};
use thiserror::Error;
use uuid::Uuid;

use crate::{
    RegistryAuthorization, RegistryClient, RegistryError, RegistryInvitationPurpose,
    RegistryProject, RegistrySession, RegistryUser,
    upload::{self, TransferEngineError, UploadStatus},
};

#[derive(Debug, Error)]
pub enum WorkspaceError {
    #[error("invalid Courier workspace: {0}")]
    Invalid(String),
    #[error("another operation is writing to this Courier workspace")]
    Busy,
    #[error("this Courier workspace is already connected to a different Registry")]
    RegistryConflict,
    #[error("connect this Courier workspace using an invitation")]
    NotConnected,
    #[error("Courier credentials could not be read or saved")]
    Credentials,
    #[error("this workspace does not grant upload access to the project")]
    ProjectDenied,
    #[error(transparent)]
    Io(#[from] io::Error),
    #[error(transparent)]
    Sqlite(#[from] rusqlite::Error),
    #[error(transparent)]
    State(#[from] courier_core::CourierError),
    #[error(transparent)]
    Registry(#[from] RegistryError),
    #[error(transparent)]
    Transfer(#[from] TransferEngineError),
}

#[derive(Serialize, Deserialize)]
struct Credentials {
    registry: String,
    session_id: String,
    access_token: String,
    refresh_token: String,
}

#[derive(Serialize)]
pub struct WorkspaceConnection {
    pub registry: String,
    pub projects: Vec<RegistryProject>,
    pub purpose: RegistryInvitationPurpose,
    pub user: Option<RegistryUser>,
}

struct Workspace {
    root: PathBuf,
}

impl Workspace {
    fn open(path: &Path, create: bool) -> Result<Self, WorkspaceError> {
        if create && !path.exists() {
            let mut builder = fs::DirBuilder::new();
            builder.recursive(true);
            #[cfg(unix)]
            {
                use std::os::unix::fs::DirBuilderExt;
                builder.mode(0o700);
            }
            builder.create(path)?;
        }
        let root = path.canonicalize()?;
        let metadata = fs::metadata(&root)?;
        if !metadata.is_dir() {
            return Err(WorkspaceError::Invalid(
                "workspace must be a directory".into(),
            ));
        }
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            if metadata.permissions().mode() & 0o022 != 0 {
                return Err(WorkspaceError::Invalid(
                    "workspace directory must not be writable by other users".into(),
                ));
            }
        }
        Ok(Self { root })
    }

    fn lock(&self) -> Result<Connection, WorkspaceError> {
        // Keep the cross-process write gate separate from the transfer SQLite
        // database so another process can observe committed progress.
        let lock = Connection::open(self.root.join("operations.sqlite"))?;
        lock.busy_timeout(Duration::ZERO)?;
        if let Err(error) = lock.execute_batch("BEGIN IMMEDIATE") {
            return Err(match error.sqlite_error_code() {
                Some(ErrorCode::DatabaseBusy | ErrorCode::DatabaseLocked) => WorkspaceError::Busy,
                _ => WorkspaceError::Sqlite(error),
            });
        }
        Ok(lock)
    }

    fn store(&self) -> Result<TransferStore, WorkspaceError> {
        Ok(TransferStore::open(self.root.join("courier.sqlite"))?)
    }

    fn source(&self, source: &Path) -> Result<PathBuf, WorkspaceError> {
        let source = source.canonicalize()?;
        if source.starts_with(&self.root) || self.root.starts_with(&source) {
            return Err(WorkspaceError::Invalid(
                "source and workspace must be in separate directories".into(),
            ));
        }
        Ok(source)
    }

    #[cfg(unix)]
    fn read_credentials(&self) -> Result<Option<Credentials>, WorkspaceError> {
        use std::os::unix::fs::PermissionsExt;

        let path = self.root.join("credentials.json");
        let metadata = match fs::symlink_metadata(&path) {
            Ok(metadata) => metadata,
            Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
            Err(_) => return Err(WorkspaceError::Credentials),
        };
        if !metadata.is_file() || metadata.permissions().mode() & 0o077 != 0 {
            return Err(WorkspaceError::Credentials);
        }
        let file = fs::File::open(path).map_err(|_| WorkspaceError::Credentials)?;
        serde_json::from_reader(file)
            .map(Some)
            .map_err(|_| WorkspaceError::Credentials)
    }

    #[cfg(unix)]
    fn save_credentials(&self, credentials: &Credentials) -> Result<(), WorkspaceError> {
        use std::os::unix::fs::PermissionsExt;

        let result = (|| -> io::Result<()> {
            let mut temporary = tempfile::NamedTempFile::new_in(&self.root)?;
            temporary
                .as_file()
                .set_permissions(fs::Permissions::from_mode(0o600))?;
            serde_json::to_writer(temporary.as_file_mut(), credentials)?;
            temporary.flush()?;
            temporary.as_file().sync_all()?;
            temporary.persist(self.root.join("credentials.json"))?;
            fs::File::open(&self.root)?.sync_all()?;
            Ok(())
        })();
        result.map_err(|_| WorkspaceError::Credentials)
    }

    #[cfg(windows)]
    fn credential_entry(&self) -> Result<keyring::Entry, WorkspaceError> {
        let account = crate::sha256_hex(self.root.to_string_lossy().as_bytes());
        keyring::Entry::new("IcySeas Courier Headless", &account)
            .map_err(|_| WorkspaceError::Credentials)
    }

    #[cfg(windows)]
    fn read_credentials(&self) -> Result<Option<Credentials>, WorkspaceError> {
        match self.credential_entry()?.get_password() {
            Ok(value) => serde_json::from_str(&value)
                .map(Some)
                .map_err(|_| WorkspaceError::Credentials),
            Err(keyring::Error::NoEntry) => Ok(None),
            Err(_) => Err(WorkspaceError::Credentials),
        }
    }

    #[cfg(windows)]
    fn save_credentials(&self, credentials: &Credentials) -> Result<(), WorkspaceError> {
        let value = serde_json::to_string(credentials).map_err(|_| WorkspaceError::Credentials)?;
        self.credential_entry()?
            .set_password(&value)
            .map_err(|_| WorkspaceError::Credentials)
    }

    fn client(&self, credentials: &Credentials) -> RegistryClient {
        let root = self.root.clone();
        let registry = credentials.registry.clone();
        let session_id = credentials.session_id.clone();
        RegistryClient::renewable(
            &credentials.registry,
            &credentials.access_token,
            &credentials.refresh_token,
            Arc::new(move |session| {
                let workspace = Self { root: root.clone() };
                workspace
                    .persist_session(&registry, &session_id, session)
                    .map_err(|error| error.to_string())
            }),
        )
    }

    fn persist_session(
        &self,
        registry: &str,
        session_id: &str,
        session: &RegistrySession,
    ) -> Result<(), WorkspaceError> {
        let credentials = Credentials {
            registry: registry.into(),
            session_id: session_id.into(),
            access_token: session.access_token.clone(),
            refresh_token: session.refresh_token.clone(),
        };
        // Persist rotated tokens before updating non-secret SQLite metadata.
        self.save_credentials(&credentials)?;
        let store = self.store()?;
        store.save_registry_session(&RegistrySessionRecord {
            session_id: session_id.into(),
            base_url: registry.into(),
            expires_at: session.expires_at,
            refresh_expires_at: session.refresh_expires_at,
            projects_json: serde_json::to_string(&session.projects)
                .map_err(|_| WorkspaceError::Invalid("invalid Registry project list".into()))?,
        })?;
        store.set_active_registry_session(session_id, registry)?;
        Ok(())
    }
}

fn registry_url(value: &str) -> Result<String, WorkspaceError> {
    let url = Url::parse(value.trim())
        .map_err(|_| WorkspaceError::Invalid("expected a Registry URL".into()))?;
    let loopback = match url.host() {
        Some(url::Host::Domain(host)) => host.eq_ignore_ascii_case("localhost"),
        Some(url::Host::Ipv4(address)) => address.is_loopback(),
        Some(url::Host::Ipv6(address)) => address.is_loopback(),
        None => false,
    };
    if (url.scheme() != "https" && !(url.scheme() == "http" && loopback))
        || url.host().is_none()
        || !url.username().is_empty()
        || url.password().is_some()
        || url.query().is_some()
        || url.fragment().is_some()
    {
        return Err(WorkspaceError::Invalid(
            "Registry must use HTTPS, or HTTP on loopback for local development".into(),
        ));
    }
    Ok(url.as_str().trim_end_matches('/').to_owned())
}

/// Connect a workspace once. Subsequent calls reuse its durable session.
pub async fn connect(
    workspace: &Path,
    registry: &str,
    invitation: &str,
) -> Result<WorkspaceConnection, WorkspaceError> {
    let registry = registry_url(registry)?;
    let workspace = Workspace::open(workspace, true)?;
    let _lock = workspace.lock()?;
    let RegistryAuthorization {
        projects,
        purpose,
        user,
    } = if let Some(credentials) = workspace.read_credentials()? {
        if credentials.registry != registry {
            return Err(WorkspaceError::RegistryConflict);
        }
        workspace
            .client(&credentials)
            .session_authorization()
            .await?
    } else {
        if invitation.trim().is_empty() {
            return Err(WorkspaceError::NotConnected);
        }
        let session = RegistryClient::unauthenticated(&registry)
            .exchange_invitation(invitation.trim(), "courier-headless")
            .await?;
        workspace.persist_session(&registry, &Uuid::new_v4().to_string(), &session)?;
        RegistryAuthorization {
            projects: session.projects,
            purpose: session.purpose,
            user: session.user,
        }
    };
    Ok(WorkspaceConnection {
        registry,
        projects,
        purpose,
        user,
    })
}

/// Inventory a dataset and reserve a stable transfer ID before sending bytes.
pub async fn prepare(
    workspace: &Path,
    source: &Path,
    project: &str,
) -> Result<UploadStatus, WorkspaceError> {
    let workspace = Workspace::open(workspace, false)?;
    let source = workspace.source(source)?;
    let _lock = workspace.lock()?;
    let credentials = workspace
        .read_credentials()?
        .ok_or(WorkspaceError::NotConnected)?;
    let client = workspace.client(&credentials);
    let authorization = client.session_authorization().await?;
    if authorization.purpose != RegistryInvitationPurpose::Upload
        || !authorization
            .projects
            .iter()
            .any(|item| item.status == "active" && item.matches_reference(project))
    {
        return Err(WorkspaceError::ProjectDenied);
    }
    let algorithm = client.system_config().await?.hash_algorithm;
    let mut store = workspace.store()?;
    let transfer_id = upload::prepare(&mut store, &source, project, algorithm)?;
    store.bind_transfer_registry_session(
        transfer_id,
        &credentials.registry,
        &credentials.session_id,
    )?;
    Ok(upload::status(&store, transfer_id)?)
}

fn client_for_transfer(
    workspace: &Workspace,
    store: &TransferStore,
    transfer_id: Uuid,
) -> Result<RegistryClient, WorkspaceError> {
    let credentials = workspace
        .read_credentials()?
        .ok_or(WorkspaceError::NotConnected)?;
    let registry = store.transfer_registry(transfer_id)?;
    let session = store.transfer_registry_session(transfer_id)?;
    if registry.as_deref() != Some(credentials.registry.as_str())
        || session.as_deref() != Some(credentials.session_id.as_str())
    {
        return Err(WorkspaceError::RegistryConflict);
    }
    Ok(workspace.client(&credentials))
}

/// Upload or resume from the persisted checkpoint of an existing transfer.
pub async fn resume(
    workspace: &Path,
    transfer_id: Uuid,
    stop_after_parts: Option<u64>,
) -> Result<UploadStatus, WorkspaceError> {
    if stop_after_parts == Some(0) {
        return Err(WorkspaceError::Invalid(
            "stop_after_parts must be positive".into(),
        ));
    }
    let workspace = Workspace::open(workspace, false)?;
    let _lock = workspace.lock()?;
    let store = workspace.store()?;
    let client = client_for_transfer(&workspace, &store, transfer_id)?;
    Ok(upload::resume(&store, &client, transfer_id, stop_after_parts).await?)
}

/// Read committed progress, optionally checking remote verification.
pub async fn status(
    workspace: &Path,
    transfer_id: Uuid,
    refresh: bool,
) -> Result<UploadStatus, WorkspaceError> {
    let workspace = Workspace::open(workspace, false)?;
    if !refresh {
        let store = TransferStore::open_read_only(workspace.root.join("courier.sqlite"))?;
        return Ok(upload::status(&store, transfer_id)?);
    }
    let _lock = workspace.lock()?;
    let store = workspace.store()?;
    let client = client_for_transfer(&workspace, &store, transfer_id)?;
    Ok(upload::refresh_status(&store, &client, transfer_id).await?)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn source_inventory_excludes_workspace_credentials_and_state() {
        let root = tempfile::tempdir().unwrap();
        let workspace_path = root.path().join("workspace");
        let workspace = Workspace::open(&workspace_path, true).unwrap();
        let state = workspace_path.join("state.txt");
        fs::write(&state, "fixture").unwrap();
        let data = root.path().join("data");
        fs::create_dir(&data).unwrap();

        assert!(workspace.source(root.path()).is_err());
        assert!(workspace.source(&workspace_path).is_err());
        assert!(workspace.source(&state).is_err());
        assert_eq!(
            workspace.source(&data).unwrap(),
            data.canonicalize().unwrap()
        );
    }

    #[test]
    fn workspace_write_gate_is_exclusive_and_released_on_drop() {
        let root = tempfile::tempdir().unwrap();
        let workspace = Workspace::open(root.path(), false).unwrap();
        let lock = workspace.lock().unwrap();
        assert!(matches!(workspace.lock(), Err(WorkspaceError::Busy)));
        drop(lock);
        assert!(workspace.lock().is_ok());
    }

    #[test]
    fn credential_requests_require_tls_except_on_loopback() {
        assert_eq!(
            registry_url(" http://127.0.0.1:8020/ ").unwrap(),
            "http://127.0.0.1:8020"
        );
        assert!(registry_url("http://example.com").is_err());
        assert!(registry_url("https://example.com/?other=endpoint").is_err());
        assert!(registry_url("https://username@example.com").is_err());
    }

    #[cfg(unix)]
    #[test]
    fn workspace_credentials_are_private_and_separate_from_sqlite() {
        use std::os::unix::fs::PermissionsExt;
        let root = tempfile::tempdir().unwrap();
        let workspace = Workspace::open(root.path(), false).unwrap();
        let credentials = Credentials {
            registry: "https://test.invalid".into(),
            session_id: Uuid::new_v4().to_string(),
            access_token: "fixture-access".into(),
            refresh_token: "fixture-refresh".into(),
        };
        workspace.save_credentials(&credentials).unwrap();
        assert_eq!(
            fs::metadata(root.path().join("credentials.json"))
                .unwrap()
                .permissions()
                .mode()
                & 0o777,
            0o600
        );
        assert_eq!(
            workspace.read_credentials().unwrap().unwrap().refresh_token,
            "fixture-refresh"
        );
        assert!(!root.path().join("courier.sqlite").exists());
    }
}
