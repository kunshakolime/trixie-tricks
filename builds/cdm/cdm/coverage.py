"""Block map and coverage helpers for a manifest dictionary."""

from __future__ import annotations

from typing import Iterable, Iterator

from .ranges import (
    clamp_intervals,
    interval_length,
    normalize_intervals,
    split_intervals,
    subtract_intervals,
)
from .util import StateError, VerifyError, is_sha256


def block_count(size: int, block_size: int) -> int:
    if block_size <= 0:
        raise ValueError("block_size must be positive")
    return (size + block_size - 1) // block_size


def block_bounds(manifest: dict, index: int) -> tuple[int, int, int]:
    """Return (absolute_start, absolute_end, length) for block *index*."""
    size = int(manifest["size"])
    block_size = int(manifest["block_size"])
    start = index * block_size
    end = min(size, start + block_size)
    if start < 0 or start >= size:
        raise IndexError(f"block {index} out of range")
    return start, end, end - start


def iter_blocks(manifest: dict) -> Iterator[tuple[int, int, int, int]]:
    for i in range(int(manifest["block_count"])):
        start, end, length = block_bounds(manifest, i)
        yield i, start, end, length


def block_entry(manifest: dict, index: int) -> dict | None:
    return manifest.get("blocks", {}).get(str(index))


def _validate_fragment(fragment: dict, length: int) -> tuple[int, int, str]:
    try:
        start = int(fragment["start"])
        end = int(fragment["end"])
        sha = fragment["sha256"]
    except (KeyError, TypeError, ValueError) as exc:
        raise StateError("malformed fragment in manifest") from exc
    if not (0 <= start < end <= length):
        raise StateError(f"fragment [{start},{end}) outside block length {length}")
    if not is_sha256(sha):
        raise StateError("fragment has an invalid SHA-256")
    return start, end, sha


def block_covered_rel(manifest: dict, index: int) -> list[tuple[int, int]]:
    """Covered intervals relative to the block."""
    entry = block_entry(manifest, index)
    if not entry:
        return []
    _, _, length = block_bounds(manifest, index)
    state = entry.get("state")
    if state == "done":
        if not is_sha256(entry.get("sha256")):
            raise StateError(f"block {index} is marked done but has no valid SHA-256")
        return [(0, length)]
    if state in (None, "pending"):
        return []
    if state != "partial":
        raise StateError(f"block {index} has unknown state {state!r}")
    fragments = entry.get("fragments") or []
    intervals = []
    for fragment in fragments:
        start, end, _ = _validate_fragment(fragment, length)
        intervals.append((start, end))
    return normalize_intervals(intervals)


def block_missing_rel(manifest: dict, index: int) -> list[tuple[int, int]]:
    _, _, length = block_bounds(manifest, index)
    return subtract_intervals([(0, length)], block_covered_rel(manifest, index))


def coverage_intervals(manifest: dict) -> list[tuple[int, int]]:
    """Absolute verified/covered byte intervals."""
    size = int(manifest["size"])
    if size == 0:
        return []
    out: list[tuple[int, int]] = []
    for key in manifest.get("blocks", {}):
        try:
            index = int(key)
        except ValueError as exc:
            raise StateError(f"invalid block key {key!r}") from exc
        start, end, _ = block_bounds(manifest, index)
        rel = block_covered_rel(manifest, index)
        out.extend((start + a, start + b) for a, b in rel)
    return normalize_intervals(out)


def coverage_bytes(manifest: dict) -> int:
    return interval_length(coverage_intervals(manifest))


def coverage_stats(manifest: dict) -> dict:
    total = int(manifest["block_count"])
    done = partial = 0
    covered = 0
    accounted = 0
    for key, entry in manifest.get("blocks", {}).items():
        index = int(key)
        _, _, length = block_bounds(manifest, index)
        state = entry.get("state")
        if state == "done":
            done += 1
            covered += length
            accounted += 1
        elif state == "partial":
            partial += 1
            accumulated = interval_length(block_covered_rel(manifest, index))
            covered += accumulated
            accounted += 1
        elif state not in (None, "pending"):
            raise StateError(f"block {key} has unknown state {state!r}")
    size = int(manifest["size"])
    return {
        "size": size,
        "block_count": total,
        "blocks_done": done,
        "blocks_partial": partial,
        "blocks_pending": total - accounted,
        "covered_bytes": covered,
        "remaining_bytes": size - covered,
        "percent": (100.0 * covered / size) if size else 100.0,
    }


def missing_in_range(manifest: dict, start: int, end: int) -> list[tuple[int, int]]:
    """Absolute missing intervals inside [start, end)."""
    size = int(manifest["size"])
    start = max(0, min(size, start))
    end = max(start, min(size, end))
    if start >= end:
        return []
    return subtract_intervals([(start, end)], coverage_intervals(manifest))


def missing_blocks_in_range(manifest: dict, start: int, end: int) -> list[tuple[int, int]]:
    """Return absolute missing intervals, calculated block-by-block.

    This is faster than building the full coverage map for huge files when only
    a small range is being fetched.
    """
    size = int(manifest["size"])
    start = max(0, min(size, start))
    end = max(start, min(size, end))
    if start >= end:
        return []
    block_size = int(manifest["block_size"])
    if not manifest.get("blocks"):
        return [(start, end)]
    first = start // block_size
    last = (end - 1) // block_size
    out: list[tuple[int, int]] = []
    for index in range(first, last + 1):
        bstart, bend, _ = block_bounds(manifest, index)
        lo = max(start, bstart)
        hi = min(end, bend)
        if lo >= hi:
            continue
        covered_abs = [(bstart + a, bstart + b) for a, b in block_covered_rel(manifest, index)]
        out.extend(subtract_intervals([(lo, hi)], covered_abs))
    return normalize_intervals(out)


