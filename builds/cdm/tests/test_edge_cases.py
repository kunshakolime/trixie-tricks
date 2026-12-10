import hashlib
import json
import os
import tempfile
import unittest

try:  # works both with `python -m unittest` and package-style discovery
    from tests.test_integration import CliTestCase, data_for
except ImportError:  # pragma: no cover
    from test_integration import CliTestCase, data_for

from tests.server import Resource, TestServer


class ZeroByteTests(CliTestCase):
    def test_zero_byte_download(self):
        with TestServer({"/empty.bin": Resource(data=b"", etag='"empty"')}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/empty.bin"), "-o", "empty.bin")
            manifest = self.load_json(td, "empty.bin")
            self.assertEqual(manifest["size"], 0)
            self.assertEqual(manifest["block_count"], 0)
            self.run_cdm(td, "fetch", "empty.bin")
            status = json.loads(
                self.run_cdm(td, "status", "empty.bin", "--json").stdout
            )
            self.assertTrue(status["complete"])
            self.assertEqual(status["percent"], 100.0)
            self.run_cdm(td, "assemble", "empty.bin")
            self.assertTrue(os.path.isfile(os.path.join(td, "empty.bin")))
            self.assertEqual(os.path.getsize(os.path.join(td, "empty.bin")), 0)
            with open(os.path.join(td, "empty.bin"), "rb") as f:
                self.assertEqual(hashlib.sha256(f.read()).hexdigest(), hashlib.sha256(b"").hexdigest())

    def test_zero_byte_without_head_uses_416_probe(self):
        with TestServer(
            {"/empty.bin": Resource(data=b"", no_head=True, accept_ranges=True)}
        ) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/empty.bin"), "-o", "empty.bin")
            manifest = self.load_json(td, "empty.bin")
            self.assertEqual(manifest["size"], 0)
            self.assertTrue(manifest["accept_ranges"])
            self.run_cdm(td, "fetch", "empty.bin")
            self.run_cdm(td, "assemble", "empty.bin")
            self.assertEqual(os.path.getsize(os.path.join(td, "empty.bin")), 0)

    def test_zero_byte_export(self):
        with TestServer({"/empty.bin": Resource(data=b"", etag='"empty"')}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/empty.bin"), "-o", "empty.bin")
            self.run_cdm(td, "fetch", "empty.bin")
            self.run_cdm(td, "export", "empty.bin", "--to", "bundle")
            self.assertTrue(os.path.isfile(os.path.join(td, "bundle", "empty.bin.cdm", "data")))
            status = json.loads(
                self.run_cdm(td, "status", "bundle/empty.bin", "--json").stdout
            )
            self.assertEqual(status["size"], 0)
            self.assertTrue(status["complete"])


class ImportEdgeTests(CliTestCase):
    def test_dry_run_does_not_create_target_part(self):
        data = data_for(256 * 1024, seed=61)
        with TestServer({"/f.bin": Resource(data=data, etag='"dry"')}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "src.bin", "--block-size", "32KiB")
            self.run_cdm(td, "fetch", "src.bin", "--range", "0-65535")
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "dst.bin", "--block-size", "16KiB")
            os.unlink(os.path.join(td, "dst.bin.cdm", "data"))
            report = json.loads(
                self.run_cdm(
                    td,
                    "import",
                    "dst.bin",
                    "--from-manifest",
                    "src.bin",
                    "--dry-run",
                    "--json",
                ).stdout
            )
            self.assertTrue(report["dry_run"])
            self.assertEqual(report["adopted_bytes"], 65536)
            self.assertFalse(os.path.exists(os.path.join(td, "dst.bin.cdm", "data")))
            # A real import then creates and populates the part file.
            self.run_cdm(
                td, "import", "dst.bin", "--from-manifest", "src.bin"
            )
            self.assertTrue(os.path.exists(os.path.join(td, "dst.bin.cdm", "data")))

    def test_import_from_assembled_source(self):
        data = data_for(128 * 1024, seed=63)
        with TestServer({"/f.bin": Resource(data=data, etag='"import-assembled"')}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "src.bin", "--block-size", "16KiB")
            self.run_cdm(td, "fetch", "src.bin")
            self.run_cdm(td, "assemble", "src.bin")
            self.assertFalse(os.path.exists(os.path.join(td, "src.bin.cdm", "data")))
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "dst.bin", "--block-size", "32KiB")
            self.run_cdm(
                td, "import", "dst.bin", "--from-manifest", "src.bin"
            )
            status = json.loads(
                self.run_cdm(td, "status", "dst.bin", "--json").stdout
            )
            self.assertEqual(status["covered_bytes"], len(data))
            self.run_cdm(td, "assemble", "dst.bin")
            self.assert_output(td, "dst.bin", data)


    def test_import_prefer_source_replaces_conflicting_compact_blocks(self):
        first = data_for(96 * 1024, seed=64)
        second = data_for(96 * 1024, seed=65)
        resource = Resource(data=first, etag='"first"')
        with TestServer({"/f.bin": resource}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "target.bin", "--block-size", "16KiB")
            self.run_cdm(td, "fetch", "target.bin")
            resource.data = second
            resource.etag = '"second"'
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "source.bin", "--block-size", "16KiB")
            self.run_cdm(td, "fetch", "source.bin")
            proc = self.run_cdm(
                td,
                "import",
                "target.bin",
                "--from",
                "source.bin",
                "--force",
                "--prefer",
                "source",
            )
            self.assertIn("source bytes disagree", proc.stderr)
            self.run_cdm(td, "assemble", "target.bin", "--force")
            self.assert_output(td, "target.bin", second)


