"""Byte-range parsing and interval arithmetic.

CLI and HTTP byte ranges are inclusive at the edges; internally all intervals
are half-open [start, end).  A CLI spec of ``10-19`` means ten bytes, the same
as an HTTP ``Range: bytes=10-19`` request.
"""

from __future__ import annotations

import bisect
import re
from fractions import Fraction
from pathlib import Path
from typing import Iterable

from .util import UsageError

_RANGE_RE = re.compile(r"^\s*(\d*)\s*-\s*(\d*)\s*$")
_PERCENT_RANGE_RE = re.compile(
    r"^\s*(\d+(?:\.\d+)?)\s*%\s*-\s*(\d+(?:\.\d+)?)\s*%\s*$"
)
_PERCENT_OPEN_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*%\s*-\s*$")
_PERCENT_SUFFIX_RE = re.compile(r"^\s*-\s*(\d+(?:\.\d+)?)\s*%\s*$")
_SLICE_RE = re.compile(r"^\s*(\d+)\s*/\s*(\d+)\s*$")


def _percent_bound(value: str, size: int) -> int:
    """Floor of ``size * value%`` using exact rational arithmetic."""
    pct = Fraction(value)
    if pct < 0 or pct > 100:
        raise UsageError(f"percentage out of range: {value}%")
    return (size * pct.numerator) // (100 * pct.denominator)


def _parse_percent_range(spec: str, size: int | None) -> tuple[int, int]:
    if size is None:
        raise UsageError(f"range {spec!r} needs a known file size")

    m = _PERCENT_RANGE_RE.match(spec)
    if m:
        first, last = m.groups()
        if Fraction(first) > Fraction(last):
            raise UsageError(f"invalid byte range: {spec!r} (end before start)")
        start = _percent_bound(first, size)
        end = _percent_bound(last, size)
        if start >= end:
            raise UsageError(f"empty byte range: {spec!r}")
        return start, end

    m = _PERCENT_OPEN_RE.match(spec)
    if m:
        start = _percent_bound(m.group(1), size)
        if start >= size:
            raise UsageError(f"empty byte range: {spec!r}")
        return start, size

    m = _PERCENT_SUFFIX_RE.match(spec)
    if m:
        start = max(0, size - _percent_bound(m.group(1), size))
        if start >= size:
            raise UsageError(f"empty byte range: {spec!r}")
        return start, size

    raise UsageError(
        f"invalid byte range: {spec!r} (expected A%-B%, A%-, -B%, or a byte range)"
    )


def parse_byte_range(spec: str, size: int | None = None) -> tuple[int, int]:
    """Parse one inclusive CLI range into a half-open interval.

    Accepted forms:
      10-19   inclusive first/last byte
      10-     from byte 10 to EOF (requires size)
      -1024   last 1024 bytes (requires size)
      42      single byte
      0%-50%  percentage of the file (requires size)
      3/6     the 3rd of 6 equal slices (requires size)
    """
    spec = spec.strip()
    if not spec:
        raise UsageError("empty byte range")
    if "%" in spec:
        return _parse_percent_range(spec, size)
    if "/" in spec:
        if size is None:
            raise UsageError(f"slice {spec!r} needs a known file size")
        return parse_slice(spec, size)
    if "-" not in spec:
        if not spec.isdigit():
            raise UsageError(f"invalid byte range: {spec!r}")
        start = int(spec)
        if size is not None and start >= size:
            raise UsageError(f"range start {start} is beyond file size {size}")
        return start, start + 1

    m = _RANGE_RE.match(spec)
    if not m:
        raise UsageError(f"invalid byte range: {spec!r} (expected START-END, START-, or -LENGTH)")
    first, last = m.groups()
    if not first and not last:
        raise UsageError(f"invalid byte range: {spec!r}")

    if not first:
        # suffix range: last N bytes
        if size is None:
            raise UsageError(f"range {spec!r} needs a known file size")
        suffix = int(last)
        if suffix <= 0:
            raise UsageError(f"invalid suffix range: {spec!r}")
        start = max(0, size - suffix)
        return start, size

    start = int(first)
    if not last:
        if size is None:
            raise UsageError(f"open-ended range {spec!r} needs a known file size")
        end = size
    else:
        end_inclusive = int(last)
        if end_inclusive < start:
            raise UsageError(f"invalid byte range: {spec!r} (end before start)")
        end = end_inclusive + 1
        if size is not None:
            end = min(end, size)

    if size is not None and start >= size:
        raise UsageError(f"range start {start} is beyond file size {size}")
    if end <= start:
        raise UsageError(f"empty byte range: {spec!r}")
    return start, end


def parse_range_specs(specs: Iterable[str], size: int | None = None) -> list[tuple[int, int]]:
    """Parse comma-separated range arguments into normalized intervals."""
    intervals: list[tuple[int, int]] = []
    for spec in specs:
        for part in spec.split(","):
            if part.strip():
                intervals.append(parse_byte_range(part, size))
    return normalize_intervals(intervals)


