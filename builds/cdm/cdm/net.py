"""pycurl-backed HTTP probing and range transfers."""

from __future__ import annotations

import dataclasses
import re
import time
from typing import Callable, Iterable
from urllib.parse import unquote, urlsplit

import pycurl

from .util import (
    NetworkError,
    StateError,
    UsageError,
    parse_retry_after,
    redact_url,
)

_CONTENT_RANGE_RE = re.compile(r"^\s*bytes\s+(\d+)-(\d+)/(\d+|\*)\s*$", re.I)


class TransferError(NetworkError):
    def __init__(
        self,
        message: str,
        *,
        transient: bool = False,
        status: int | None = None,
        headers: dict[str, list[str]] | None = None,
        retry_after: float | None = None,
    ):
        super().__init__(message)
        self.transient = transient
        self.status = status
        self.headers = headers or {}
        self.retry_after = retry_after


class RangeError(TransferError):
    pass


class RangeNotSatisfiable(TransferError):
    pass


class Cancelled(NetworkError):
    exit_code = 130


class ValidatorMismatch(StateError):
    pass


@dataclasses.dataclass(frozen=True)
class Proxy:
    """A normalized proxy, optionally with credentials kept out of the URL."""

    url: str
    kind: str = "direct"
    username: str | None = None
    password: str | None = None

    @property
    def is_direct(self) -> bool:
        return self.kind == "direct"

    @property
    def display(self) -> str:
        return "direct" if self.is_direct else redact_url(self.url)

    def without_credentials(self) -> "Proxy":
        return Proxy(self.url, self.kind, None, None)

    @classmethod
    def direct(cls) -> "Proxy":
        return cls("", "direct")

    @classmethod
    def parse(cls, spec: str) -> "Proxy":
        spec = (spec or "").strip()
        if spec.lower() in ("", "direct", "none", "off", "-"):
            return cls.direct()
        if "://" not in spec:
            spec = "http://" + spec
        try:
            parts = urlsplit(spec)
        except ValueError as exc:
            raise UsageError(f"invalid proxy URL: {spec!r}") from exc
        scheme = (parts.scheme or "http").lower()
        if scheme not in ("http", "https", "socks4", "socks4a", "socks5", "socks5h"):
            raise UsageError(
                f"unsupported proxy scheme {scheme!r}; use http, https, socks4, socks4a, socks5, or socks5h"
            )
        if not parts.hostname:
            raise UsageError(f"proxy URL has no host: {spec!r}")
        try:
            port = parts.port
        except ValueError as exc:
            raise UsageError(f"invalid proxy port: {spec!r}") from exc
        username = unquote(parts.username) if parts.username is not None else None
        password = unquote(parts.password) if parts.password is not None else None
        host = parts.hostname
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        if port is not None:
            host = f"{host}:{port}"
        clean = f"{scheme}://{host}"
        kind = {
            "http": "http",
            "https": "https",
            "socks4": "socks4",
            "socks4a": "socks4a",
            "socks5": "socks5",
            "socks5h": "socks5h",
        }[scheme]
        return cls(clean, kind, username, password)

    def apply(self, curl: pycurl.Curl) -> None:
        if self.is_direct:
            # Explicitly override http_proxy/https_proxy/all_proxy from the environment.
            curl.setopt(pycurl.PROXY, "")
            return
        curl.setopt(pycurl.PROXY, self.url)
        # An explicit per-stream proxy must win over no_proxy/http_proxy env vars.
        if hasattr(pycurl, "NOPROXY"):
            curl.setopt(pycurl.NOPROXY, "")
        if self.kind != "https":
            proxy_type = {
                "http": pycurl.PROXYTYPE_HTTP,
                "socks4": pycurl.PROXYTYPE_SOCKS4,
                "socks4a": getattr(pycurl, "PROXYTYPE_SOCKS4A", pycurl.PROXYTYPE_SOCKS4),
                "socks5": pycurl.PROXYTYPE_SOCKS5,
                "socks5h": pycurl.PROXYTYPE_SOCKS5_HOSTNAME,
            }[self.kind]
            curl.setopt(pycurl.PROXYTYPE, proxy_type)
        # For https:// proxies let libcurl infer CURLPROXY_HTTPS from the URL;
        # older pycurl builds do not expose PROXYTYPE_HTTPS.
        if self.username is not None:
            # Prefer the split options so a colon in either credential is not
            # mistaken for the username/password separator.
            if hasattr(pycurl, "PROXYUSERNAME"):
                curl.setopt(pycurl.PROXYUSERNAME, self.username)
                curl.setopt(pycurl.PROXYPASSWORD, self.password or "")
            else:  # pragma: no cover - very old pycurl
                curl.setopt(pycurl.PROXYUSERPWD, f"{self.username}:{self.password or ''}")


