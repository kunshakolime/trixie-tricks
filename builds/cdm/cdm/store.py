"""Compact, segment-mapped storage for downloaded bytes.

The data file contains only the bytes that were actually downloaded.  A
segment table in the manifest maps each verified logical interval to its
physical offset in that file::

    [[logical_start, logical_end, physical_offset], ...]

Segments never overlap and are kept sorted by their logical start.  Holes in
logical space read as zeros, so callers can still address the file as if it
were full size.
"""

from __future__ import annotations

import bisect
import hashlib
import os
import threading

from .util import StateError, ensure_parent, write_all

CHUNK = 1024 * 1024
LAYOUT = "segments"


class DataStore:
    """Random-access logical view over a compact data file."""

    def __init__(self, manifest, *, path: str | None = None):
        self.manifest = manifest
        self.path = os.path.abspath(path) if path else manifest.data_path
        self._size = int(manifest.data["size"])
        self._segments = manifest.data["data"]["segments"]
        self._lock = threading.RLock()
        self._fd: int | None = None
        self._reserved_end: int | None = None

    # ------------------------------------------------------------------ setup
    @property
    def fd(self) -> int:
        if self._fd is None:
            raise StateError("data store is not open")
        return self._fd

    def open(self, *, create: bool = True) -> "DataStore":
        if self._fd is not None:
            return self
        if create:
            ensure_parent(self.path)
            flags = os.O_RDWR | os.O_CREAT
        else:
            flags = os.O_RDWR
        self._fd = os.open(self.path, flags, 0o644)
        return self

    def close(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            finally:
                self._fd = None
                self._reserved_end = None

    def __enter__(self) -> "DataStore":
        return self.open()

    def __exit__(self, *exc) -> None:
        self.close()

    def fsync(self) -> None:
        if self._fd is None:
            return
        try:
            os.fsync(self._fd)
        except OSError:
            pass

    # -------------------------------------------------------------- geometry
    @property
    def exists(self) -> bool:
        return os.path.isfile(self.path)

    def physical_size(self) -> int:
        try:
            return os.path.getsize(self.path)
        except OSError:
            return 0

    def set_size(self, size: int) -> None:
        """Update the logical size after a verified restart."""
        size = int(size)
        if any(int(segment[1]) > size for segment in self._segments):
            raise StateError("cannot shrink below recorded data segments")
        self._size = size

    # -------------------------------------------------------------- writing
    def writer(self, start: int, end: int) -> "RangeWriter":
        """Reserve space for a contiguous logical range.

        Bytes only become part of the verified map when
        :meth:`RangeWriter.commit` is called.
        """
        if start < 0 or end < start or end > self._size:
            raise StateError(f"invalid write range [{start},{end}) for size {self._size}")
        with self._lock:
            phys = self._allocate_locked(end - start)
        return RangeWriter(self, start, end, phys)

    def _allocate_locked(self, length: int) -> int:
        """Reserve compact file space without growing the file yet.

        Physical space is only allocated when bytes are actually written, so a
        task that fails before receiving a body does not leave a hole behind.
        """
        fd = self.fd
        base = self._reserved_end
        if base is None:
            base = os.fstat(fd).st_size
        self._reserved_end = base + max(0, length)
        return base

    def _commit(self, start: int, end: int, phys: int) -> None:
        if end <= start:
            return
        with self._lock:
            self._remove_overlaps_locked(start, end)
            segments = self._segments
            keys = [s[0] for s in segments]
            segments.insert(bisect.bisect_left(keys, start), [start, end, phys])

    def write_range(self, start: int, data: bytes) -> str:
        """Append verified logical bytes, replacing any previous mapping."""
        if start < 0:
            raise StateError(f"negative write offset: {start}")
        end = start + len(data)
        if end > self._size:
            raise StateError(f"write beyond end of file: {end} > {self._size}")
        if not data:
            return hashlib.sha256(b"").hexdigest()
        if self._fd is None:
            self.open()
        with self._lock:
            self._remove_overlaps_locked(start, end)
            fd = self.fd
            phys = self._allocate_locked(len(data))
            write_all(fd, data, phys)
            segments = self._segments
            keys = [s[0] for s in segments]
            segments.insert(bisect.bisect_left(keys, start), [start, end, phys])
        return hashlib.sha256(data).hexdigest()

    def _remove_overlaps_locked(self, start: int, end: int) -> None:
        segments = self._segments
        if not segments:
            return
        out: list[list[int]] = []
        for segment in segments:
            s0, s1, phys = int(segment[0]), int(segment[1]), int(segment[2])
            if s1 <= start or s0 >= end:
                out.append([s0, s1, phys])
                continue
            left_end = min(start, s1)
            if s0 < left_end:
                out.append([s0, left_end, phys])
            right_start = max(end, s0)
            if right_start < s1:
                out.append([right_start, s1, phys + (right_start - s0)])
        self._segments[:] = out

    # --------------------------------------------------------------- reading
    def iter_chunks(self, start: int, end: int, *, chunk: int = CHUNK):
        """Yield ``(logical_offset, bytes)`` in logical order.

        Logical holes yield zero bytes.
        """
        start = max(0, int(start))
        end = min(self._size, int(end))
        if start >= end:
            return

        with self._lock:
            segments = [tuple(int(v) for v in s) for s in self._segments]
        pos = start
        idx = bisect.bisect_right([s[0] for s in segments], start) - 1
        if idx < 0:
            idx = 0
        while pos < end:
            while idx < len(segments) and segments[idx][1] <= pos:
                idx += 1
            if idx >= len(segments) or segments[idx][0] > pos:
                gap_end = segments[idx][0] if idx < len(segments) else end
                gap_end = min(gap_end, end)
                amount = min(chunk, gap_end - pos)
                yield pos, b"\x00" * amount
                pos += amount
                continue
            s0, s1, phys = segments[idx]
            phys_pos = phys + (pos - s0)
            amount = min(chunk, s1 - pos, end - pos)
            data = os.pread(self.fd, amount, phys_pos)
            if not data:
                raise IOError(f"short read at physical offset {phys_pos}")
            yield pos, data
            pos += len(data)

    def read(self, start: int, end: int) -> bytes:
        return b"".join(data for _, data in self.iter_chunks(start, end))

    def hash_range(self, start: int, end: int) -> str:
        if start < 0 or end < start or end > self._size:
            raise ValueError(f"invalid hash range: {start}-{end}")
        h = hashlib.sha256()
        for _, data in self.iter_chunks(start, end):
            h.update(data)
        return h.hexdigest()

    def copy_to(self, target_fd: int, target_offset: int, start: int, end: int) -> int:
        copied = 0
        for pos, data in self.iter_chunks(start, end):
            write_all(target_fd, data, target_offset + (pos - start))
            copied += len(data)
        return copied

    # ----------------------------------------------------------- maintenance
    def reset(self) -> None:
        with self._lock:
            self._segments.clear()
            self._reserved_end = None
            if self._fd is not None:
                os.ftruncate(self._fd, 0)
            elif os.path.exists(self.path):
                os.truncate(self.path, 0)


class PlainFileStore:
    """Identity-mode reader for an already assembled output file."""

    def __init__(self, path: str, size: int):
        self.path = os.path.abspath(path)
        self._size = int(size)
        self._fd = os.open(self.path, os.O_RDONLY)

    @property
    def fd(self) -> int:
        return self._fd

    def close(self) -> None:
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1

    def __enter__(self) -> "PlainFileStore":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    @property
    def exists(self) -> bool:
        return os.path.isfile(self.path)

    def physical_size(self) -> int:
        return os.path.getsize(self.path)

    def iter_chunks(self, start: int, end: int, *, chunk: int = CHUNK):
        start = max(0, int(start))
        end = min(self._size, int(end))
        pos = start
        while pos < end:
            data = os.pread(self._fd, min(chunk, end - pos), pos)
            if not data:
                raise IOError(f"short read at offset {pos}")
            yield pos, data
            pos += len(data)

    def read(self, start: int, end: int) -> bytes:
        return b"".join(data for _, data in self.iter_chunks(start, end))

    def hash_range(self, start: int, end: int) -> str:
        h = hashlib.sha256()
        for _, data in self.iter_chunks(start, end):
            h.update(data)
        return h.hexdigest()

    def copy_to(self, target_fd: int, target_offset: int, start: int, end: int) -> int:
        copied = 0
        for pos, data in self.iter_chunks(start, end):
            write_all(target_fd, data, target_offset + (pos - start))
            copied += len(data)
        return copied


class RangeWriter:
    """A contiguous reservation in a :class:`DataStore`."""

    def __init__(self, store: DataStore, start: int, end: int, phys: int):
        self.store = store
        self.start = start
        self.end = end
        self.phys = phys
        self._committed = False

    def write(self, logical_offset: int, data: bytes) -> int:
        if logical_offset < self.start or logical_offset + len(data) > self.end:
            raise StateError(
                f"write [{logical_offset},{logical_offset + len(data)}) outside "
                f"reservation [{self.start},{self.end})"
            )
        write_all(self.store.fd, data, self.phys + (logical_offset - self.start))
        return len(data)

    def commit_range(self, start: int, end: int) -> None:
        """Commit a sub-interval of this reservation to the store."""
        if start < self.start or end > self.end or end <= start:
            return
        self.store._commit(start, end, self.phys + (start - self.start))

    def commit(self) -> None:
        if self._committed:
            return
        self.store._commit(self.start, self.end, self.phys)
        self._committed = True