def parse_range_files(files: Iterable[str], size: int | None = None) -> list[tuple[int, int]]:
    intervals: list[tuple[int, int]] = []
    for filename in files:
        try:
            text = Path(filename).read_text(encoding="utf-8")
        except OSError as exc:
            raise UsageError(f"cannot read range file {filename}: {exc}") from exc
        for line in text.splitlines():
            line = line.split("#", 1)[0].strip()
            if not line:
                continue
            for part in line.split(","):
                if part.strip():
                    intervals.append(parse_byte_range(part, size))
    return normalize_intervals(intervals)


def parse_slice(spec: str, size: int) -> tuple[int, int]:
    """Return the K-th of N equal contiguous slices as a half-open interval.

    ``1/2`` is the first half, ``2/2`` the second half, ``2/3`` the middle
    third, and so on. Boundaries are computed with integer floor division so
    consecutive slices tile the file exactly with no overlap.
    """
    m = _SLICE_RE.match(spec.strip())
    if not m:
        raise UsageError(f"invalid slice: {spec!r} (expected K/N, e.g. 1/2)")
    k, n = int(m.group(1)), int(m.group(2))
    if n < 1:
        raise UsageError(f"invalid slice: {spec!r} (N must be at least 1)")
    if not 1 <= k <= n:
        raise UsageError(f"invalid slice: {spec!r} (K must be between 1 and N)")
    start = size * (k - 1) // n
    end = size * k // n
    if start >= end:
        raise UsageError(
            f"slice {spec!r} is empty: file has only {size} byte(s) for {n} slice(s)"
        )
    return start, end


def normalize_intervals(intervals: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    """Merge overlapping and adjacent intervals. Ignores empty intervals."""
    items = sorted((int(a), int(b)) for a, b in intervals if b > a)
    if not items:
        return []
    out: list[tuple[int, int]] = [items[0]]
    for start, end in items[1:]:
        prev_start, prev_end = out[-1]
        if start <= prev_end:
            if end > prev_end:
                out[-1] = (prev_start, end)
        else:
            out.append((start, end))
    return out


def intersect_intervals(
    a: Iterable[tuple[int, int]], b: Iterable[tuple[int, int]]
) -> list[tuple[int, int]]:
    left = normalize_intervals(a)
    right = normalize_intervals(b)
    out: list[tuple[int, int]] = []
    i = j = 0
    while i < len(left) and j < len(right):
        a0, a1 = left[i]
        b0, b1 = right[j]
        start = max(a0, b0)
        end = min(a1, b1)
        if start < end:
            out.append((start, end))
        if a1 < b1:
            i += 1
        else:
            j += 1
    return out


def subtract_intervals(
    source: Iterable[tuple[int, int]], remove: Iterable[tuple[int, int]]
) -> list[tuple[int, int]]:
    """Return source intervals minus remove intervals."""
    remaining = normalize_intervals(source)
    for r0, r1 in normalize_intervals(remove):
        next_remaining: list[tuple[int, int]] = []
        for s0, s1 in remaining:
            if r1 <= s0 or r0 >= s1:
                next_remaining.append((s0, s1))
                continue
            if s0 < r0:
                next_remaining.append((s0, r0))
            if r1 < s1:
                next_remaining.append((r1, s1))
        remaining = next_remaining
        if not remaining:
            break
    return remaining


def interval_length(intervals: Iterable[tuple[int, int]]) -> int:
    return sum(b - a for a, b in intervals)


def clamp_intervals(intervals: Iterable[tuple[int, int]], size: int) -> list[tuple[int, int]]:
    return normalize_intervals((max(0, a), min(size, b)) for a, b in intervals)


def is_fully_covered(intervals: Iterable[tuple[int, int]], start: int, end: int) -> bool:
    return not subtract_intervals([(start, end)], intervals)


def split_intervals(
    intervals: Iterable[tuple[int, int]], max_size: int
) -> list[tuple[int, int]]:
    """Split intervals into pieces no larger than max_size."""
    if max_size <= 0:
        raise ValueError("max_size must be positive")
    out: list[tuple[int, int]] = []
    for start, end in normalize_intervals(intervals):
        pos = start
        while pos < end:
            nxt = min(end, pos + max_size)
            out.append((pos, nxt))
            pos = nxt
    return out


class IntervalIndex:
    """Efficient intersection queries over a sorted interval list."""

    def __init__(self, intervals: Iterable[tuple[int, int]]):
        self.intervals = normalize_intervals(intervals)
        self.starts = [a for a, _ in self.intervals]

    def intersect(self, start: int, end: int) -> list[tuple[int, int]]:
        if start >= end or not self.intervals:
            return []
        i = max(0, bisect.bisect_right(self.starts, start) - 1)
        out: list[tuple[int, int]] = []
        while i < len(self.intervals) and self.intervals[i][0] < end:
            a, b = self.intervals[i]
            lo = max(start, a)
            hi = min(end, b)
            if lo < hi:
                out.append((lo, hi))
            i += 1
        return out