class VerifyEdgeTests(CliTestCase):
    def test_quick_verify_does_not_need_part_file(self):
        data = data_for(128 * 1024, seed=67)
        with TestServer({"/f.bin": Resource(data=data, etag='"quick"')}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "q.bin")
            self.run_cdm(td, "fetch", "q.bin", "--range", "0-4095")
            os.unlink(os.path.join(td, "q.bin.cdm", "data"))
            self.run_cdm(td, "verify", "q.bin", "--quick")
            proc = self.run_cdm(td, "verify", "q.bin", check=False)
            self.assertEqual(proc.returncode, 3)
            self.assertIn("data file not found", proc.stderr)

    def test_truncated_part_is_a_verification_error(self):
        data = data_for(128 * 1024, seed=73)
        with TestServer({"/f.bin": Resource(data=data, etag='"truncated"')}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "t.bin", "--block-size", "16KiB")
            self.run_cdm(td, "fetch", "t.bin")
            os.truncate(os.path.join(td, "t.bin.cdm", "data"), 8 * 1024)
            proc = self.run_cdm(td, "verify", "t.bin", check=False)
            self.assertEqual(proc.returncode, 5)
            self.assertIn("cannot read data", proc.stderr)

    def test_restart_without_remote_check_keeps_partial_data(self):
        data = data_for(256 * 1024, seed=71)
        with TestServer({"/f.bin": Resource(data=data, etag='"safe"')}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "s.bin", "--block-size", "32KiB")
            self.run_cdm(td, "fetch", "s.bin", "--range", "0-65535")
            before = json.loads(
                self.run_cdm(td, "status", "s.bin", "--json").stdout
            )
            proc = self.run_cdm(
                td, "fetch", "s.bin", "--restart", "--no-check-remote", check=False
            )
            self.assertEqual(proc.returncode, 3)
            after = json.loads(
                self.run_cdm(td, "status", "s.bin", "--json").stdout
            )
            self.assertEqual(before["covered_bytes"], after["covered_bytes"])


