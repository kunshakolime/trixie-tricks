import hashlib
import json
import os
import tempfile
import unittest

from cdm.util import (
    atomic_write_json,
    filename_from_content_disposition,
    filename_from_url,
    hash_fd_range,
    parse_retry_after,
    parse_size,
    redact_url,
    safe_filename,
    split_url_credentials,
)


class UtilTests(unittest.TestCase):
    def test_parse_size(self):
        self.assertEqual(parse_size("1024"), 1024)
        self.assertEqual(parse_size("1KiB"), 1024)
        self.assertEqual(parse_size("1.5MiB"), 1572864)
        self.assertEqual(parse_size("2G"), 2_000_000_000)

    def test_redact(self):
        self.assertEqual(
            redact_url("https://user:secret@example.test/f?q=1"),
            "https://example.test/f?q=1",
        )
        clean, user, password = split_url_credentials("https://u:p@example.test/f")
        self.assertEqual(clean, "https://example.test/f")
        self.assertEqual((user, password), ("u", "p"))
        self.assertEqual(
            redact_url("http://u:p@[::1]:8080/f"),
            "http://[::1]:8080/f",
        )
        clean, user, password = split_url_credentials("http://u:p@[::1]:8080/f")
        self.assertEqual(clean, "http://[::1]:8080/f")

    def test_redact_tolerates_invalid_port(self):
        # urlsplit().port raises for a non-numeric port; redaction must not.
        self.assertEqual(
            redact_url("http://u:p@example.test:notaport/f"),
            "http://example.test/f",
        )
        clean, user, password = split_url_credentials(
            "http://u:p@example.test:notaport/f"
        )
        self.assertEqual(clean, "http://example.test/f")
        self.assertEqual((user, password), ("u", "p"))

    def test_safe_filename(self):
        self.assertEqual(safe_filename("../../etc/passwd"), "passwd")
        self.assertEqual(safe_filename("a\\b.txt"), "b.txt")
        self.assertEqual(safe_filename(".."), "download")
        self.assertEqual(
            filename_from_url("https://example.test/a%20b.bin?q=1"), "a b.bin"
        )

    def test_credentials_are_percent_decoded(self):
        clean, user, password = split_url_credentials(
            "https://u%40example.test:p%3Ay@example.test/f"
        )
        self.assertEqual(clean, "https://example.test/f")
        self.assertEqual(user, "u@example.test")
        self.assertEqual(password, "p:y")

    def test_content_disposition(self):
        self.assertEqual(
            filename_from_content_disposition('attachment; filename="hello.bin"'),
            "hello.bin",
        )
        self.assertEqual(
            filename_from_content_disposition("attachment; filename*=UTF-8''h%C3%A9llo.bin"),
            "héllo.bin",
        )

    def test_atomic_json_and_hash(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "x.json")
            atomic_write_json(path, {"b": 2, "a": 1})
            with open(path, encoding="utf-8") as f:
                self.assertEqual(json.load(f), {"a": 1, "b": 2})
            data_path = os.path.join(td, "data.bin")
            with open(data_path, "wb") as f:
                f.write(b"hello world")
            fd = os.open(data_path, os.O_RDONLY)
            try:
                self.assertEqual(
                    hash_fd_range(fd, 0, 5), hashlib.sha256(b"hello").hexdigest()
                )
            finally:
                os.close(fd)

    def test_retry_after(self):
        self.assertEqual(parse_retry_after("3"), 3.0)
        self.assertIsNone(parse_retry_after("not a date"))


if __name__ == "__main__":
    unittest.main()
