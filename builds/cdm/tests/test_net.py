import unittest

from cdm.net import Proxy
from cdm.util import UsageError


class ProxyParsingTests(unittest.TestCase):
    def test_direct_aliases(self):
        for spec in ("", "direct", "DIRECT", "none", "off", "-", "  direct  "):
            self.assertTrue(Proxy.parse(spec).is_direct, spec)

    def test_scheme_and_port_are_preserved(self):
        proxy = Proxy.parse("https://proxy.example.test:8443")
        self.assertEqual(proxy.kind, "https")
        self.assertEqual(proxy.url, "https://proxy.example.test:8443")
        self.assertIsNone(proxy.username)

    def test_missing_scheme_defaults_to_http(self):
        proxy = Proxy.parse("proxy.example.test:3128")
        self.assertEqual(proxy.kind, "http")
        self.assertEqual(proxy.url, "http://proxy.example.test:3128")

    def test_credentials_are_split_and_decoded(self):
        proxy = Proxy.parse("socks5h://u%40x:p%3Ay@[::1]:1080")
        self.assertEqual(proxy.kind, "socks5h")
        self.assertEqual(proxy.url, "socks5h://[::1]:1080")
        self.assertEqual(proxy.username, "u@x")
        self.assertEqual(proxy.password, "p:y")
        self.assertNotIn("u@x", proxy.display)
        self.assertNotIn("p:y", proxy.display)

    def test_bad_ports_and_schemes_are_rejected(self):
        with self.assertRaises(UsageError):
            Proxy.parse("http://proxy.example.test:notaport")
        with self.assertRaises(UsageError):
            Proxy.parse("ftp://proxy.example.test:21")
        with self.assertRaises(UsageError):
            Proxy.parse("http:///nohost")