class ProtocolEdgeTests(CliTestCase):
    def test_head_rejected_but_ranges_supported(self):
        data = data_for(160 * 1024, seed=107)
        with TestServer(
            {"/f.bin": Resource(data=data, etag='"no-head-range"', no_head=True)}
        ) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "f.bin", "--block-size", "32KiB")
            manifest = self.load_json(td, "f.bin")
            self.assertEqual(manifest["size"], len(data))
            self.assertTrue(manifest["accept_ranges"])
            self.run_cdm(td, "fetch", "f.bin", "--streams", "2")
            self.run_cdm(td, "assemble", "f.bin")
            self.assert_output(td, "f.bin", data)

    def test_head_rejected_and_no_ranges(self):
        data = data_for(96 * 1024, seed=109)
        resource = Resource(
            data=data, etag='"no-head-plain"', no_head=True, accept_ranges=False
        )
        with TestServer({"/f.bin": resource}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "f.bin", "--block-size", "16KiB")
            manifest = self.load_json(td, "f.bin")
            self.assertEqual(manifest["size"], len(data))
            self.assertFalse(manifest["accept_ranges"])
            self.run_cdm(td, "fetch", "f.bin")
            self.run_cdm(td, "assemble", "f.bin")
            self.assert_output(td, "f.bin", data)

    def test_missing_url_reports_http_status(self):
        with TestServer({"/present.bin": Resource(data=b"x")}) as srv, tempfile.TemporaryDirectory() as td:
            proc = self.run_cdm(
                td, "init", srv.url("/missing.bin"), "-o", "m.bin", check=False
            )
            self.assertEqual(proc.returncode, 4)
            self.assertIn("HTTP 404", proc.stderr)

    def test_content_encoding_is_rejected_for_full_download(self):
        data = data_for(64 * 1024, seed=113)
        resource = Resource(
            data=data,
            etag='"encoded-full"',
            accept_ranges=False,
            content_encoding="gzip",
        )
        with TestServer({"/f.bin": resource}) as srv, tempfile.TemporaryDirectory() as td:
            proc = self.run_cdm(
                td, "init", srv.url("/f.bin"), "-o", "g.bin", check=False
            )
            self.assertEqual(proc.returncode, 4)
            self.assertIn("Content-Encoding", proc.stderr)

    def test_content_encoding_is_rejected_for_ranges(self):
        data = data_for(128 * 1024, seed=83)
        resource = Resource(data=data, etag='"encoded"', content_encoding="gzip")
        with TestServer({"/f.bin": resource}) as srv, tempfile.TemporaryDirectory() as td:
            proc = self.run_cdm(
                td,
                "init",
                srv.url("/f.bin"),
                "-o",
                "g.bin",
                "--block-size",
                "32KiB",
                check=False,
            )
            self.assertEqual(proc.returncode, 4)
            self.assertIn("Content-Encoding", proc.stderr)


