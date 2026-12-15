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

## Build and install

From the repository root, build a wheel for the current platform and install it in a Python environment.

```bash
python -m pip wheel --no-deps --wheel-dir dist ./sdk/python
python -m pip install --no-deps dist/icyseas_courier-0.7.0-*.whl
```

The wheel build uses Cargo and the checked-in Rust lockfile. Build a wheel on each supported OS and architecture. To bundle an already built matching Courier library, set `COURIER_FFI_LIBRARY` to its absolute path during the wheel build. When running local development checks, the same variable can load a local debugging build in place of the packaged library. A development wheel build can use `COURIER_CARGO_PROFILE=dev`.

Run the SDK tests against the installed wheel with `python -m unittest discover -s sdk/python/tests -v`.