@dataclasses.dataclass
class RequestOptions:
    user_agent: str = "cdm/0.1 (+libcurl)"
    userpwd: str | None = None
    headers: list[str] = dataclasses.field(default_factory=list)
    insecure: bool = False
    connect_timeout: float = 30.0
    timeout: float = 0.0
    low_speed_limit: int = 0
    low_speed_time: float = 0.0
    max_speed: int = 0
    ipv4: bool = False
    ipv6: bool = False
    follow: bool = True
    max_redirs: int = 10
    verbose: bool = False


@dataclasses.dataclass
class ProbeResult:
    size: int
    accept_ranges: bool
    final_url: str
    etag: str | None
    last_modified: str | None
    content_type: str | None
    content_disposition: str | None
    status: int
    headers: dict[str, list[str]]


@dataclasses.dataclass
class TransferResult:
    status: int
    final_url: str
    headers: dict[str, list[str]]
    bytes_received: int
    etag: str | None
    last_modified: str | None
    content_range: tuple[int, int, int] | None
    elapsed: float
    segments: list[tuple[int, int, int, str]] = dataclasses.field(default_factory=list)


class HeaderCollector:
    def __init__(self) -> None:
        self.headers: dict[str, list[str]] = {}
        self.status: int | None = None
        self.reason: str = ""

    def feed(self, data: bytes) -> None:
        text = data.decode("iso-8859-1", "replace")
        if text.startswith("HTTP/"):
            # A redirect or the final response starts a fresh header block.
            self.headers = {}
            parts = text.rstrip("\r\n").split(None, 2)
            if len(parts) >= 2 and parts[1].isdigit():
                self.status = int(parts[1])
                self.reason = parts[2] if len(parts) > 2 else ""
            else:
                self.status = None
            return
        if ":" not in text:
            return
        name, value = text.split(":", 1)
        name = name.strip().lower()
        value = value.strip()
        self.headers.setdefault(name, []).append(value)

    def get(self, name: str) -> str | None:
        values = self.headers.get(name.lower())
        return values[-1] if values else None


def apply_common_options(curl: pycurl.Curl, opts: RequestOptions, proxy: Proxy) -> None:
    curl.setopt(pycurl.NOSIGNAL, 1)
    curl.setopt(pycurl.TCP_KEEPALIVE, 1)
    curl.setopt(pycurl.USERAGENT, opts.user_agent)
    curl.setopt(pycurl.FOLLOWLOCATION, 1 if opts.follow else 0)
    curl.setopt(pycurl.MAXREDIRS, opts.max_redirs)
    curl.setopt(pycurl.CONNECTTIMEOUT_MS, max(1, int(opts.connect_timeout * 1000)))
    if opts.timeout > 0:
        curl.setopt(pycurl.TIMEOUT_MS, max(1, int(opts.timeout * 1000)))
    if opts.low_speed_limit > 0 and opts.low_speed_time > 0:
        curl.setopt(pycurl.LOW_SPEED_LIMIT, opts.low_speed_limit)
        curl.setopt(pycurl.LOW_SPEED_TIME, max(1, int(opts.low_speed_time)))
    if opts.max_speed > 0:
        curl.setopt(pycurl.MAX_RECV_SPEED_LARGE, opts.max_speed)
    if opts.userpwd:
        curl.setopt(pycurl.USERPWD, opts.userpwd)
    curl.setopt(pycurl.SSL_VERIFYPEER, 0 if opts.insecure else 1)
    curl.setopt(pycurl.SSL_VERIFYHOST, 0 if opts.insecure else 2)
    if opts.insecure:
        # --insecure should cover the TLS hop to an https:// proxy as well.
        if hasattr(pycurl, "PROXY_SSL_VERIFYPEER"):
            curl.setopt(pycurl.PROXY_SSL_VERIFYPEER, 0)
        if hasattr(pycurl, "PROXY_SSL_VERIFYHOST"):
            curl.setopt(pycurl.PROXY_SSL_VERIFYHOST, 0)
    if opts.ipv4:
        curl.setopt(pycurl.IPRESOLVE, pycurl.IPRESOLVE_V4)
    elif opts.ipv6:
        curl.setopt(pycurl.IPRESOLVE, pycurl.IPRESOLVE_V6)
    if opts.verbose:
        curl.setopt(pycurl.VERBOSE, 1)
    proxy.apply(curl)
    # Do not set CURLOPT_ACCEPT_ENCODING: we send "Accept-Encoding: identity"
    # explicitly so byte ranges and Content-Length remain meaningful.


