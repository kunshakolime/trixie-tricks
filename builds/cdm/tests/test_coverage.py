import hashlib
import os
import tempfile
import unittest

from cdm.store import PlainFileStore
from cdm.coverage import (
    add_fragment,
    block_bounds,
    block_missing_rel,
    coverage_bytes,
    coverage_intervals,
    coverage_stats,
    finalize_block,
    missing_blocks_in_range,
    tasks_for_ranges,
    verify_coverage,
)
from cdm.util import VerifyError


def make_manifest(size=100, block_size=10):
    return {
        "size": size,
        "block_size": block_size,
        "block_count": (size + block_size - 1) // block_size,
        "blocks": {},
    }


class CoverageTests(unittest.TestCase):
    def test_empty(self):
        m = make_manifest()
        self.assertEqual(coverage_intervals(m), [])
        self.assertEqual(coverage_bytes(m), 0)
        self.assertEqual(block_missing_rel(m, 0), [(0, 10)])
        stats = coverage_stats(m)
        self.assertEqual(stats["blocks_pending"], 10)
        self.assertEqual(stats["remaining_bytes"], 100)

    def test_done_and_fragments(self):
        m = make_manifest()
        m["blocks"]["0"] = {"state": "done", "sha256": "a" * 64}
        m["blocks"]["1"] = {
            "state": "partial",
            "fragments": [
                {"start": 2, "end": 5, "sha256": "b" * 64},
                {"start": 7, "end": 10, "sha256": "c" * 64},
            ],
        }
        self.assertEqual(coverage_intervals(m), [(0, 10), (12, 15), (17, 20)])
        self.assertEqual(block_missing_rel(m, 1), [(0, 2), (5, 7)])
        self.assertEqual(missing_blocks_in_range(m, 0, 25), [(10, 12), (15, 17), (20, 25)])
        stats = coverage_stats(m)
        self.assertEqual(stats["blocks_done"], 1)
        self.assertEqual(stats["blocks_partial"], 1)
        self.assertEqual(stats["covered_bytes"], 16)

    def test_tasks_desired_count(self):
        m = make_manifest(size=100, block_size=10)
        tasks = tasks_for_ranges(m, [(0, 100)], 1000, desired_tasks=4)
        self.assertEqual(len(tasks), 4)
        self.assertEqual(tasks[0][0], 0)
        self.assertEqual(tasks[-1][1], 100)

    def test_tasks_unlimited_single_and_multi_stream(self):
        m = make_manifest(size=1024 * 1024 * 100, block_size=1024 * 1024)
        self.assertEqual(
            tasks_for_ranges(m, [(0, m["size"])], 0, desired_tasks=1),
            [(0, m["size"])],
        )
        tasks = tasks_for_ranges(m, [(0, m["size"])], 0, desired_tasks=4)
        self.assertEqual(len(tasks), 4)
        self.assertEqual(tasks[0], (0, 25 * 1024 * 1024))
        self.assertEqual(tasks[-1], (75 * 1024 * 1024, m["size"]))

    def test_finalize_and_verify(self):
        data = bytes(range(100))
        with tempfile.NamedTemporaryFile(delete=False) as f:
            path = f.name
            f.write(data)
        store = PlainFileStore(path, len(data))
        try:
            m = make_manifest()
            add_fragment(m, 0, 0, 5, hashlib.sha256(data[0:5]).hexdigest())
            add_fragment(m, 0, 5, 10, hashlib.sha256(data[5:10]).hexdigest())
            self.assertTrue(finalize_block(m, 0, store))
            self.assertEqual(m["blocks"]["0"]["state"], "done")
            self.assertEqual(
                m["blocks"]["0"]["sha256"], hashlib.sha256(data[0:10]).hexdigest()
            )
            report = verify_coverage(m, store, deep=True)
            self.assertTrue(report["ok"])
            fd = os.open(path, os.O_RDWR)
            try:
                os.pwrite(fd, b"X", 0)
            finally:
                os.close(fd)
            with self.assertRaises(VerifyError):
                verify_coverage(m, store, deep=True)
        finally:
            store.close()
            os.unlink(path)

    def test_bounds_last_block(self):
        m = make_manifest(size=25, block_size=10)
        self.assertEqual(block_bounds(m, 2), (20, 25, 5))


if __name__ == "__main__":
    unittest.main()
