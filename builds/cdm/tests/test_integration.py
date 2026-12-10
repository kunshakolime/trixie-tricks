import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import unittest

from tests.server import Resource, TestServer

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE_ENV = os.environ.copy()
BASE_ENV["PYTHONPATH"] = REPO
for _name in (
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
):
    BASE_ENV.pop(_name, None)


def data_for(size: int, seed: int = 7) -> bytes:
    return random.Random(seed).randbytes(size)


class CliTestCase(unittest.TestCase):
    def run_cdm(self, cwd, *args, check=True, env=None):
        proc = subprocess.run(
            [sys.executable, "-m", "cdm", *args],
            cwd=cwd,
            env=env or BASE_ENV,
            text=True,
            capture_output=True,
            timeout=60,
        )
        if check and proc.returncode != 0:
            self.fail(
                f"cdm {' '.join(args)} failed with {proc.returncode}\n"
                f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
            )
        return proc

    def load_json(self, cwd, name):
        path = os.path.join(cwd, name)
        if not os.path.isfile(path):
            path = os.path.join(cwd, name + ".cdm", "state.json")
        with open(path, encoding="utf-8") as f:
            return json.load(f)

    def assert_output(self, td, name, expected):
        with open(os.path.join(td, name), "rb") as f:
            self.assertEqual(f.read(), expected)


class DownloadTests(CliTestCase):
    def test_init_derives_name_from_content_disposition(self):
        data = data_for(32 * 1024, seed=115)
        resource = Resource(
            data=data,
            etag='"named-init"',
            content_disposition='attachment; filename="header name.bin"',
        )
        with TestServer({"/download": resource}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/download"))
            manifest = self.load_json(td, "header name.bin")
            self.assertEqual(manifest["size"], len(data))
            self.assertTrue(manifest["output"].endswith("header name.bin"))

    def test_init_decodes_percent_escapes_in_url_name(self):
        data = data_for(32 * 1024, seed=117)
        with TestServer({"/a%20b.bin": Resource(data=data, etag='"url-name"')}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/a%20b.bin"))
            manifest = self.load_json(td, "a b.bin")
            self.assertTrue(manifest["output"].endswith("a b.bin"))

    def test_multi_stream_and_assemble(self):
        data = data_for(2 * 1024 * 1024)
        with TestServer({"/f.bin": Resource(data=data, etag='"v1"')}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "out.bin", "--block-size", "128KiB")
            manifest = self.load_json(td, "out.bin")
            self.assertEqual(manifest["block_count"], 16)
            self.run_cdm(td, "fetch", "out.bin", "--streams", "4")
            manifest = self.load_json(td, "out.bin")
            self.assertEqual(len(manifest["blocks"]), 16)
            self.assertTrue(all(b["state"] == "done" for b in manifest["blocks"].values()))
            get_ranges = [r for r in srv.origin_requests if r["method"] == "GET" and r["range"]]
            self.assertGreaterEqual(len(get_ranges), 4)
            self.run_cdm(td, "verify", "out.bin", "--whole")
            self.run_cdm(td, "assemble", "out.bin")
            self.assert_output(td, "out.bin", data)

    def test_partial_then_import_with_different_block_layout(self):
        data = data_for(3 * 1024 * 1024, seed=11)
        with TestServer({"/f.bin": Resource(data=data, etag='"layout"')}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "source.bin", "--block-size", "256KiB")
            self.run_cdm(td, "fetch", "source.bin", "--range", "0-1048575", "--streams", "3")
            os.makedirs(os.path.join(td, "other"))
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "other/target.bin", "--block-size", "64KiB")
            self.run_cdm(
                td,
                "import",
                "other/target.bin",
                "--from-manifest",
                "source.bin",
            )
            target = self.load_json(td, "other/target.bin")
            self.assertEqual(target["block_size"], 64 * 1024)
            status = self.run_cdm(td, "status", "other/target.bin", "--json")
            report = json.loads(status.stdout)
            self.assertEqual(report["covered_bytes"], 1024 * 1024)
            self.run_cdm(td, "fetch", "other/target.bin", "--streams", "4")
            self.run_cdm(td, "assemble", "other/target.bin")
            self.assert_output(td, "other/target.bin", data)

    def test_unaligned_fragments_import(self):
        data = data_for(64 * 1024, seed=13)
        with TestServer({"/f.bin": Resource(data=data, etag='"frag"')}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "a.bin", "--block-size", "8KiB")
            self.run_cdm(td, "fetch", "a.bin", "--range", "100-5000", "--streams", "2")
            source = self.load_json(td, "a.bin")
            self.assertEqual(source["blocks"]["0"]["state"], "partial")
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "b.bin", "--block-size", "4KiB")
            self.run_cdm(td, "import", "b.bin", "--from-manifest", "a.bin")
            status = json.loads(
                self.run_cdm(td, "status", "b.bin", "--json").stdout
            )
            self.assertEqual(status["covered_bytes"], 5001 - 100)
            self.run_cdm(td, "fetch", "b.bin", "--streams", "4")
            self.run_cdm(td, "assemble", "b.bin")
            self.assert_output(td, "b.bin", data)

    def test_export_bundle_moves_and_resumes(self):
        data = data_for(2 * 1024 * 1024, seed=17)
        with TestServer({"/f.bin": Resource(data=data, etag='"bundle"')}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "e.bin", "--block-size", "128KiB")
            self.run_cdm(td, "fetch", "e.bin", "--range", "0-1048575", "--streams", "3")
            self.run_cdm(td, "export", "e.bin", "--to", "bundle")
            self.assertTrue(os.path.isfile(os.path.join(td, "bundle", "e.bin.cdm", "README.cdm.txt")))
            os.makedirs(os.path.join(td, "machine2"))
            for name in os.listdir(os.path.join(td, "bundle")):
                shutil.move(
                    os.path.join(td, "bundle", name),
                    os.path.join(td, "machine2", name),
                )
            status = json.loads(
                self.run_cdm(td, "status", "machine2/e.bin", "--json").stdout
            )
            self.assertEqual(status["covered_bytes"], 1024 * 1024)
            self.run_cdm(td, "fetch", "machine2/e.bin", "--streams", "4")
            self.run_cdm(td, "assemble", "machine2/e.bin")
            self.assert_output(td, "machine2/e.bin", data)

    def test_range_file_and_suffix(self):
        data = data_for(1024 * 1024, seed=19)
        with TestServer({"/f.bin": Resource(data=data, etag='"ranges"')}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "r.bin", "--block-size", "128KiB")
            with open(os.path.join(td, "ranges.txt"), "w", encoding="utf-8") as f:
                f.write("# selected ranges\n0-131071\n-65536\n")
            self.run_cdm(
                td,
                "fetch",
                "r.bin",
                "--range-file",
                "ranges.txt",
                "--streams",
                "2",
            )
            status = json.loads(self.run_cdm(td, "status", "r.bin", "--json").stdout)
            self.assertIn([0, 131072], status["coverage_intervals"])
            self.assertIn([1024 * 1024 - 65536, 1024 * 1024], status["coverage_intervals"])
            self.run_cdm(td, "fetch", "r.bin", "--streams", "4")
            self.run_cdm(td, "assemble", "r.bin")
            self.assert_output(td, "r.bin", data)