def _sanitize_header(value: str) -> tuple[str, str]:
    if "\r" in value or "\n" in value or "\x00" in value:
        raise UsageError("header values may not contain newlines")
    if ":" not in value:
        raise UsageError(f"invalid header (expected 'Name: value'): {value!r}")
    name, val = value.split(":", 1)
    name = name.strip()
    if not name or any(ch.isspace() for ch in name):
        raise UsageError(f"invalid header name: {name!r}")
    return name, val.strip()


def build_headers(opts: RequestOptions, internal: Iterable[str] = ()) -> list[str]:
    """Return curl header lines.

    User headers cannot override Range/If-Range/Accept-Encoding/User-Agent;
    *internal* headers are trusted and appended after filtering.
    """
    controlled = {"range", "if-range", "accept-encoding", "user-agent"}
    lines: list[str] = []
    for raw in opts.headers:
        if not raw:
            continue
        name, val = _sanitize_header(raw)
        if name.lower() in controlled:
            continue
        lines.append(f"{name}: {val}")
    for raw in internal:
        if not raw:
            continue
        name, val = _sanitize_header(raw)
        lines.append(f"{name}: {val}")
    lines.append("Accept-Encoding: identity")
    return lines


def _install_progress(curl: pycurl.Curl, cancel_event) -> None:
    if cancel_event is None:
        return
    if hasattr(pycurl, "NOPROGRESS"):
        curl.setopt(pycurl.NOPROGRESS, 0)

    def progress(dltotal, dlnow, ultotal, ulnow):
        return 1 if cancel_event.is_set() else 0

    curl.setopt(pycurl.PROGRESSFUNCTION, progress)


def _curl_error_transient(code: int) -> bool:
    """Classify libcurl transfer errors that are worth retrying."""
    # DNS/connect/timeout/partial/SSL-handshake/server-side/http2 noise.
    return code in (6, 7, 16, 18, 28, 35, 52, 55, 56, 92)


# Errors that mean the host/scheme/proxy/TLS setup is wrong, not merely that
# HEAD is unsupported.  The probe reports these instead of trying a GET.
_FATAL_PROBE_CODES = {
    1,   # unsupported protocol
    3,   # URL malformed
    5,   # could not resolve proxy
    6,   # could not resolve host
    7,   # failed to connect
    35,  # TLS handshake failed
    51,  # peer certificate or fingerprint rejected
    58,  # local client certificate problem
    60,  # TLS certificate verification failed
    64,  # FTP SSL level failed
    66,  # SSL engine initialization failed
    77,  # CA certificate problem
    80,  # SSL shutdown failed
    83,  # issuer check failed
}


def _proxy_error_message(exc: pycurl.error) -> str:
    code = exc.args[0] if exc.args else 0
    message = exc.args[1] if len(exc.args) > 1 else str(exc)
    names = {
        5: "could not resolve proxy",
        6: "could not resolve host",
        7: "failed to connect",
        18: "partial transfer",
        23: "write callback aborted",
        28: "operation timed out",
        35: "TLS handshake failed",
        52: "empty server reply",
        55: "send error",
        56: "receive error",
        60: "TLS certificate verification failed",
        92: "HTTP/2 stream error",
    }
    return f"{names.get(code, 'curl error')} ({code}): {message}"


def probe(url: str, *, proxy: Proxy, opts: RequestOptions) -> ProbeResult:
    """Determine size, range support, and validators with HEAD plus a 0-0 GET."""
    head = _probe_head(url, proxy=proxy, opts=opts)
    if (
        head is not None
        and head["size"] is not None
        and _accepts_ranges(head["headers"])
        and head["status"] in range(200, 300)
    ):
        _reject_content_encoding_headers(head["headers"])
        return ProbeResult(
            size=head["size"],
            accept_ranges=True,
            final_url=head["final_url"],
            etag=head["etag"],
            last_modified=head["last_modified"],
            content_type=head["content_type"],
            content_disposition=head["content_disposition"],
            status=head["status"],
            headers=head["headers"],
        )

    ranged: ProbeResult | None = None
    ranged_error: TransferError | None = None
    try:
        ranged = _probe_get_zero(url, proxy=proxy, opts=opts)
    except TransferError as exc:
        ranged_error = exc
    if ranged is not None:
        return ranged
    if head is not None and head["size"] is not None and head["status"] in range(200, 300):
        _reject_content_encoding_headers(head["headers"])
        return ProbeResult(
            size=head["size"],
            accept_ranges=False,
            final_url=head["final_url"],
            etag=head["etag"],
            last_modified=head["last_modified"],
            content_type=head["content_type"],
            content_disposition=head["content_disposition"],
            status=head["status"],
            headers=head["headers"],
        )
    if ranged_error is not None:
        raise ranged_error
    raise TransferError(f"could not determine size of {redact_url(url)}", transient=False)