def tasks_for_ranges(
    manifest: dict,
    selected: Iterable[tuple[int, int]],
    task_size: int | None,
    *,
    desired_tasks: int = 1,
) -> list[tuple[int, int]]:
    """Missing tasks for selected ranges.

    When *task_size* is positive it caps each HTTP request.  Otherwise each
    contiguous missing interval stays a single request (or is split evenly across
    *desired_tasks* when multiple streams are requested).
    """
    missing: list[tuple[int, int]] = []
    for start, end in clamp_intervals(selected, int(manifest["size"])):
        missing.extend(missing_blocks_in_range(manifest, start, end))
    missing = normalize_intervals(missing)
    if not missing:
        return []
    cap = task_size if task_size and task_size > 0 else 0
    if desired_tasks <= 1:
        return split_intervals(missing, cap) if cap else list(missing)
    total = sum(b - a for a, b in missing)
    chunk = (total + desired_tasks - 1) // desired_tasks
    # Don't turn a tiny range into dozens of microscopic HTTP requests.
    floor = min(int(manifest["block_size"]), 64 * 1024)
    effective = max(floor, chunk, 1)
    if cap:
        effective = min(cap, effective)
    return split_intervals(missing, effective)


def add_fragment(
    manifest: dict, index: int, rel_start: int, rel_end: int, sha256: str
) -> None:
    """Record a byte range within a block as covered and hashed."""
    _, _, length = block_bounds(manifest, index)
    if not (0 <= rel_start < rel_end <= length):
        raise StateError(f"invalid fragment [{rel_start},{rel_end}) for block {index}")
    if not is_sha256(sha256):
        raise StateError("invalid fragment SHA-256")
    entry = manifest.setdefault("blocks", {}).get(str(index))
    if entry and entry.get("state") == "done":
        return
    if not entry or entry.get("state") in (None, "pending"):
        entry = {"state": "partial", "fragments": []}
        manifest["blocks"][str(index)] = entry
    if entry.get("state") != "partial":
        raise StateError(f"block {index} is not writable (state={entry.get('state')!r})")
    fragments = entry.setdefault("fragments", [])
    for existing in fragments:
        e0, e1, _ = _validate_fragment(existing, length)
        if rel_start == e0 and rel_end == e1:
            existing["sha256"] = sha256
            return
        if rel_start < e1 and e0 < rel_end:
            raise StateError(
                f"overlapping fragment for block {index}: [{rel_start},{rel_end}) "
                f"overlaps [{e0},{e1})"
            )
    fragments.append({"start": rel_start, "end": rel_end, "sha256": sha256})
    fragments.sort(key=lambda f: (f["start"], f["end"]))


def finalize_block(manifest: dict, index: int, store) -> bool:
    """If a partial block is fully covered, hash it and mark it done.

    Returns True when the block is done (either already or after this call).
    """
    entry = block_entry(manifest, index)
    if not entry:
        return False
    if entry.get("state") == "done":
        return True
    if entry.get("state") != "partial":
        return False
    _, _, length = block_bounds(manifest, index)
    covered = block_covered_rel(manifest, index)
    if covered != [(0, length)]:
        return False
    start, end, _ = block_bounds(manifest, index)
    digest = store.hash_range(start, end)
    manifest["blocks"][str(index)] = {"state": "done", "sha256": digest}
    return True


def finalize_all_ready(manifest: dict, store) -> int:
    changed = 0
    for key, entry in list(manifest.get("blocks", {}).items()):
        if entry.get("state") == "partial":
            if finalize_block(manifest, int(key), store):
                changed += 1
    return changed


def verify_coverage(manifest: dict, store, *, deep: bool = True) -> dict:
    """Verify every recorded block and fragment hash.

    Returns a report. Raises VerifyError if deep verification fails.
    """
    done = partial = 0
    bytes_checked = 0
    errors: list[str] = []
    for key, entry in sorted(manifest.get("blocks", {}).items(), key=lambda kv: int(kv[0])):
        index = int(key)
        start, end, length = block_bounds(manifest, index)
        state = entry.get("state")
        if state == "done":
            done += 1
            expected = entry.get("sha256")
            if not is_sha256(expected):
                errors.append(f"block {index}: missing/invalid SHA-256")
                continue
            if deep:
                try:
                    actual = store.hash_range(start, end)
                except OSError as exc:
                    errors.append(f"block {index}: cannot read data: {exc}")
                    continue
                bytes_checked += length
                if actual != expected:
                    errors.append(f"block {index}: SHA-256 mismatch")
        elif state == "partial":
            partial += 1
            for fragment in entry.get("fragments") or []:
                f0, f1, expected = _validate_fragment(fragment, length)
                if deep:
                    try:
                        actual = store.hash_range(start + f0, start + f1)
                    except OSError as exc:
                        errors.append(
                            f"block {index} fragment [{f0},{f1}): cannot read data: {exc}"
                        )
                        continue
                    bytes_checked += f1 - f0
                    if actual != expected:
                        errors.append(f"block {index} fragment [{f0},{f1}): SHA-256 mismatch")
        elif state not in (None, "pending"):
            errors.append(f"block {index}: unknown state {state!r}")
    report = {
        "blocks_done": done,
        "blocks_partial": partial,
        "bytes_checked": bytes_checked,
        "errors": errors,
        "ok": not errors,
    }
    if errors:
        raise VerifyError("verification failed:\n  " + "\n  ".join(errors))
    return report
