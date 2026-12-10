import json
import os
import tempfile
import unittest

from cdm.manifest import Manifest, manifest_path_for
from cdm.util import StateError


class ManifestTests(unittest.TestCase):
    def test_create_save_load(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "f.bin.cdm", "state.json")
            m = Manifest.create(
                path,
                url="https://example.test/f.bin",
                final_url="https://example.test/f.bin",
                output=os.path.join(td, "f.bin"),
                data_path=os.path.join(td, "f.bin.cdm", "data"),
                size=1000,
                block_size=100,
                accept_ranges=True,
                etag='"x"',
                last_modified="Wed, 01 Jan 2025 00:00:00 GMT",
            )
            m.save()
            loaded = Manifest.load(path)
            self.assertEqual(loaded.data["block_count"], 10)
            self.assertEqual(loaded.data["size"], 1000)
            self.assertEqual(loaded.data_path, os.path.join(td, "f.bin.cdm", "data"))
            self.assertEqual(loaded.output_path, os.path.join(td, "f.bin"))
            self.assertEqual(loaded.data["blocks"], {})

    def test_invalid_manifest(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "bad.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"format": "cdm-manifest", "version": 1}, f)
            with self.assertRaises(StateError):
                Manifest.load(path)

    def test_block_count_mismatch(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "bad.json")
            m = Manifest.create(
                path,
                url="https://example.test/f",
                final_url="https://example.test/f",
                output=os.path.join(td, "f"),
                data_path=os.path.join(td, "f.cdm", "data"),
                size=100,
                block_size=10,
                accept_ranges=True,
                etag=None,
                last_modified=None,
            )
            m.data["block_count"] = 99
            with self.assertRaises(StateError):
                m.validate()

    def test_manifest_path_resolution(self):
        with tempfile.TemporaryDirectory() as td:
            bundle = os.path.join(td, "out.bin.cdm")
            os.makedirs(bundle)
            path = os.path.join(bundle, "state.json")
            with open(path, "w", encoding="utf-8") as f:
                f.write("{}")
            self.assertEqual(manifest_path_for(os.path.join(td, "out.bin"), None), path)
            self.assertEqual(manifest_path_for(bundle, None), path)
            self.assertEqual(manifest_path_for(None, path), path)
            with self.assertRaises(StateError):
                manifest_path_for(os.path.join(td, "missing"), None)
            with self.assertRaisesRegex(StateError, "gone.cdm/state.json"):
                manifest_path_for(os.path.join(td, "gone.cdm"), None)

    def test_data_segments_are_validated(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "f.cdm", "state.json")
            m = Manifest.create(
                path,
                url="https://example.test/f",
                final_url="https://example.test/f",
                output=os.path.join(td, "f"),
                data_path=os.path.join(td, "f.cdm", "data"),
                size=100,
                block_size=10,
                accept_ranges=True,
                etag=None,
                last_modified=None,
            )
            m.data["data"]["segments"] = [[0, 10, 0], [20, 30, 10]]
            m.validate()
            m.data["data"]["segments"] = [[0, 10, 0], [5, 30, 10]]
            with self.assertRaises(StateError):
                m.validate()
            m.data["data"]["segments"] = [[10, 20, 0], [5, 6, 10]]
            with self.assertRaisesRegex(StateError, "not sorted"):
                m.validate()


if __name__ == "__main__":
    unittest.main()