def _probe_head(url: str, *, proxy: Proxy, opts: RequestOptions) -> dict | None:
    curl = pycurl.Curl()
    collector = HeaderCollector()
    callback_error: list[BaseException] = []
    try:
        apply_common_options(curl, opts, proxy)
        curl.setopt(pycurl.URL, url)
        curl.setopt(pycurl.NOBODY, 1)
        curl.setopt(pycurl.HTTPHEADER, build_headers(opts))
        curl.setopt(pycurl.HEADERFUNCTION, _make_header_callback(collector, callback_error))
        curl.setopt(pycurl.WRITEFUNCTION, lambda data: len(data))
        try:
            curl.perform()
        except pycurl.error as exc:
            if callback_error:
                raise callback_error[0]
            # A rejected HEAD usually arrives as an HTTP status, not a curl
            # error.  Propagate host/proxy/TLS failures so the user sees the
            # real reason; fall back to the ranged GET for server-side quirks
            # such as an empty reply to HEAD.
            code = exc.args[0] if exc.args else 0
            if code not in _FATAL_PROBE_CODES:
                return None
            raise TransferError(
                _proxy_error_message(exc), transient=_curl_error_transient(code), status=None
            ) from exc
        status = int(curl.getinfo(pycurl.RESPONSE_CODE))
        effective = str(curl.getinfo(pycurl.EFFECTIVE_URL))
        size = _header_size(collector)
        return {
            "status": status,
            "final_url": effective,
            "size": size,
            "headers": collector.headers,
            "etag": collector.get("etag"),
            "last_modified": collector.get("last-modified"),
            "content_type": collector.get("content-type"),
            "content_disposition": collector.get("content-disposition"),
        }
    finally:
        curl.close()


def _probe_get_zero(url: str, *, proxy: Proxy, opts: RequestOptions) -> ProbeResult | None:
    curl = pycurl.Curl()
    collector = HeaderCollector()
    callback_error: list[BaseException] = []
    aborted = {"value": False}

    def write(data: bytes) -> int:
        if collector.status == 200:
            # The server ignored Range; stop before downloading the whole file.
            aborted["value"] = True
            return 0
        return len(data)

    try:
        apply_common_options(curl, opts, proxy)
        curl.setopt(pycurl.URL, url)
        curl.setopt(pycurl.RANGE, "0-0")
        curl.setopt(pycurl.HTTPHEADER, build_headers(opts))
        curl.setopt(pycurl.HEADERFUNCTION, _make_header_callback(collector, callback_error))
        curl.setopt(pycurl.WRITEFUNCTION, write)
        try:
            curl.perform()
        except pycurl.error as exc:
            if callback_error:
                raise callback_error[0]
            if not aborted["value"]:
                code = exc.args[0] if exc.args else 0
                # A 416 on an empty file is still a valid range response.
                status = int(curl.getinfo(pycurl.RESPONSE_CODE))
                if status == 416:
                    pass
                elif code == 33:
                    # libcurl thinks the server does not support ranges; let
                    # the HEAD fallback decide.
                    return None
                else:
                    raise TransferError(
                        _proxy_error_message(exc),
                        transient=_curl_error_transient(code),
                    ) from exc
        status = int(curl.getinfo(pycurl.RESPONSE_CODE))
        effective = str(curl.getinfo(pycurl.EFFECTIVE_URL))
        headers = collector.headers

        if status == 416:
            cr = headers.get("content-range", [""])[-1]
            m = re.match(r"^\s*bytes\s+\*/(\d+)\s*$", cr, re.I)
            if m:
                return ProbeResult(
                    size=int(m.group(1)),
                    accept_ranges=True,
                    final_url=effective,
                    etag=collector.get("etag"),
                    last_modified=collector.get("last-modified"),
                    content_type=collector.get("content-type"),
                    content_disposition=collector.get("content-disposition"),
                    status=status,
                    headers=headers,
                )
            return None

        if status == 206:
            parsed = parse_content_range(collector.get("content-range"))
            if parsed is None:
                return None
            start, end, total = parsed
            if start != 0 or end != 0:
                return None
            _reject_content_encoding(collector)
            return ProbeResult(
                size=total,
                accept_ranges=True,
                final_url=effective,
                etag=collector.get("etag"),
                last_modified=collector.get("last-modified"),
                content_type=collector.get("content-type"),
                content_disposition=collector.get("content-disposition"),
                status=status,
                headers=headers,
            )

        if status == 200:
            _reject_content_encoding(collector)
            size = _header_size(collector)
            if size is None:
                return None
            return ProbeResult(
                size=size,
                accept_ranges=False,
                final_url=effective,
                etag=collector.get("etag"),
                last_modified=collector.get("last-modified"),
                content_type=collector.get("content-type"),
                content_disposition=collector.get("content-disposition"),
                status=status,
                headers=headers,
            )
        if status >= 400:
            raise TransferError(
                f"HTTP {status} for {redact_url(url)}",
                transient=_is_transient_status(status),
                status=status,
                headers=headers,
                retry_after=parse_retry_after(collector.get("retry-after")),
            )
        return None
    finally:
        curl.close()


