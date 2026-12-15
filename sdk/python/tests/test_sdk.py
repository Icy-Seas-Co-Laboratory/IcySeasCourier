import ctypes
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from icyseas_courier import (
    CourierError,
    RegistryConnection,
    RegistryProject,
    RegistryUser,
    TransferStatus,
    connect,
    inspect,
    prepare,
    restore,
    resume,
    status,
    verify,
)


class CourierSdkTest(unittest.TestCase):
    def test_restore_inspect_and_verify(self):
        with tempfile.TemporaryDirectory() as root:
            transport = Path(root, "transport")
            transport.mkdir()
            filename = "casts/déploiement.csv"
            object_id = str(uuid4())
            data = b"12,34,56\n"
            manifest = {
                "schema": "icy-seas-transfer-manifest",
                "version": 3,
                "project": "P26014",
                "transfer_id": "ISC-TR-PYTHON",
                "source": {"name": "casts"},
                "files": [
                    {
                        "path": filename,
                        "size": len(data),
                        "mtime": "2026-12-15T12:34:56.123456Z",
                        "digest": {"algorithm": "sha256", "value": hashlib.sha256(data).hexdigest()},
                        "transport": {"object_id": object_id, "member_index": 0},
                    }
                ],
            }
            (transport / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            (transport / f"{object_id}.payload").write_bytes(data)

            destination = Path(root, "portable")
            dataset = restore(transport, destination)
            self.assertEqual(dataset.file_count, 1)
            self.assertEqual(
                dataset.inventory_sha256,
                "8b2dd42fa69fff5256fcb568c228b285b64ebd1f53352c503d5f01ea73d5c5f3",
            )
            self.assertEqual(dataset.source_transfer_id, manifest["transfer_id"])
            self.assertEqual((destination / "data" / filename).read_bytes(), data)
            self.assertEqual(inspect(destination), dataset)
            self.assertEqual(verify(destination), dataset)
            self.assertEqual(restore(transport, destination), dataset)

            (destination / "data" / filename).write_bytes(b"changed")
            self.assertEqual(inspect(destination), dataset)
            with self.assertRaises(CourierError) as failure:
                verify(destination)
            self.assertTrue(failure.exception.kind)

    def test_missing_dataset_returns_typed_error(self):
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(CourierError) as failure:
                inspect(Path(root, "missing"))
            self.assertTrue(failure.exception.kind)
            self.assertTrue(str(failure.exception))


class CourierUploadAdapterTest(unittest.TestCase):
    def test_connect_exposes_only_project_and_user_metadata(self):
        result = ctypes.create_string_buffer(
            json.dumps(
                {
                    "ok": True,
                    "value": {
                        "registry": "https://registry.example",
                        "purpose": "upload",
                        "projects": [
                            {
                                "id": "80b7c697-8a4e-4485-8d69-be51877b6c1a",
                                "name": "Shelf survey",
                                "short_name": "Shelf",
                                "project_id": "000000000000a1b2",
                                "project_code": "P10327",
                            }
                        ],
                        "user": {
                            "id": "f5b68cbe-a116-4d91-8f5a-8101466a84f0",
                            "display_name": "Preferred name",
                        },
                    },
                }
            ).encode()
        )
        with patch("icyseas_courier._native") as loader:
            native = loader.return_value
            native.courier_call.return_value = ctypes.addressof(result)
            connection = connect(Path("workspace"), "https://registry.example", "fixture-invitation")
            request = json.loads(native.courier_call.call_args.args[0])
            self.assertEqual(request["operation"], "connect")
            self.assertEqual(request["workspace"], "workspace")
            native.courier_free.assert_called_once_with(ctypes.addressof(result))

        self.assertIsInstance(connection, RegistryConnection)
        self.assertIsInstance(connection.projects[0], RegistryProject)
        self.assertEqual(connection.projects[0].project_id, "000000000000a1b2")
        self.assertIsInstance(connection.user, RegistryUser)
        self.assertEqual(connection.user.display_name, "Preferred name")
        self.assertFalse(hasattr(connection, "access_token"))
        self.assertFalse(hasattr(connection, "refresh_token"))

    def test_serializes_prepare_resume_and_status_to_the_engine(self):
        local_id = "6bfa84a6-12ea-4507-b0dc-cb3b10ee0fcd"
        result = ctypes.create_string_buffer(
            json.dumps(
                {
                    "ok": True,
                    "value": {
                        "transfer_id": local_id,
                        "status": "paused",
                        "confirmed_bytes": 4,
                        "total_bytes": 23,
                    },
                }
            ).encode()
        )
        with patch("icyseas_courier._native") as loader:
            native = loader.return_value
            native.courier_call.return_value = ctypes.addressof(result)
            prepared = prepare(Path("work"), Path("casts"), "000000000000a1b2")
            self.assertEqual(
                json.loads(native.courier_call.call_args.args[0]),
                {
                    "operation": "prepare",
                    "workspace": "work",
                    "source": "casts",
                    "project": "000000000000a1b2",
                },
            )
            self.assertIsInstance(prepared, TransferStatus)
            self.assertEqual(prepared.transfer_id, local_id)
            self.assertIsNone(prepared.server_transfer_id)

            paused = resume("work", local_id, stop_after_parts=1)
            self.assertEqual(
                json.loads(native.courier_call.call_args.args[0]),
                {
                    "operation": "resume",
                    "workspace": "work",
                    "transfer_id": local_id,
                    "stop_after_parts": 1,
                },
            )
            self.assertEqual(paused.confirmed_bytes, 4)
            resume("work", local_id)
            self.assertNotIn("stop_after_parts", json.loads(native.courier_call.call_args.args[0]))

            refreshed = status(Path("work"), local_id, refresh=True)
            self.assertEqual(
                json.loads(native.courier_call.call_args.args[0]),
                {
                    "operation": "status",
                    "workspace": "work",
                    "transfer_id": local_id,
                    "refresh": True,
                },
            )
            self.assertEqual(refreshed.total_bytes, 23)

    def test_rejects_invalid_local_parameters_and_preserves_native_error_kind(self):
        with self.assertRaises(ValueError):
            resume("work", "id", stop_after_parts=0)
        with self.assertRaises(TypeError):
            resume("work", "id", stop_after_parts=True)
        with self.assertRaises(TypeError):
            status("work", "id", refresh=1)

        result = ctypes.create_string_buffer(
            b'{"ok":false,"error":{"kind":"unauthorized","message":"Invitation was not accepted"}}'
        )
        with patch("icyseas_courier._native") as loader:
            native = loader.return_value
            native.courier_call.return_value = ctypes.addressof(result)
            with self.assertRaises(CourierError) as failure:
                connect("work", "https://registry.example", "fixture-invitation")
            self.assertEqual(failure.exception.kind, "unauthorized")
            native.courier_free.assert_called_once_with(ctypes.addressof(result))


if __name__ == "__main__":
    unittest.main()
