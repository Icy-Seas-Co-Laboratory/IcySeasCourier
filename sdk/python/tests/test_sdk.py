import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from icyseas_courier import CourierError, inspect, restore, verify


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


if __name__ == "__main__":
    unittest.main()