def _make_header_callback(
    collector: HeaderCollector, callback_error: list[BaseException]
) -> Callable[[bytes], int]:
    def header(data: bytes) -> int:
        try:
            collector.feed(data)
            return len(data)
        except BaseException as exc:  # pragma: no cover - defensive
            callback_error.append(exc)
            return 0

    return header


def _header_size(collector: HeaderCollector) -> int | None:
    value = collector.get("content-length")
    if value is None:
        return None
    try:
        size = int(value)
    except ValueError:
        return None
    return size if size >= 0 else None


def parse_content_range(value: str | None) -> tuple[int, int, int] | None:
    if not value:
        return None
    m = _CONTENT_RANGE_RE.match(value)
    if not m:
        return None
    start = int(m.group(1))
    end = int(m.group(2))
    total = m.group(3)
    if end < start:
        return None
    if total == "*":
        return None
    return start, end, int(total)


def accepts_ranges(headers: dict[str, list[str]]) -> bool:
    return _accepts_ranges(headers)


def _accepts_ranges(headers: dict[str, list[str]]) -> bool:
    values = headers.get("accept-ranges") or []
    return any("bytes" in v.lower() for v in values)


def if_range_value(etag: str | None, last_modified: str | None) -> str | None:
    if etag and not etag.strip().startswith("W/"):
        return etag
    if last_modified:
        return last_modified
    return None


class RangeSink:
    """Receives body bytes for one task and hashes each block segment."""

    def __init__(
        self,
        writer,
        start: int,
        end: int,
        segments: list[tuple[int, int, int]],
        block_size: int,
        on_segment: Callable[[int, int, int, str], None] | None = None,
    ):
        """segments: list of (block_index, absolute_start, absolute_end)."""
        self.writer = writer
        self.start = start
        self.end = end
        self.expected = end - start
        self.segments = segments
        self.block_size = block_size
        self.on_segment = on_segment
        self.pos = start
        self.hashers: dict[int, object] = {}
        self.digests: dict[int, str] = {}
        for block_index, seg_start, seg_end in segments:
            self.hashers[block_index] = _new_hasher()
        self._seg_sorted = sorted(segments, key=lambda s: s[1])
        self._seg_idx = 0

    def write(self, data: bytes) -> int:
        if not data:
            return 0
        if self.pos + len(data) > self.end:
            raise RangeError(
                f"server sent more bytes than requested ({self.pos + len(data)} > {self.end})"
            )
        offset = self.pos
        remaining = len(data)
        view = memoryview(data)
        # Advance to the segment covering offset.
        while self._seg_idx < len(self._seg_sorted) and self._seg_sorted[self._seg_idx][2] <= offset:
            self._seg_idx += 1
        while remaining > 0:
            if self._seg_idx >= len(self._seg_sorted):
                raise RangeError("server body exceeded the task's block segments")
            block_index, seg_start, seg_end = self._seg_sorted[self._seg_idx]
            if offset < seg_start or offset >= seg_end:
                raise RangeError("internal segment misalignment")
            n = min(remaining, seg_end - offset)
            self.writer.write(offset, view[:n])
            self.hashers[block_index].update(view[:n])
            offset += n
            remaining -= n
            view = view[n:]
            if offset >= seg_end:
                digest = self.hashers[block_index].hexdigest()
                self.digests[block_index] = digest
                if self.on_segment is not None:
                    self.on_segment(block_index, seg_start, seg_end, digest)
                self._seg_idx += 1
        self.pos = offset
        return len(data)

    def finish(self) -> list[tuple[int, int, int, str]]:
        if self.pos != self.end:
            raise TransferError(
                f"short body: received {self.pos - self.start} of {self.expected} bytes",
                transient=True,
            )
        out = []
        for block_index, seg_start, seg_end in self.segments:
            block_start = block_index * self.block_size
            digest = self.digests.get(block_index) or self.hashers[block_index].hexdigest()
            out.append(
                (block_index, seg_start - block_start, seg_end - block_start, digest)
            )
        return out


