"""Small shared helpers: sizes, hashing, atomic files, locks."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Iterator
from urllib.parse import unquote, urlsplit, urlunsplit

CHUNK = 1024 * 1024
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SIZE_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([kmgtpe]?i?b?)?\s*$", re.I)
_SIZE_UNITS = {
    "": 1,
    "b": 1,
    "k": 1000,
    "kb": 1000,
    "ki": 1024,
    "kib": 1024,
    "m": 1000**2,
    "mb": 1000**2,
    "mi": 1024**2,
    "mib": 1024**2,
    "g": 1000**3,
    "gb": 1000**3,
    "gi": 1024**3,
    "gib": 1024**3,
    "t": 1000**4,
    "tb": 1000**4,
    "ti": 1024**4,
    "tib": 1024**4,
    "p": 1000**5,
    "pb": 1000**5,
    "pi": 1024**5,
    "pib": 1024**5,
}


class CdmError(Exception):
    """Base class for expected, user-facing errors."""

    exit_code = 1


class UsageError(CdmError):
    exit_code = 2


class StateError(CdmError):
    exit_code = 3


class NetworkError(CdmError):
    exit_code = 4


class VerifyError(CdmError):
    exit_code = 5


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_size(value: str | int, *, allow_zero: bool = True) -> int:
    """Parse 1048576, 1MiB, 64M, 1.5GiB, ..."""
    if isinstance(value, int):
        result = value
    else:
        m = _SIZE_RE.match(str(value))
        if not m:
            raise UsageError(f"invalid size: {value!r}")
        number, unit = m.groups()
        unit = (unit or "").lower()
        if unit not in _SIZE_UNITS:
            raise UsageError(f"invalid size unit in {value!r}")
        result = int(float(number) * _SIZE_UNITS[unit])
    if result < 0 or (result == 0 and not allow_zero):
        raise UsageError(f"size must be positive: {value!r}")
    return result


def human_bytes(n: int | float | None) -> str:
    if n is None:
        return "?"
    n = float(n)
    if n < 0:
        return f"-{human_bytes(-n)}"
    if n < 1024:
        return f"{int(n)} B"
    for unit in ("KiB", "MiB", "GiB", "TiB", "PiB"):
        n /= 1024.0
        if n < 1024.0 or unit == "PiB":
            if n >= 100:
                return f"{n:.0f} {unit}"
            if n >= 10:
                return f"{n:.1f} {unit}"
            return f"{n:.2f} {unit}"
    raise AssertionError("unreachable")


def human_rate(n: float) -> str:
    return f"{human_bytes(n)}/s"


def is_sha256(value: object) -> bool:
    return isinstance(value, str) and bool(_SHA256_RE.match(value))


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def new_hasher():
    return hashlib.sha256()


def hash_fd_range(fd: int, start: int, end: int, *, chunk: int = CHUNK) -> str:
    """SHA-256 of [start, end) in an open file descriptor."""
    if start < 0 or end < start:
        raise ValueError(f"invalid hash range: {start}-{end}")
    h = hashlib.sha256()
    pos = start
    while pos < end:
        data = os.pread(fd, min(chunk, end - pos), pos)
        if not data:
            raise IOError(f"short read at offset {pos} (wanted {end - pos} more bytes)")
        h.update(data)
        pos += len(data)
    return h.hexdigest()


def write_all(fd: int, data: bytes, offset: int) -> None:
    """Write *data* at *offset*, retrying short writes."""
    view = memoryview(data)
    pos = offset
    while view:
        written = os.pwrite(fd, view, pos)
        if written <= 0:
            raise IOError(f"short write at offset {pos}")
        view = view[written:]
        pos += written


def atomic_write_bytes(path: str, data: bytes, *, mode: int = 0o644) -> None:
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".cdm-tmp-", dir=directory)
    try:
        os.fchmod(fd, mode)
        view = memoryview(data)
        while view:
            n = os.write(fd, view)
            if n <= 0:
                raise IOError(f"short write to {tmp}")
            view = view[n:]
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(tmp, path)
        _fsync_dir(directory)
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write_json(path: str, obj) -> None:
    text = json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    atomic_write_bytes(path, text.encode("utf-8"))


def _fsync_dir(directory: str) -> None:
    try:
        fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


@contextmanager
def file_lock(path: str, *, exclusive: bool = True, timeout: float | None = 30.0) -> Iterator[None]:
    """Advisory flock on <path>.lock. Raises StateError on timeout."""
    lock_path = f"{path}.lock"
    os.makedirs(os.path.dirname(os.path.abspath(lock_path)) or ".", exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    deadline = None if timeout is None else time.monotonic() + timeout
    mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
    try:
        while True:
            try:
                fcntl.flock(fd, mode | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if deadline is not None and time.monotonic() >= deadline:
                    raise StateError(f"another cdm process is using {path} (lock timeout)")
                time.sleep(0.1)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def redact_url(url: str) -> str:
    """Remove user:pass from a URL for display/storage."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    if parts.username is None and parts.password is None:
        return url
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    if port is not None:
        host = f"{host}:{port}"
    return urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment))


def split_url_credentials(url: str) -> tuple[str, str | None, str | None]:
    """Return (url_without_userinfo, username, password)."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return url, None, None
    if parts.username is None and parts.password is None:
        return url, None, None
    username = unquote(parts.username) if parts.username is not None else None
    password = unquote(parts.password) if parts.password is not None else None
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    if port is not None:
        host = f"{host}:{port}"
    clean = urlunsplit((parts.scheme, host, parts.path, parts.query, parts.fragment))
    return clean, username, password


def safe_filename(name: str, *, fallback: str = "download") -> str:
    name = (name or "").strip().replace("\\", "/")
    name = name.rsplit("/", 1)[-1]
    name = re.sub(r"[\x00-\x1f\x7f]", "", name)
    name = name.strip().strip(".")
    if name in ("", ".", ".."):
        return fallback
    if len(name) > 240:
        stem, dot, ext = name.rpartition(".")
        if dot and len(ext) <= 16:
            name = stem[: 240 - len(ext) - 1] + "." + ext
        else:
            name = name[:240]
    return name


def filename_from_url(url: str) -> str:
    try:
        path = unquote(urlsplit(url).path)
    except (ValueError, UnicodeDecodeError):
        path = ""
    base = path.rsplit("/", 1)[-1]
    return safe_filename(base, fallback="download")


def filename_from_content_disposition(value: str | None) -> str | None:
    if not value:
        return None
    try:
        from email.message import Message

        msg = Message()
        msg["Content-Disposition"] = value
        name = msg.get_filename()
        if name:
            return safe_filename(name)
    except (TypeError, ValueError):
        pass
    m = re.search(r'filename\*?=(?:[^;]*\'\')?"?([^";]+)"?', value, re.I)
    if m:
        return safe_filename(m.group(1).strip())
    return None


def parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        from email.utils import parsedate_to_datetime

        dt = parsedate_to_datetime(value)
        if dt is None:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, (dt - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return None


def format_intervals(intervals: list[tuple[int, int]], *, limit: int | None = None) -> str:
    if not intervals:
        return "none"
    shown = intervals if limit is None else intervals[:limit]
    parts = [f"{a}-{b - 1}" for a, b in shown]
    if limit is not None and len(intervals) > limit:
        parts.append(f"... ({len(intervals) - limit} more)")
    return ", ".join(parts)


def ensure_parent(path: str) -> None:
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)


def file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            data = f.read(CHUNK)
            if not data:
                break
            h.update(data)
    return h.hexdigest()