class DefaultDownloadTests(CliTestCase):
    def test_one_command_download(self):
        data = data_for(512 * 1024, seed=119)
        with TestServer({"/f.bin": Resource(data=data, etag='"one"')}) as srv, tempfile.TemporaryDirectory() as td:
            proc = self.run_cdm(
                td,
                srv.url("/f.bin"),
                "-o",
                "one.bin",
                "--block-size",
                "64KiB",
                "--streams",
                "3",
            )
            self.assertIn("Assembled:", proc.stdout)
            self.assert_output(td, "one.bin", data)
            self.assertTrue(os.path.isfile(os.path.join(td, "one.bin.cdm", "state.json")))
            self.assertFalse(os.path.exists(os.path.join(td, "one.bin.cdm", "data")))

    def test_url_shorthand(self):
        data = data_for(256 * 1024, seed=121)
        with TestServer({"/f.bin": Resource(data=data, etag='"short"')}) as srv, tempfile.TemporaryDirectory() as td:
            proc = self.run_cdm(td, srv.url("/f.bin"), "-o", "short.bin")
            self.assertIn("Assembled:", proc.stdout)
            self.assert_output(td, "short.bin", data)

    def test_resume_partial_with_same_command(self):
        data = data_for(512 * 1024, seed=123)
        with TestServer({"/f.bin": Resource(data=data, etag='"resume"')}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(
                td,
                srv.url("/f.bin"),
                "-o",
                "r.bin",
                "--block-size",
                "32KiB",
                "--range",
                "0-131071",
            )
            self.assertFalse(os.path.exists(os.path.join(td, "r.bin")))
            status = json.loads(
                self.run_cdm(td, "status", "r.bin", "--json").stdout
            )
            self.assertEqual(status["covered_bytes"], 128 * 1024)
            proc = self.run_cdm(td, srv.url("/f.bin"), "-o", "r.bin")
            self.assertIn("Assembled:", proc.stdout)
            self.assert_output(td, "r.bin", data)

    def test_no_assemble_leaves_part_for_later(self):
        data = data_for(256 * 1024, seed=125)
        with TestServer({"/f.bin": Resource(data=data, etag='"later"')}) as srv, tempfile.TemporaryDirectory() as td:
            proc = self.run_cdm(
                td, srv.url("/f.bin"), "-o", "n.bin", "--no-assemble"
            )
            self.assertIn("cdm assemble", proc.stdout)
            self.assertFalse(os.path.exists(os.path.join(td, "n.bin")))
            self.assertTrue(os.path.isfile(os.path.join(td, "n.bin.cdm", "data")))
            self.run_cdm(td, "assemble", "n.bin")
            self.assert_output(td, "n.bin", data)

    def test_partial_range_does_not_assemble(self):
        data = data_for(256 * 1024, seed=127)
        with TestServer({"/f.bin": Resource(data=data, etag='"partial"')}) as srv, tempfile.TemporaryDirectory() as td:
            proc = self.run_cdm(
                td,
                srv.url("/f.bin"),
                "-o",
                "p.bin",
                "--block-size",
                "32KiB",
                "--range",
                "0-65535",
            )
            self.assertNotIn("Assembled:", proc.stdout)
            self.assertFalse(os.path.exists(os.path.join(td, "p.bin")))
            self.assertTrue(os.path.isfile(os.path.join(td, "p.bin.cdm", "data")))

    def test_force_overwrites_existing_output(self):
        data = data_for(128 * 1024, seed=129)
        with TestServer({"/f.bin": Resource(data=data, etag='"force"')}) as srv, tempfile.TemporaryDirectory() as td:
            with open(os.path.join(td, "out.bin"), "wb") as f:
                f.write(b"old contents")
            proc = self.run_cdm(
                td, srv.url("/f.bin"), "-o", "out.bin", check=False
            )
            self.assertEqual(proc.returncode, 3)
            self.assertIn("already exists", proc.stderr)
            self.run_cdm(td, srv.url("/f.bin"), "-o", "out.bin", "--force")
            self.assert_output(td, "out.bin", data)

    def test_download_json_includes_assemble_result(self):
        data = data_for(64 * 1024, seed=131)
        with TestServer({"/f.bin": Resource(data=data, etag='"json"')}) as srv, tempfile.TemporaryDirectory() as td:
            report = json.loads(
                self.run_cdm(
                    td,
                    srv.url("/f.bin"),
                    "-o",
                    "j.bin",
                    "--json",
                ).stdout
            )
            self.assertTrue(report["ok"])
            self.assertEqual(report["percent"], 100.0)
            self.assertIsNotNone(report["assemble_result"])
            self.assertEqual(report["assemble_result"]["output"], os.path.join(td, "j.bin"))


class SplitStitchTests(CliTestCase):
    def test_slice_halves_of_tiny_file_and_stitch(self):
        data = data_for(100, seed=133)
        with TestServer({"/f.bin": Resource(data=data, etag='"tiny"')}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, srv.url("/f.bin"), "-o", "whole.bin", "-r", "1/2")
            self.run_cdm(td, srv.url("/f.bin"), "-o", "whole.bin", "-r", "2/2")
            self.assertFalse(os.path.exists(os.path.join(td, "whole.bin")))
            self.assertTrue(os.path.isfile(os.path.join(td, "whole.bin.1of2.cdm", "state.json")))
            self.assertTrue(os.path.isfile(os.path.join(td, "whole.bin.2of2.cdm", "state.json")))
            self.assertTrue(os.path.isfile(os.path.join(td, "whole.bin.1of2.cdm", "data")))
            self.assertTrue(os.path.isfile(os.path.join(td, "whole.bin.2of2.cdm", "data")))
            proc = self.run_cdm(
                td,
                "stitch",
                "whole.bin.1of2",
                "whole.bin.2of2",
            )
            self.assertIn("Stitched:", proc.stdout)
            self.assert_output(td, "whole.bin", data)

    def test_url_shorthand_slice_without_output(self):
        data = data_for(100, seed=134)
        with TestServer({"/named.bin": Resource(data=data, etag='"noname"')}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, srv.url("/named.bin"), "-r", "1/3")
            self.run_cdm(td, srv.url("/named.bin"), "-r", "2/3")
            self.run_cdm(td, srv.url("/named.bin"), "-r", "3/3")
            self.assertTrue(os.path.isfile(os.path.join(td, "named.bin.1of3.cdm", "state.json")))
            self.assertTrue(os.path.isfile(os.path.join(td, "named.bin.3of3.cdm", "data")))
            self.assertFalse(os.path.exists(os.path.join(td, "named.bin")))
            self.run_cdm(
                td,
                "stitch",
                "named.bin.1of3",
                "named.bin.2of3",
                "named.bin.3of3",
            )
            self.assert_output(td, "named.bin", data)

    def test_slices_store_only_the_bytes_they_downloaded(self):
        data = data_for(256 * 1024, seed=138)
        with TestServer({"/compact.bin": Resource(data=data, etag='"compact"')}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, srv.url("/compact.bin"), "-r", "1/2", "--streams", "2")
            self.run_cdm(td, srv.url("/compact.bin"), "-r", "2/2", "--streams", "2")
            first = os.path.join(td, "compact.bin.1of2.cdm", "data")
            second = os.path.join(td, "compact.bin.2of2.cdm", "data")
            sizes = [os.path.getsize(first), os.path.getsize(second)]
            self.assertEqual(sizes, [len(data) // 2, len(data) // 2])
            self.assertEqual(sum(sizes), len(data))
            status = json.loads(
                self.run_cdm(td, "status", "compact.bin.1of2", "--json").stdout
            )
            self.assertEqual(status["data_size"], len(data) // 2)
            self.assertEqual(status["size"], len(data))
            self.run_cdm(td, "stitch", "compact.bin.1of2", "compact.bin.2of2")
            self.assert_output(td, "compact.bin", data)

    def test_stitch_again_after_assembly_is_idempotent(self):
        data = data_for(64 * 1024, seed=140)
        with TestServer({"/f.bin": Resource(data=data, etag='"again"')}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, srv.url("/f.bin"), "-o", "again.bin", "-r", "1/2")
            self.run_cdm(td, srv.url("/f.bin"), "-o", "again.bin", "-r", "2/2")
            self.run_cdm(td, "stitch", "again.bin.1of2", "again.bin.2of2")
            self.assertFalse(os.path.exists(os.path.join(td, "again.bin.1of2.cdm", "data")))
            self.run_cdm(td, "stitch", "again.bin.1of2", "again.bin.2of2", "--force")
            self.assertFalse(os.path.exists(os.path.join(td, "again.bin.1of2.cdm", "data")))
            self.assert_output(td, "again.bin", data)

    def test_percentage_ranges_cover_whole_file(self):
        data = data_for(1024 * 1024, seed=135)
        with TestServer({"/f.bin": Resource(data=data, etag='"pct"')}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "p.bin", "--block-size", "64KiB")
            self.run_cdm(td, "fetch", "p.bin", "--range", "0%-50%", "--streams", "2")
            status = json.loads(self.run_cdm(td, "status", "p.bin", "--json").stdout)
            self.assertEqual(status["covered_bytes"], 512 * 1024)
            self.run_cdm(td, "fetch", "p.bin", "--range", "50%-100%", "--streams", "2")
            self.run_cdm(td, "assemble", "p.bin")
            self.assert_output(td, "p.bin", data)

    def test_fetch_slice_then_stitch(self):
        data = data_for(300 * 1024, seed=137)
        with TestServer({"/f.bin": Resource(data=data, etag='"fetchslice"')}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "s.bin", "--block-size", "32KiB")
            self.run_cdm(td, "fetch", "s.bin", "--range", "1/2")
            self.run_cdm(td, "fetch", "s.bin", "--range", "2/2")
            self.run_cdm(td, "assemble", "s.bin")
            self.assert_output(td, "s.bin", data)

    def test_stitch_reports_incomplete_coverage(self):
        data = data_for(1024 * 1024, seed=139)
        with TestServer({"/f.bin": Resource(data=data, etag='"incomplete"')}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "i.bin", "--block-size", "64KiB")
            self.run_cdm(td, "fetch", "i.bin", "--range", "0-65535")
            proc = self.run_cdm(td, "stitch", "i.bin", check=False)
            self.assertEqual(proc.returncode, 3)
            self.assertIn("still missing", proc.stderr)


class ResilienceTests(CliTestCase):
    def test_retries_transient_500(self):
        data = data_for(1024 * 1024, seed=23)
        resource = Resource(data=data, etag='"retry"', fail_remaining=2, fail_status=500)
        with TestServer({"/f.bin": resource}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "t.bin", "--block-size", "128KiB")
            self.run_cdm(
                td,
                "fetch",
                "t.bin",
                "--streams",
                "2",
                "--retries",
                "3",
                "--retry-delay",
                "0",
            )
            self.run_cdm(td, "assemble", "t.bin")
            self.assert_output(td, "t.bin", data)

    def test_no_range_server_full_download(self):
        data = data_for(600 * 1024, seed=29)
        with TestServer({"/f.bin": Resource(data=data, accept_ranges=False)}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "n.bin")
            manifest = self.load_json(td, "n.bin")
            self.assertFalse(manifest["accept_ranges"])
            self.run_cdm(td, "fetch", "n.bin", "--streams", "4")
            self.run_cdm(td, "assemble", "n.bin")
            self.assert_output(td, "n.bin", data)

    def test_ignored_range_is_rejected(self):
        data = data_for(512 * 1024, seed=31)
        resource = Resource(data=data, etag='"lie"', accept_ranges=True, ignore_range=True)
        with TestServer({"/f.bin": resource}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "l.bin", "--block-size", "64KiB")
            manifest = self.load_json(td, "l.bin")
            self.assertTrue(manifest["accept_ranges"])
            proc = self.run_cdm(td, "fetch", "l.bin", "--streams", "2", check=False)
            self.assertEqual(proc.returncode, 3)
            self.assertIn("HTTP 200 instead of 206", proc.stderr)

    def test_validator_change_strict_and_restart(self):
        data = data_for(1024 * 1024, seed=37)
        resource = Resource(data=data, etag='"one"')
        with TestServer({"/f.bin": resource}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "v.bin", "--block-size", "128KiB")
            self.run_cdm(td, "fetch", "v.bin", "--range", "0-262143", "--streams", "2")
            resource.etag = '"two"'
            proc = self.run_cdm(td, "fetch", "v.bin", "--streams", "2", check=False)
            self.assertEqual(proc.returncode, 3)
            self.assertIn("ETag changed", proc.stderr)
            self.run_cdm(td, "fetch", "v.bin", "--streams", "2", "--restart")
            self.run_cdm(td, "assemble", "v.bin")
            self.assert_output(td, "v.bin", data)

    def test_last_modified_change_strict_and_restart(self):
        data = data_for(512 * 1024, seed=39)
        resource = Resource(
            data=data, etag=None, last_modified="Wed, 01 Jan 2025 00:00:00 GMT"
        )
        with TestServer({"/f.bin": resource}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "lm.bin", "--block-size", "64KiB")
            self.run_cdm(td, "fetch", "lm.bin", "--range", "0-131071", "--streams", "2")
            resource.last_modified = "Thu, 02 Jan 2025 00:00:00 GMT"
            proc = self.run_cdm(td, "fetch", "lm.bin", "--streams", "2", check=False)
            self.assertEqual(proc.returncode, 3)
            self.assertIn("Last-Modified changed", proc.stderr)
            self.run_cdm(td, "fetch", "lm.bin", "--streams", "2", "--restart")
            self.run_cdm(td, "assemble", "lm.bin")
            self.assert_output(td, "lm.bin", data)

    def test_size_change_requires_restart(self):
        data = data_for(256 * 1024, seed=40)
        resource = Resource(data=data[: 128 * 1024], etag='"size-one"')
        with TestServer({"/f.bin": resource}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "sz.bin", "--block-size", "32KiB")
            self.run_cdm(td, "fetch", "sz.bin", "--range", "0-65535")
            resource.data = data
            resource.etag = '"size-two"'
            proc = self.run_cdm(td, "fetch", "sz.bin", check=False)
            self.assertEqual(proc.returncode, 3)
            self.assertIn("size changed", proc.stderr)
            self.run_cdm(td, "fetch", "sz.bin", "--restart")
            self.run_cdm(td, "assemble", "sz.bin")
            self.assert_output(td, "sz.bin", data)

    def test_import_refuses_wrong_validator_and_bad_source(self):
        data = data_for(512 * 1024, seed=41)
        resource = Resource(data=data, etag='"source"')
        with TestServer({"/f.bin": resource}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "s.bin", "--block-size", "64KiB")
            self.run_cdm(td, "fetch", "s.bin", "--range", "0-131071", "--streams", "2")
            resource.etag = '"target"'
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "t.bin", "--block-size", "32KiB")
            proc = self.run_cdm(
                td,
                "import",
                "t.bin",
                "--from-manifest",
                "s.bin",
                check=False,
            )
            self.assertEqual(proc.returncode, 3)
            self.assertIn("ETag differs", proc.stderr)
            # Force lets the bytes through, then the target can finish normally.
            self.run_cdm(
                td,
                "import",
                "t.bin",
                "--from-manifest",
                "s.bin",
                "--force",
            )
            self.run_cdm(td, "fetch", "t.bin", "--streams", "2")
            self.run_cdm(td, "assemble", "t.bin")
            self.assert_output(td, "t.bin", data)

    def test_corrupt_source_part_is_rejected(self):
        data = data_for(256 * 1024, seed=43)
        with TestServer({"/f.bin": Resource(data=data, etag='"corrupt"')}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "s.bin", "--block-size", "32KiB")
            self.run_cdm(td, "fetch", "s.bin", "--range", "0-65535", "--streams", "2")
            part = os.path.join(td, "s.bin.cdm", "data")
            with open(part, "r+b") as f:
                f.seek(10)
                byte = f.read(1)
                f.seek(10)
                f.write(bytes([byte[0] ^ 0xFF]))
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "t.bin", "--block-size", "16KiB")
            proc = self.run_cdm(
                td,
                "import",
                "t.bin",
                "--from-manifest",
                "s.bin",
                check=False,
            )
            self.assertEqual(proc.returncode, 5)
            self.assertIn("mismatch", proc.stderr.lower())


class ProxyTests(CliTestCase):
    def test_explicit_proxy_overrides_no_proxy_environment(self):
        data = data_for(1024 * 1024, seed=47)
        env = dict(BASE_ENV)
        env["no_proxy"] = "127.0.0.1,localhost"
        env["NO_PROXY"] = "127.0.0.1,localhost"
        with TestServer({"/f.bin": Resource(data=data, etag='"proxy"')}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "p.bin", "--block-size", "128KiB")
            before = len(srv.proxy_requests)
            self.run_cdm(
                td,
                "fetch",
                "p.bin",
                "--streams",
                "2",
                "--proxy",
                srv.proxy_url,
                env=env,
            )
            self.assertGreater(len(srv.proxy_requests) - before, 0)
            self.run_cdm(td, "assemble", "p.bin")
            self.assert_output(td, "p.bin", data)

    def test_direct_streams_ignore_environment_proxy(self):
        data = data_for(512 * 1024, seed=51)
        env = dict(BASE_ENV)
        env["http_proxy"] = "http://127.0.0.1:1"
        env["HTTP_PROXY"] = "http://127.0.0.1:1"
        env["all_proxy"] = "http://127.0.0.1:1"
        env["no_proxy"] = ""
        env["NO_PROXY"] = ""
        with TestServer({"/f.bin": Resource(data=data, etag='"direct"')}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "d.bin", "--block-size", "64KiB", env=env)
            self.run_cdm(td, "fetch", "d.bin", "--streams", "2", env=env)
            self.run_cdm(td, "assemble", "d.bin")
            self.assert_output(td, "d.bin", data)

    def test_stream_pinning_splits_direct_and_proxy(self):
        data = data_for(1024 * 1024, seed=53)
        resource = Resource(data=data, etag='"pin"', delay=0.01)
        with TestServer({"/f.bin": resource}) as srv, tempfile.TemporaryDirectory() as td:
            self.run_cdm(td, "init", srv.url("/f.bin"), "-o", "s.bin", "--block-size", "128KiB")
            before = len(srv.proxy_requests)
            self.run_cdm(
                td,
                "fetch",
                "s.bin",
                "--streams",
                "2",
                "--task-size",
                "128KiB",
                "--stream-proxy",
                "0=direct",
                "--stream-proxy",
                f"1={srv.proxy_url}",
            )
            self.assertGreater(len(srv.proxy_requests) - before, 0)
            manifest = self.load_json(td, "s.bin")
            self.assertEqual(manifest["streams"][0]["proxy"], "direct")
            self.assertNotEqual(manifest["streams"][1]["proxy"], "direct")
            self.run_cdm(td, "assemble", "s.bin")
            self.assert_output(td, "s.bin", data)


if __name__ == "__main__":
    unittest.main()