def _new_hasher():
    import hashlib

    return hashlib.sha256()


def download_range(
    url: str,
    *,
    start: int,
    end: int,
    total_size: int,
    writer,
    segments: list[tuple[int, int, int]],
    block_size: int,
    proxy: Proxy,
    opts: RequestOptions,
    if_range: str | None = None,
    expected_etag: str | None = None,
    expected_last_modified: str | None = None,
    allow_full_200: bool = False,
    cancel_event=None,
    on_segment: Callable[[int, int, int, str], None] | None = None,
) -> TransferResult:
    """Download [start, end) into a reserved writer and validate 206 semantics."""
    if start >= end:
        raise ValueError("empty download range")
    curl = pycurl.Curl()
    collector = HeaderCollector()
    sink = RangeSink(writer, start, end, segments, block_size, on_segment=on_segment)
    callback_error: list[BaseException] = []
    state = {"headers_validated": False, "status": None}
    start_time = time.monotonic()

    def header(data: bytes) -> int:
        try:
            collector.feed(data)
            # Validate as soon as the final header block is known.  We do the
            # actual validation lazily in write(), because header callbacks may
            # still be receiving redirects.
            return len(data)
        except BaseException as exc:  # pragma: no cover
            callback_error.append(exc)
            return 0

    def write(data: bytes) -> int:
        try:
            if not state["headers_validated"]:
                _validate_range_response(
                    collector,
                    start=start,
                    end=end,
                    total_size=total_size,
                    allow_full_200=allow_full_200,
                    expected_etag=expected_etag,
                    expected_last_modified=expected_last_modified,
                )
                state["headers_validated"] = True
                state["status"] = collector.status
            sink.write(data)
            return len(data)
        except BaseException as exc:
            callback_error.append(exc)
            return 0

    try:
        apply_common_options(curl, opts, proxy)
        curl.setopt(pycurl.URL, url)
        curl.setopt(pycurl.RANGE, f"{start}-{end - 1}")
        internal_headers = []
        if if_range:
            internal_headers.append(f"If-Range: {if_range}")
        curl.setopt(pycurl.HTTPHEADER, build_headers(opts, internal_headers))
        curl.setopt(pycurl.HEADERFUNCTION, header)
        curl.setopt(pycurl.WRITEFUNCTION, write)
        _install_progress(curl, cancel_event)
        try:
            curl.perform()
        except pycurl.error as exc:
            if cancel_event is not None and cancel_event.is_set():
                raise Cancelled("download cancelled")
            if callback_error:
                raise callback_error[0]
            code = exc.args[0] if exc.args else 0
            raise TransferError(
                _proxy_error_message(exc), transient=_curl_error_transient(code)
            )
        status = int(curl.getinfo(pycurl.RESPONSE_CODE))
        if callback_error:
            raise callback_error[0]
        if not state["headers_validated"]:
            # No body was delivered (for example a 4xx). Validate status/headers
            # so callers get a useful error.
            _validate_range_response(
                collector,
                start=start,
                end=end,
                total_size=total_size,
                allow_full_200=allow_full_200,
                expected_etag=expected_etag,
                expected_last_modified=expected_last_modified,
            )
        if collector.status is not None:
            status = collector.status
        if status >= 400:
            raise TransferError(
                f"HTTP {status}",
                transient=_is_transient_status(status),
                status=status,
                headers=collector.headers,
                retry_after=parse_retry_after(collector.get("retry-after")),
            )
        elapsed = time.monotonic() - start_time
        parsed = parse_content_range(collector.get("content-range"))
        segments = sink.finish()
        return TransferResult(
            status=status,
            final_url=str(curl.getinfo(pycurl.EFFECTIVE_URL)),
            headers=collector.headers,
            bytes_received=sink.pos - start,
            etag=collector.get("etag"),
            last_modified=collector.get("last-modified"),
            content_range=parsed,
            elapsed=elapsed,
            segments=segments,
        )
    finally:
        curl.close()


