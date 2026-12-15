# Courier Python SDK

The SDK calls Courier's Rust engine through a native library bundled in the wheel. Use Python 3.10 or newer.

```python
from pathlib import Path

from icyseas_courier import CourierError, inspect, restore, verify

folder = Path("verified-casts")
dataset = restore(Path("downloaded-v3-transport"), folder)
print(dataset.dataset_id, dataset.file_count)
print(inspect(folder).source_transfer_id)
try:
    verify(folder)
except CourierError as error:
    print(error.kind, str(error))
    raise
```

`inspect` reads recorded metadata. `verify` checks the inventory, provenance, and file bytes. `restore` reads a local v3 transport export, reconstructs and verifies the files, and publishes a portable dataset folder. Repeating a successful restore to the same destination verifies and reuses the matching folder.

## Upload and resume

```python
import os
from pathlib import Path

from icyseas_courier import connect, prepare, resume, status

workspace = Path(".courier-workspace")
connection = connect(workspace, "https://registry.example", os.environ["COURIER_INVITATION"])
project = connection.projects[0]
transfer = prepare(workspace, Path("casts"), project.project_id or project.project_code)
print(transfer.transfer_id)

# Limit this invocation to one newly uploaded part to pause a multipart transfer.
paused = resume(workspace, transfer.transfer_id, stop_after_parts=1)
print(paused.status, paused.confirmed_bytes, paused.total_bytes)

# This can run in a new process using the same workspace and transfer ID.
uploaded = resume(workspace, transfer.transfer_id)
print(uploaded.server_transfer_id, status(workspace, transfer.transfer_id, refresh=True).status)
```

Keep the workspace private and reuse its path and the local `transfer_id` when resuming. Courier saves session credentials and recovery state there. `connect` returns the authorized projects, invitation purpose, and any named user profile. `prepare` associates the source folder with the selected project and records its inventory. Keep that source folder available for resume. `status` reads durable local progress by default. Pass `refresh=True` to check independent Registry verification once the upload has finished. A part limit pauses transfers that still have work remaining.

## Build and install

From the repository root, build a wheel for the current platform and install it in a Python environment.

```bash
python -m pip wheel --no-deps --wheel-dir dist ./sdk/python
python -m pip install --no-deps dist/icyseas_courier-0.8.0-*.whl
```

The wheel build uses Cargo and the checked-in Rust lockfile. Build a wheel on each supported OS and architecture. To bundle an already built matching Courier library, set `COURIER_FFI_LIBRARY` to its absolute path during the wheel build. When running local development checks, the same variable can load a local debugging build in place of the packaged library. A development wheel build can use `COURIER_CARGO_PROFILE=dev`.

Run the SDK tests against the installed wheel with `python -m unittest discover -s sdk/python/tests -v`.
