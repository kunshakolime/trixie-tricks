import hashlib
import os
import tempfile
import unittest

from cdm.store import DataStore
from cdm.util import StateError


class FakeManifest:
    def __init__(self, size):
        self.data = {"size": size, "data": {"segments": []}}


class DataStoreTests(unittest.TestCase):
    def test_only_committed_ranges_are_visible(self):
        with tempfile.TemporaryDirectory() as td:
            manifest = FakeManifest(100)
            store = DataStore(manifest, path=os.path.join(td, "data")).open()
            try:
                writer = store.writer(10, 20)
                self.assertEqual(store.physical_size(), 0)
                writer.write(10, b"a" * 10)
                # Uncommitted bytes are physically present but logically absent.
                self.assertEqual(store.read(0, 30), b"\x00" * 30)
                writer.commit()
                self.assertEqual(store.read(0, 30), b"\x00" * 10 + b"a" * 10 + b"\x00" * 10)
                self.assertEqual(store.physical_size(), 10)

                second = store.writer(40, 50)
                second.write(40, b"b" * 10)
                second.commit()
                self.assertEqual(store.physical_size(), 20)
                self.assertEqual(
                    store.read(30, 60),
                    b"\x00" * 10 + b"b" * 10 + b"\x00" * 10,
                )
                self.assertEqual(
                    store.hash_range(40, 50), hashlib.sha256(b"b" * 10).hexdigest()
                )
            finally:
                store.close()

    def test_overwrite_replaces_logical_mapping(self):
        with tempfile.TemporaryDirectory() as td:
            manifest = FakeManifest(20)
            store = DataStore(manifest, path=os.path.join(td, "data")).open()
            try:
                store.write_range(0, b"abcdefghij")
                store.write_range(5, b"XYZ")
                self.assertEqual(store.read(0, 10), b"abcdeXYZij")
                # Adjacent/overlapping mappings remain sorted and non-overlapping.
                segments = manifest.data["data"]["segments"]
                self.assertEqual([[s[0], s[1]] for s in segments], [[0, 5], [5, 8], [8, 10]])
            finally:
                store.close()

    def test_reset_clears_map_and_file(self):
        with tempfile.TemporaryDirectory() as td:
            manifest = FakeManifest(50)
            store = DataStore(manifest, path=os.path.join(td, "data")).open()
            try:
                store.write_range(10, b"data")
                self.assertEqual(manifest.data["data"]["segments"], [[10, 14, 0]])
                store.reset()
                self.assertEqual(manifest.data["data"]["segments"], [])
                self.assertEqual(store.physical_size(), 0)
                self.assertEqual(store.read(0, 20), b"\x00" * 20)
            finally:
                store.close()

    def test_reservation_is_reused_across_retries(self):
        with tempfile.TemporaryDirectory() as td:
            manifest = FakeManifest(30)
            store = DataStore(manifest, path=os.path.join(td, "data")).open()
            try:
                writer = store.writer(0, 10)
                writer.write(0, b"bad")
                writer.write(0, b"0123456789")
                writer.commit()
                self.assertEqual(store.physical_size(), 10)
                self.assertEqual(store.read(0, 10), b"0123456789")
            finally:
                store.close()

    def test_invalid_reservations_are_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            manifest = FakeManifest(10)
            store = DataStore(manifest, path=os.path.join(td, "data")).open()
            try:
                with self.assertRaises(StateError):
                    store.writer(5, 11)
                with self.assertRaises(StateError):
                    store.writer(5, 4)
            finally:
                store.close()

    def test_partial_commit_range(self):
        with tempfile.TemporaryDirectory() as td:
            manifest = FakeManifest(10)
            store = DataStore(manifest, path=os.path.join(td, "data")).open()
            try:
                writer = store.writer(0, 10)
                writer.write(0, b"abcde")
                writer.commit_range(0, 5)
                self.assertEqual(store.read(0, 10), b"abcde\x00\x00\x00\x00\x00")
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