def download_full(
    url: str,
    *,
    total_size: int,
    writer,
    proxy: Proxy,
    opts: RequestOptions,
    expected_etag: str | None = None,
    expected_last_modified: str | None = None,
    cancel_event=None,
) -> TransferResult:
    """Download the whole file when the server has no range support."""
    curl = pycurl.Curl()
    collector = HeaderCollector()
    callback_error: list[BaseException] = []
    state = {"validated": False, "pos": 0}
    start_time = time.monotonic()

    def header(data: bytes) -> int:
        try:
            collector.feed(data)
            return len(data)
        except BaseException as exc:  # pragma: no cover
            callback_error.append(exc)
            return 0

    def write(data: bytes) -> int:
        try:
            if not state["validated"]:
                _validate_full_response(
                    collector,
                    total_size=total_size,
                    expected_etag=expected_etag,
                    expected_last_modified=expected_last_modified,
                )
                state["validated"] = True
            pos = state["pos"]
            if pos + len(data) > total_size:
                raise RangeError("server sent more bytes than the declared file size")
            writer.write(pos, data)
            state["pos"] = pos + len(data)
            return len(data)
        except BaseException as exc:
            callback_error.append(exc)
            return 0

    try:
        apply_common_options(curl, opts, proxy)
        curl.setopt(pycurl.URL, url)
        curl.setopt(pycurl.HTTPHEADER, build_headers(opts))
        curl.setopt(pycurl.HEADERFUNCTION, header)
        curl.setopt(pycurl.WRITEFUNCTION, write)
        _install_progress(curl, cancel_event)
        try:
            curl.perform()
        except pycurl.error as exc:
            if cancel_event is not None and cancel_event.is_set():
                raise Cancelled("download cancelled")
            if callback_error:
                raise callback_error[0]
            code = exc.args[0] if exc.args else 0
            raise TransferError(
                _proxy_error_message(exc), transient=_curl_error_transient(code)
            )
        if callback_error:
            raise callback_error[0]
        if not state["validated"]:
            _validate_full_response(
                collector,
                total_size=total_size,
                expected_etag=expected_etag,
                expected_last_modified=expected_last_modified,
            )
        status = int(curl.getinfo(pycurl.RESPONSE_CODE))
        if status >= 400:
            raise TransferError(
                f"HTTP {status}",
                transient=_is_transient_status(status),
                status=status,
                headers=collector.headers,
                retry_after=parse_retry_after(collector.get("retry-after")),
            )
        if state["pos"] != total_size:
            raise TransferError(
                f"short body: received {state['pos']} of {total_size} bytes",
                transient=True,
            )
        return TransferResult(
            status=status,
            final_url=str(curl.getinfo(pycurl.EFFECTIVE_URL)),
            headers=collector.headers,
            bytes_received=state["pos"],
            etag=collector.get("etag"),
            last_modified=collector.get("last-modified"),
            content_range=None,
            elapsed=time.monotonic() - start_time,
        )
    finally:
        curl.close()


def _validate_full_response(
    collector: HeaderCollector,
    *,
    total_size: int,
    expected_etag: str | None,
    expected_last_modified: str | None,
) -> None:
    status = collector.status
    headers = collector.headers
    if status is None:
        raise TransferError("server sent a body before an HTTP status line", transient=True)
    if status in (408, 425, 429) or 500 <= status <= 599:
        raise TransferError(
            f"HTTP {status}",
            transient=True,
            status=status,
            headers=headers,
            retry_after=parse_retry_after(collector.get("retry-after")),
        )
    if status != 200:
        raise TransferError(
            f"expected HTTP 200 for a full download, got {status}",
            transient=False,
            status=status,
            headers=headers,
        )
    _reject_content_encoding(collector)
    content_length = _header_size(collector)
    if content_length is not None and content_length != total_size:
        raise ValidatorMismatch(
            f"remote size changed: expected {total_size}, server says {content_length}"
        )
    response_etag = collector.get("etag")
    if expected_etag and response_etag and response_etag != expected_etag:
        raise ValidatorMismatch(
            f"ETag changed: expected {expected_etag!r}, server sent {response_etag!r}"
        )
    response_lm = collector.get("last-modified")
    if (
        not expected_etag
        and expected_last_modified
        and response_lm
        and response_lm != expected_last_modified
    ):
        raise ValidatorMismatch(
            f"Last-Modified changed: expected {expected_last_modified!r}, "
            f"server sent {response_lm!r}"
        )


