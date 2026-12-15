//! JSON-based C boundary for the Python and R Courier libraries.

use std::{
    ffi::{CStr, CString, c_char},
    io::ErrorKind,
    panic::catch_unwind,
    path::PathBuf,
};

use courier_core::dataset::{self, DatasetError};
use courier_registry::{
    RegistryError,
    headless::{self, WorkspaceError},
};
use courier_transfer::restore::{RestoreError, restore_local_transport};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use uuid::Uuid;

#[derive(Deserialize)]
#[serde(tag = "operation", rename_all = "snake_case")]
enum Request {
    Inspect {
        path: PathBuf,
    },
    Verify {
        path: PathBuf,
    },
    Restore {
        transport: PathBuf,
        destination: PathBuf,
    },
    Connect {
        workspace: PathBuf,
        registry: String,
        invitation: String,
    },
    Prepare {
        workspace: PathBuf,
        source: PathBuf,
        project: String,
    },
    Resume {
        workspace: PathBuf,
        transfer_id: Uuid,
        stop_after_parts: Option<u64>,
    },
    Status {
        workspace: PathBuf,
        transfer_id: Uuid,
        #[serde(default)]
        refresh: bool,
    },
}

type CallResult = Result<Value, (&'static str, String)>;

fn io_kind(error: &std::io::Error) -> &'static str {
    match error.kind() {
        ErrorKind::NotFound => "not_found",
        ErrorKind::AlreadyExists => "conflict",
        ErrorKind::PermissionDenied => "permission_denied",
        _ => "io",
    }
}

fn dataset_error(error: DatasetError) -> (&'static str, String) {
    let kind = match &error {
        DatasetError::Io(error) => io_kind(error),
        DatasetError::Digest(courier_core::CourierError::Io { source, .. }) => io_kind(source),
        _ => "integrity",
    };
    (kind, error.to_string())
}

fn restore_error(error: RestoreError) -> (&'static str, String) {
    let kind = match &error {
        RestoreError::Io(error) => io_kind(error),
        RestoreError::DestinationConflict(_) => "conflict",
        RestoreError::MissingTransport(_) => "not_found",
        _ => "integrity",
    };
    (kind, error.to_string())
}

fn workspace_error(error: WorkspaceError) -> (&'static str, String) {
    let kind = match &error {
        WorkspaceError::Invalid(_) => "invalid_request",
        WorkspaceError::Busy => "busy",
        WorkspaceError::RegistryConflict => "conflict",
        WorkspaceError::NotConnected | WorkspaceError::Credentials => "credentials",
        WorkspaceError::ProjectDenied => "permission_denied",
        WorkspaceError::Io(error) => io_kind(error),
        WorkspaceError::Registry(RegistryError::Rejected { status, .. }) => match status.as_u16() {
            401 => "credentials",
            403 => "permission_denied",
            404 => "not_found",
            409 => "conflict",
            _ => "registry",
        },
        WorkspaceError::Registry(_) => "registry",
        WorkspaceError::Transfer(error) => error.kind(),
        _ => "state",
    };
    (kind, error.to_string())
}

fn response(value: impl Serialize) -> CallResult {
    serde_json::to_value(value).map_err(|error| ("internal", error.to_string()))
}

fn run_workspace<T: Serialize>(
    operation: impl std::future::Future<Output = Result<T, WorkspaceError>>,
) -> CallResult {
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .map_err(|error| ("internal", error.to_string()))?;
    response(runtime.block_on(operation).map_err(workspace_error)?)
}

fn execute(request: Request) -> CallResult {
    match request {
        Request::Inspect { path } => response(dataset::inspect(&path).map_err(dataset_error)?),
        Request::Verify { path } => response(dataset::verify(&path).map_err(dataset_error)?),
        Request::Restore {
            transport,
            destination,
        } => {
            restore_local_transport(&transport, &destination, true).map_err(restore_error)?;
            response(dataset::inspect(&destination).map_err(dataset_error)?)
        }
        Request::Connect {
            workspace,
            registry,
            invitation,
        } => run_workspace(headless::connect(&workspace, &registry, &invitation)),
        Request::Prepare {
            workspace,
            source,
            project,
        } => run_workspace(headless::prepare(&workspace, &source, &project)),
        Request::Resume {
            workspace,
            transfer_id,
            stop_after_parts,
        } => run_workspace(headless::resume(&workspace, transfer_id, stop_after_parts)),
        Request::Status {
            workspace,
            transfer_id,
            refresh,
        } => run_workspace(headless::status(&workspace, transfer_id, refresh)),
    }
}

fn call(request: &str) -> Value {
    let result = serde_json::from_str::<Request>(request)
        .map_err(|error| ("invalid_request", error.to_string()))
        .and_then(execute);
    match result {
        Ok(value) => json!({ "ok": true, "value": value }),
        Err((kind, message)) => error_reply(kind, &message),
    }
}

fn error_reply(kind: &str, message: &str) -> Value {
    json!({ "ok": false, "error": { "kind": kind, "message": message } })
}

/// Execute a Courier SDK request and return an owned, NUL-terminated UTF-8 JSON response.
///
/// # Safety
///
/// A non-null `request` must reference a readable NUL-terminated string for
/// the duration of the call. Release the result once with [`courier_free`].
#[unsafe(no_mangle)]
pub unsafe extern "C" fn courier_call(request: *const c_char) -> *mut c_char {
    let result = catch_unwind(|| {
        if request.is_null() {
            return error_reply("invalid_request", "request is null");
        }
        // Caller supplies a readable C string for the duration of this call.
        let request = unsafe { CStr::from_ptr(request) };
        match request.to_str() {
            Ok(request) => call(request),
            Err(_) => error_reply("invalid_request", "request must be UTF-8"),
        }
    })
    .unwrap_or_else(|_| error_reply("internal", "Courier encountered an internal error"));
    // JSON escapes NUL characters before the response crosses the C boundary.
    CString::new(result.to_string())
        .unwrap_or_default()
        .into_raw()
}

/// Release a response returned by [`courier_call`].
///
/// # Safety
///
/// Supply the unmodified result pointer from a call to [`courier_call`],
/// or a null pointer. A response can be released only once.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn courier_free(response: *mut c_char) {
    if !response.is_null() {
        // Only pointers returned by courier_call are accepted.
        drop(unsafe { CString::from_raw(response) });
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn returns_owned_utf8_json_and_typed_errors() {
        let request = CString::new(r#"{"operation":"not_an_operation"}"#).unwrap();
        let response = unsafe { courier_call(request.as_ptr()) };
        let json: Value =
            serde_json::from_slice(unsafe { CStr::from_ptr(response) }.to_bytes()).unwrap();
        unsafe { courier_free(response) };
        assert_eq!(json["ok"], false);
        assert_eq!(json["error"]["kind"], "invalid_request");
    }
}
