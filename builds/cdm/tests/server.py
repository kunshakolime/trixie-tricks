"""Small range-capable HTTP origin and an HTTP forward proxy for tests."""

from __future__ import annotations

import http.client
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit


@dataclass
class Resource:
    data: bytes
    etag: str | None = '"v1"'
    last_modified: str | None = "Wed, 01 Jan 2025 00:00:00 GMT"
    accept_ranges: bool = True
    content_disposition: str | None = None
    content_encoding: str | None = None
    ignore_range: bool = False
    no_head: bool = False
    fail_remaining: int = 0
    fail_status: int = 500
    delay: float = 0.0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def headers(self) -> dict[str, str]:
        headers = {
            "Content-Length": str(len(self.data)),
            "Content-Type": "application/octet-stream",
        }
        if self.accept_ranges:
            headers["Accept-Ranges"] = "bytes"
        if self.etag:
            headers["ETag"] = self.etag
        if self.last_modified:
            headers["Last-Modified"] = self.last_modified
        if self.content_disposition:
            headers["Content-Disposition"] = self.content_disposition
        if self.content_encoding:
            headers["Content-Encoding"] = self.content_encoding
        return headers


class OriginHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    @property
    def resources(self) -> dict[str, Resource]:
        return self.server.resources  # type: ignore[attr-defined]

    @property
    def requests(self) -> list[dict]:
        return self.server.requests  # type: ignore[attr-defined]

    def _resource(self) -> Resource | None:
        path = urlsplit(self.path).path
        return self.resources.get(path)

    def do_HEAD(self):
        resource = self._resource()
        self.requests.append({"method": "HEAD", "path": self.path, "range": None})
        if resource is None:
            self.send_error(404)
            return
        if resource.no_head:
            self.send_error(405)
            return
        self.send_response(200)
        for key, value in resource.headers().items():
            self.send_header(key, value)
        self.end_headers()

    def do_GET(self):
        resource = self._resource()
        range_header = self.headers.get("Range")
        self.requests.append({"method": "GET", "path": self.path, "range": range_header})
        if resource is None:
            self.send_error(404)
            return
        if resource.delay:
            time.sleep(resource.delay)
        with resource.lock:
            if resource.fail_remaining > 0:
                resource.fail_remaining -= 1
                body = b"temporary failure"
                self.send_response(resource.fail_status)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Retry-After", "0")
                self.end_headers()
                self.wfile.write(body)
                return

        if range_header and resource.accept_ranges and not resource.ignore_range:
            if_range = self.headers.get("If-Range")
            if if_range and if_range not in (resource.etag, resource.last_modified):
                # Validator changed: RFC says return the full representation.
                self._send_full(resource)
                return
            parsed = _parse_range(range_header, len(resource.data))
            if parsed is None:
                body = b""
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{len(resource.data)}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            start, end = parsed
            body = resource.data[start : end + 1]
            self.send_response(206)
            for key, value in resource.headers().items():
                if key.lower() == "content-length":
                    continue
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(resource.data)}")
            self.end_headers()
            self.wfile.write(body)
            return
        self._send_full(resource)

    def _send_full(self, resource: Resource):
        self.send_response(200)
        for key, value in resource.headers().items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(resource.data)


def _parse_range(header: str, size: int) -> tuple[int, int] | None:
    header = header.strip()
    if not header.lower().startswith("bytes="):
        return None
    spec = header[6:].split(",", 1)[0].strip()
    if "-" not in spec:
        return None
    first, last = spec.split("-", 1)
    if first == "":
        suffix = int(last)
        if suffix <= 0:
            return None
        return max(0, size - suffix), size - 1
    start = int(first)
    end = size - 1 if last == "" else min(int(last), size - 1)
    if start >= size or end < start:
        return None
    return start, end


class ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    @property
    def requests(self) -> list[dict]:
        return self.server.requests  # type: ignore[attr-defined]

    def do_HEAD(self):
        self._forward("HEAD")

    def do_GET(self):
        self._forward("GET")

    def _forward(self, method: str):
        self.requests.append({"method": method, "path": self.path})
        parts = urlsplit(self.path)
        if not parts.hostname:
            self.send_error(400, "proxy expects an absolute URI")
            return
        port = parts.port or (443 if parts.scheme == "https" else 80)
        conn = http.client.HTTPConnection(parts.hostname, port, timeout=10)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        headers = {}
        for name in ("Range", "If-Range", "Accept-Encoding", "User-Agent", "Authorization"):
            value = self.headers.get(name)
            if value:
                headers[name] = value
        try:
            conn.request(method, path, headers=headers)
            response = conn.getresponse()
            body = response.read()
            self.send_response(response.status, response.reason)
            origin_length = response.getheader("Content-Length")
            for key, value in response.getheaders():
                if key.lower() in ("transfer-encoding", "connection"):
                    continue
                if key.lower() == "content-length":
                    continue
                self.send_header(key, value)
            if method == "HEAD":
                self.send_header("Content-Length", origin_length or "0")
            else:
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if method != "HEAD":
                self.wfile.write(body)
        except OSError as exc:
            self.send_error(502, str(exc))
        finally:
            conn.close()


class QuietThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        # Clients intentionally abort 200 responses during range probing.
        return


class TestServer:
    def __init__(self, resources: dict[str, Resource]):
        self.resources = resources
        self.origin = QuietThreadingHTTPServer(("127.0.0.1", 0), OriginHandler)
        self.origin.resources = self.resources  # type: ignore[attr-defined]
        self.origin.requests = []  # type: ignore[attr-defined]
        self.proxy = QuietThreadingHTTPServer(("127.0.0.1", 0), ProxyHandler)
        self.proxy.requests = []  # type: ignore[attr-defined]
        self._threads = []

    @property
    def origin_requests(self) -> list[dict]:
        return self.origin.requests  # type: ignore[attr-defined]

    @property
    def proxy_requests(self) -> list[dict]:
        return self.proxy.requests  # type: ignore[attr-defined]

    @property
    def base_url(self) -> str:
        host, port = self.origin.server_address
        return f"http://{host}:{port}"

    @property
    def proxy_url(self) -> str:
        host, port = self.proxy.server_address
        return f"http://{host}:{port}"

    def url(self, path: str) -> str:
        return self.base_url + path

    def start(self):
        for server in (self.origin, self.proxy):
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self._threads.append(thread)
        return self

    def stop(self):
        for server in (self.origin, self.proxy):
            server.shutdown()
            server.server_close()
        for thread in self._threads:
            thread.join(timeout=2)

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc, tb):
        self.stop()