def _validate_range_response(
    collector: HeaderCollector,
    *,
    start: int,
    end: int,
    total_size: int,
    allow_full_200: bool,
    expected_etag: str | None,
    expected_last_modified: str | None,
) -> None:
    status = collector.status
    headers = collector.headers
    if status is None:
        raise TransferError("server sent a body before an HTTP status line", transient=True)
    if status == 416:
        raise RangeNotSatisfiable(
            "server says the requested range is not satisfiable (HTTP 416)",
            transient=False,
            status=status,
            headers=headers,
        )
    if status in (408, 425, 429) or 500 <= status <= 599:
        raise TransferError(
            f"HTTP {status}",
            transient=True,
            status=status,
            headers=headers,
            retry_after=parse_retry_after(collector.get("retry-after")),
        )
    if status == 200:
        if not allow_full_200:
            if expected_etag or expected_last_modified:
                raise ValidatorMismatch(
                    "server returned HTTP 200 instead of 206: the remote file changed "
                    "or does not support ranges"
                )
            raise RangeError(
                "server ignored the Range request (HTTP 200 instead of 206); "
                "partial/resumable downloads are not possible"
            )
        if start != 0 or end != total_size:
            raise RangeError("server returned the full file for a partial task")
        _reject_content_encoding(collector)
        content_length = _header_size(collector)
        if content_length is not None and content_length != total_size:
            raise ValidatorMismatch(
                f"remote size changed: expected {total_size}, server says {content_length}"
            )
        return
    if status != 206:
        raise TransferError(
            f"unexpected HTTP status {status} for a range request",
            transient=False,
            status=status,
            headers=headers,
        )
    parsed = parse_content_range(collector.get("content-range"))
    if parsed is None:
        raise RangeError("HTTP 206 response is missing a valid Content-Range header")
    _reject_content_encoding(collector)
    got_start, got_end, got_total = parsed
    if got_start != start or got_end != end - 1:
        raise RangeError(
            f"server returned Content-Range {got_start}-{got_end}, "
            f"expected {start}-{end - 1}"
        )
    if got_total != total_size:
        raise ValidatorMismatch(
            f"remote size changed: expected {total_size}, server says {got_total}"
        )
    content_length = _header_size(collector)
    if content_length is not None and content_length != end - start:
        raise RangeError(
            f"Content-Length {content_length} does not match requested length {end - start}"
        )
    response_etag = collector.get("etag")
    if expected_etag and response_etag and response_etag != expected_etag:
        raise ValidatorMismatch(
            f"ETag changed: expected {expected_etag!r}, server sent {response_etag!r}"
        )
    response_lm = collector.get("last-modified")
    if (
        not expected_etag
        and expected_last_modified
        and response_lm
        and response_lm != expected_last_modified
    ):
        raise ValidatorMismatch(
            f"Last-Modified changed: expected {expected_last_modified!r}, "
            f"server sent {response_lm!r}"
        )


def _reject_content_encoding_headers(headers: dict[str, list[str]]) -> None:
    values = headers.get("content-encoding") or []
    encoding = values[-1] if values else None
    if encoding and encoding.strip().lower() not in ("", "identity"):
        raise RangeError(
            f"server applied Content-Encoding {encoding!r} despite Accept-Encoding: identity; "
            "byte ranges would not describe the raw file"
        )


def _reject_content_encoding(collector: HeaderCollector) -> None:
    _reject_content_encoding_headers(collector.headers)


def _is_transient_status(status: int) -> bool:
    return status in (408, 425, 429) or 500 <= status <= 599


def check_remote(
    manifest,
    *,
    proxy: Proxy,
    opts: RequestOptions,
    allow_missing_validators: bool = False,
) -> ProbeResult:
    """Probe and compare size/validators, raising on a mismatch."""
    result = probe(manifest.data["final_url"] or manifest.data["url"], proxy=proxy, opts=opts)
    data = manifest.data
    if result.size != data["size"]:
        raise ValidatorMismatch(
            f"remote size changed: manifest has {data['size']}, server says {result.size}"
        )
    if data.get("etag") and result.etag and data["etag"] != result.etag:
        raise ValidatorMismatch(
            f"remote ETag changed: manifest has {data['etag']!r}, server says {result.etag!r}"
        )
    if (
        not data.get("etag")
        and data.get("last_modified")
        and result.last_modified
        and data["last_modified"] != result.last_modified
    ):
        raise ValidatorMismatch(
            "remote Last-Modified changed: "
            f"manifest has {data['last_modified']!r}, server says {result.last_modified!r}"
        )
    if not allow_missing_validators and not data.get("etag") and not data.get("last_modified"):
        # Size is the only identity we have.  Don't fail a plain probe here;
        # callers decide whether that's acceptable.
        pass
    return result


def validator_for(manifest) -> str | None:
    return if_range_value(manifest.data.get("etag"), manifest.data.get("last_modified"))