class ExportEdgeTests(CliTestCase):
    def test_export_after_assembly_uses_output(self):
        data = data_for(256 * 1024, seed=73)
        with TestServer({"/f.bin": Resource(data=data, etag='"assembled"')}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "a.bin", "--block-size", "32KiB")
            self.run_cdm(td, "fetch", "a.bin")
            self.run_cdm(td, "assemble", "a.bin")
            self.assertFalse(os.path.exists(os.path.join(td, "a.bin.cdm", "data")))
            self.run_cdm(td, "export", "a.bin", "--to", "bundle")
            status = json.loads(
                self.run_cdm(td, "status", "bundle/a.bin", "--json").stdout
            )
            self.assertEqual(status["covered_bytes"], len(data))
            self.assertTrue(status["complete"])

    def test_status_by_output_name_after_assembly(self):
        data = data_for(64 * 1024, seed=101)
        with TestServer({"/f.bin": Resource(data=data, etag='"named"')}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "n.bin", "--block-size", "16KiB")
            self.run_cdm(td, "fetch", "n.bin")
            self.run_cdm(td, "assemble", "n.bin")
            report = json.loads(
                self.run_cdm(td, "status", "n.bin", "--json").stdout
            )
            self.assertTrue(report["output_exists"])
            self.assertTrue(report["complete"])
            self.assertEqual(report["manifest"], os.path.join(td, "n.bin.cdm", "state.json"))

    def test_binary_file_is_not_mistaken_for_manifest(self):
        with tempfile.TemporaryDirectory() as td:
            with open(os.path.join(td, "blob.bin"), "wb") as f:
                f.write(b"\xff\xfe\x00not json")
            proc = self.run_cdm(td, "status", "blob.bin", check=False)
            self.assertEqual(proc.returncode, 3)
            self.assertIn("manifest not found", proc.stderr)
            proc = self.run_cdm(td, "status", "blob.bin", "-m", "blob.bin", check=False)
            self.assertEqual(proc.returncode, 3)
            self.assertIn("not a UTF-8 JSON file", proc.stderr)

    def test_fetch_after_assembly_does_not_create_empty_part(self):
        data = data_for(128 * 1024, seed=89)
        with TestServer({"/f.bin": Resource(data=data, etag='"done"')}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "d.bin", "--block-size", "16KiB")
            self.run_cdm(td, "fetch", "d.bin")
            self.run_cdm(td, "assemble", "d.bin")
            output = self.run_cdm(td, "fetch", "d.bin")
            self.assertIn("Already assembled", output.stdout)
            self.assertFalse(os.path.exists(os.path.join(td, "d.bin.cdm", "data")))
            self.assert_output(td, "d.bin", data)
            again = json.loads(
                self.run_cdm(td, "assemble", "d.bin", "--json").stdout
            )
            self.assertTrue(again["already_assembled"])
            self.assert_output(td, "d.bin", data)

    def test_assemble_cleans_leftover_data_after_assembly(self):
        data = data_for(64 * 1024, seed=90)
        with TestServer({"/f.bin": Resource(data=data, etag='"leftover"')}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "l.bin", "--block-size", "16KiB")
            self.run_cdm(td, "fetch", "l.bin")
            self.run_cdm(td, "assemble", "l.bin")
            data_path = os.path.join(td, "l.bin.cdm", "data")
            self.assertFalse(os.path.exists(data_path))
            # Simulate a crash between recording the assembly and removing data.
            with open(data_path, "wb") as f:
                f.write(b"leftover")
            again = json.loads(
                self.run_cdm(td, "assemble", "l.bin", "--json").stdout
            )
            self.assertTrue(again["already_assembled"])
            self.assertFalse(os.path.exists(data_path))
            self.assert_output(td, "l.bin", data)

    def test_assemble_keep_data_is_idempotent(self):
        data = data_for(64 * 1024, seed=91)
        with TestServer({"/f.bin": Resource(data=data, etag='"keep"')}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "k.bin", "--block-size", "16KiB")
            self.run_cdm(td, "fetch", "k.bin")
            self.run_cdm(td, "assemble", "k.bin", "--keep-data")
            data_path = os.path.join(td, "k.bin.cdm", "data")
            self.assertEqual(os.path.getsize(data_path), len(data))
            again = json.loads(
                self.run_cdm(td, "assemble", "k.bin", "--json").stdout
            )
            self.assertTrue(again["already_assembled"])
            self.assertTrue(again["data_kept"])
            self.assertTrue(os.path.isfile(data_path))
            self.assert_output(td, "k.bin", data)

    def test_missing_part_discards_stale_progress(self):
        data = data_for(128 * 1024, seed=97)
        with TestServer({"/f.bin": Resource(data=data, etag='"stale"')}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "s.bin", "--block-size", "16KiB")
            self.run_cdm(td, "fetch", "s.bin", "--range", "0-16383")
            os.unlink(os.path.join(td, "s.bin.cdm", "data"))
            proc = self.run_cdm(td, "fetch", "s.bin")
            self.assertIn("discarding stale block progress", proc.stderr)
            self.run_cdm(td, "assemble", "s.bin")
            self.assert_output(td, "s.bin", data)

    def test_assemble_output_override_is_remembered(self):
        data = data_for(64 * 1024, seed=111)
        with TestServer({"/f.bin": Resource(data=data, etag='"override"')}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "orig.bin", "--block-size", "16KiB")
            self.run_cdm(td, "fetch", "orig.bin")
            self.run_cdm(td, "assemble", "orig.bin", "-o", "renamed.bin")
            self.assert_output(td, "renamed.bin", data)
            report = json.loads(
                self.run_cdm(td, "status", "orig.bin", "--json").stdout
            )
            self.assertEqual(report["output"], os.path.join(td, "renamed.bin"))
            self.assertTrue(report["output_exists"])
            again = self.run_cdm(td, "fetch", "orig.bin")
            self.assertIn("Already assembled", again.stdout)
            self.assertFalse(os.path.exists(os.path.join(td, "orig.bin.cdm", "data")))

    def test_export_uses_canonical_manifest_name(self):
        data = data_for(64 * 1024, seed=103)
        with TestServer({"/f.bin": Resource(data=data, etag='"canonical"')}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(
                td,
                "init",
                srv.url("/f.bin"),
                "-o",
                "c.bin",
                "-m",
                "state.json",
                "--block-size",
                "16KiB",
            )
            self.run_cdm(td, "fetch", "state.json")
            self.run_cdm(td, "export", "state.json", "--to", "bundle")
            self.assertTrue(
                os.path.isfile(os.path.join(td, "bundle", "c.bin.cdm", "state.json"))
            )
            report = json.loads(
                self.run_cdm(td, "status", "bundle", "--json").stdout
            )
            self.assertEqual(report["size"], len(data))

    def test_export_refuses_overwrite_without_force(self):
        data = data_for(64 * 1024, seed=79)
        with TestServer({"/f.bin": Resource(data=data, etag='"overwrite"')}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "o.bin", "--block-size", "16KiB")
            self.run_cdm(td, "fetch", "o.bin")
            self.run_cdm(td, "export", "o.bin", "--to", "bundle")
            proc = self.run_cdm(
                td, "export", "o.bin", "--to", "bundle", check=False
            )
            self.assertEqual(proc.returncode, 3)
            self.assertIn("already exists", proc.stderr)
            self.run_cdm(td, "export", "o.bin", "--to", "bundle", "--force")


if __name__ == "__main__":
    unittest.main()
