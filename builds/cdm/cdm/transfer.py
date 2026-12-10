"""Import verified ranges from another bundle, and export portable bundles."""

from __future__ import annotations

import copy
import os
import uuid

from .coverage import (
    add_fragment,
    block_bounds,
    block_missing_rel,
    coverage_bytes,
    coverage_intervals,
    coverage_stats,
    finalize_all_ready,
    finalize_block,
)
from .manifest import (
    DATA_NAME,
    STATE_NAME,
    Manifest,
    bundle_dir_for,
    resolve_manifest_reference,
)
from .ranges import IntervalIndex, clamp_intervals, normalize_intervals
from .store import DataStore, PlainFileStore
from .util import StateError, VerifyError, file_lock, utcnow_iso


class ImportConflict(StateError):
    pass


def _open_source(source: Manifest, source_data: str | None):
    store = DataStore(source, path=source_data)
    if store.exists:
        return store.open(create=False)
    if os.path.isfile(source.output_path) and source.data.get("assembled"):
        return PlainFileStore(source.output_path, source.data["size"])
    raise StateError(f"source data file not found: {store.path}")


def import_from(
    target_path: str,
    source_path: str,
    *,
    source_data: str | None = None,
    force: bool = False,
    prefer: str = "error",
    dry_run: bool = False,
    verify_source: bool = True,
) -> dict:
    if prefer not in ("error", "target", "source"):
        raise StateError("prefer must be error, target, or source")
    with file_lock(target_path, exclusive=True):
        target = Manifest.load(target_path)
        source_manifest_path = resolve_manifest_reference(source_path)
        if os.path.abspath(source_manifest_path) == os.path.abspath(target_path):
            raise StateError("source and target manifests are the same file")
        source = Manifest.load(source_manifest_path)
        _check_import_identity(target, source, force=force)

        source_store = _open_source(source, source_data)
        target_store = DataStore(target)
        if (
            not dry_run
            and not target_store.exists
            and not target.data.get("assembled")
            and (target.data.get("blocks") or target.data["data"]["segments"])
        ):
            raise StateError(
                "target data file is missing but its manifest still records "
                "progress; run `cdm fetch --restart` before importing"
            )
        if not dry_run and target_store.exists:
            target_store.open(create=False)
        try:
            before = coverage_stats(target.data)
            verified = _verified_source_intervals(
                source, source_store, verify=verify_source
            )
            index = IntervalIndex(verified)
            result = _merge_into_target(
                target,
                target_store if not dry_run else None,
                source_store,
                index,
                prefer=prefer,
                dry_run=dry_run,
            )
            after = coverage_stats(target.data) if not dry_run else before
            if not dry_run:
                target_store.fsync()
        finally:
            source_store.close()
            target_store.close()
        if not dry_run:
            target.data.setdefault("transfers", []).append(
                {
                    "type": "import",
                    "at": utcnow_iso(),
                    "source_manifest_id": source.data.get("id"),
                    "source_size": source.data["size"],
                    "adopted_bytes": result["adopted_bytes"],
                    "conflicts": result["conflicts"],
                }
            )
            target.save()
        projected_covered = (
            before["covered_bytes"] + result["adopted_bytes"]
            if dry_run
            else after["covered_bytes"]
        )
        size = target.data["size"]
        projected_percent = (100.0 * projected_covered / size) if size else 100.0
        return {
            "ok": True,
            "dry_run": dry_run,
            "manifest": target.path,
            "source_manifest": source.path,
            "source_data": source_store.path,
            "target_covered_before": before["covered_bytes"],
            "target_covered_after": projected_covered,
            "target_percent_before": before["percent"],
            "target_percent_after": projected_percent,
            "source_verified_bytes": sum(b - a for a, b in verified),
            "adopted_bytes": result["adopted_bytes"],
            "copied_bytes": result["copied_bytes"],
            "conflicts": result["conflicts"],
            "conflict_messages": result["conflict_messages"],
        }


def _check_import_identity(target: Manifest, source: Manifest, *, force: bool) -> None:
    t = target.data
    s = source.data
    if t["size"] != s["size"]:
        raise StateError(
            f"cannot merge: source size {s['size']} != target size {t['size']}"
        )
    shared_validator = False
    if t.get("etag") and s.get("etag"):
        if t["etag"] != s["etag"]:
            if not force:
                raise StateError(
                    f"cannot merge: ETag differs (target {t['etag']!r}, source {s['etag']!r}); "
                    "use --force only if you are certain the content is identical"
                )
            shared_validator = True
        else:
            shared_validator = True
    elif t.get("last_modified") and s.get("last_modified"):
        if t["last_modified"] != s["last_modified"]:
            if not force:
                raise StateError(
                    "cannot merge: Last-Modified differs "
                    f"(target {t['last_modified']!r}, source {s['last_modified']!r}); "
                    "use --force only if you are certain the content is identical"
                )
            shared_validator = True
        else:
            shared_validator = True
    if not shared_validator and not force:
        raise StateError(
            "cannot prove both manifests describe the same content: no shared ETag "
            "or Last-Modified. Use --force only if you are certain the bytes match."
        )


def _verified_source_intervals(
    source: Manifest, store, *, verify: bool
) -> list[tuple[int, int]]:
    if not verify:
        return coverage_intervals(source.data)
    intervals: list[tuple[int, int]] = []
    for key, entry in sorted(source.data.get("blocks", {}).items(), key=lambda kv: int(kv[0])):
        index = int(key)
        start, end, length = block_bounds(source.data, index)
        state = entry.get("state")
        if state == "done":
            expected = entry["sha256"]
            actual = store.hash_range(start, end)
            if actual != expected:
                raise VerifyError(
                    f"source block {index} SHA-256 mismatch; refusing to import"
                )
            intervals.append((start, end))
        elif state == "partial":
            for fragment in entry.get("fragments") or []:
                f0 = int(fragment["start"])
                f1 = int(fragment["end"])
                expected = fragment["sha256"]
                actual = store.hash_range(start + f0, start + f1)
                if actual != expected:
                    raise VerifyError(
                        f"source block {index} fragment [{f0},{f1}) SHA-256 mismatch; "
                        "refusing to import"
                    )
                intervals.append((start + f0, start + f1))
    return normalize_intervals(intervals)


def _merge_into_target(
    target: Manifest,
    target_store,
    source_store,
    source_index: IntervalIndex,
    *,
    prefer: str,
    dry_run: bool,
) -> dict:
    data = target.data
    adopted = 0
    copied = 0
    conflicts = 0
    messages: list[str] = []
    for index in range(data["block_count"]):
        bstart, bend, length = block_bounds(data, index)
        entry = data.get("blocks", {}).get(str(index))
        target_missing = block_missing_rel(data, index)
        source_full = _covers(source_index, bstart, bend)
        had_existing = entry is not None and (
            entry.get("state") == "done" or entry.get("state") == "partial"
        )

        if not target_missing:
            if entry and entry.get("state") == "done" and source_full:
                source_hash = source_store.hash_range(bstart, bend)
                if source_hash != entry.get("sha256"):
                    conflicts += 1
                    msg = f"block {index}: source bytes disagree with target block"
                    messages.append(msg)
                    if prefer == "source" and not dry_run:
                        _overwrite_block(
                            target_store, source_store, bstart, bend, data, index, source_hash
                        )
                        adopted += length
                        copied += length
                    elif prefer == "error":
                        raise ImportConflict(msg)
            continue

        for rel_start, rel_end in target_missing:
            abs_start = bstart + rel_start
            abs_end = bstart + rel_end
            for lo, hi in source_index.intersect(abs_start, abs_end):
                n = hi - lo
                if dry_run:
                    adopted += n
                    continue
                payload = source_store.read(lo, hi)
                digest = target_store.write_range(lo, payload)
                copied += n
                adopted += n
                if rel_start == 0 and rel_end == length and lo == bstart and hi == bend:
                    data["blocks"][str(index)] = {"state": "done", "sha256": digest}
                else:
                    add_fragment(data, index, lo - bstart, hi - bstart, digest)
                    finalize_block(data, index, target_store)

        if had_existing and source_full and not dry_run:
            entry = data.get("blocks", {}).get(str(index))
            if entry and entry.get("state") == "done":
                source_hash = source_store.hash_range(bstart, bend)
                if source_hash != entry.get("sha256"):
                    conflicts += 1
                    msg = f"block {index}: imported bytes disagree with existing target bytes"
                    messages.append(msg)
                    if prefer == "source":
                        _overwrite_block(
                            target_store, source_store, bstart, bend, data, index, source_hash
                        )
                        adopted += length
                        copied += length
                    elif prefer == "error":
                        raise ImportConflict(msg)
    return {
        "adopted_bytes": adopted,
        "copied_bytes": copied,
        "conflicts": conflicts,
        "conflict_messages": messages,
    }


def _covers(index: IntervalIndex, start: int, end: int) -> bool:
    pieces = index.intersect(start, end)
    if not pieces:
        return False
    pos = start
    for lo, hi in pieces:
        if lo > pos:
            return False
        pos = max(pos, hi)
        if pos >= end:
            return True
    return pos >= end


def _overwrite_block(
    target_store,
    source_store,
    start: int,
    end: int,
    data: dict,
    index: int,
    digest: str,
) -> None:
    target_store.write_range(start, source_store.read(start, end))
    data["blocks"][str(index)] = {"state": "done", "sha256": digest}


# --------------------------------------------------------------------- export


def export_to(
    manifest_path: str,
    destination: str,
    *,
    ranges: list[tuple[int, int]] | None = None,
    force: bool = False,
    verify_source: bool = True,
) -> dict:
    with file_lock(manifest_path, exclusive=False):
        source = Manifest.load(manifest_path)
        source_store = DataStore(source)
        if source_store.exists:
            source_store.open(create=False)
        elif os.path.isfile(source.output_path) and source.data.get("assembled"):
            source_store = PlainFileStore(source.output_path, source.data["size"])
        else:
            raise StateError(f"data file not found: {source_store.path}")
        try:
            size = int(source.data["size"])
            selected = (
                [(0, size)] if ranges is None else clamp_intervals(ranges, size)
            )
            if not selected and size > 0:
                raise StateError("no byte ranges selected for export")
            dest_dir = os.path.abspath(destination)
            if os.path.exists(dest_dir) and not os.path.isdir(dest_dir):
                raise StateError(f"export destination is not a directory: {dest_dir}")
            os.makedirs(dest_dir, exist_ok=True)

            output_name = os.path.basename(source.output_path) or "download"
            base = os.path.join(dest_dir, output_name)
            dest_manifest = os.path.join(bundle_dir_for(base), STATE_NAME)
            dest_data = os.path.join(bundle_dir_for(base), DATA_NAME)
            dest_output = base
            if os.path.abspath(dest_manifest) == os.path.abspath(source.path):
                raise StateError("refusing to export over the source bundle; choose another directory")
            if not force and os.path.exists(dest_manifest):
                raise StateError(f"export target already exists: {dest_manifest} (use --force)")
            if force and os.path.exists(dest_data):
                os.unlink(dest_data)

            verified = _verified_source_intervals(source, source_store, verify=verify_source)
            index = IntervalIndex(verified)
            selected_verified: list[tuple[int, int]] = []
            for a, b in selected:
                selected_verified.extend(index.intersect(a, b))
            selected_verified = normalize_intervals(selected_verified)
            if not selected_verified and size > 0:
                raise StateError("the selected ranges contain no verified bytes to export")

            new_data = copy.deepcopy(source.data)
            new_data["id"] = str(uuid.uuid4())
            new_data["created_at"] = utcnow_iso()
            new_data["updated_at"] = utcnow_iso()
            new_data["blocks"] = {}
            new_data["data"]["segments"] = []
            new_data["streams"] = []
            new_data["ranges"] = {
                "last_requested": [[a, b] for a, b in selected],
                "last_fetch_at": None,
            }
            new_data["assembled"] = None
            new_data["whole_sha256"] = None
            new_data["exported_from"] = {
                "manifest_id": source.data.get("id"),
                "at": utcnow_iso(),
                "source_size": source.data["size"],
            }
            dest = Manifest(dest_manifest, new_data)
            dest.set_paths(output=dest_output, data_path=dest_data)
            dest_store = DataStore(dest).open()
            try:
                for start, end in selected_verified:
                    _copy_export_interval(source_store, dest_store, start, end, new_data)
                finalize_all_ready(new_data, dest_store)
                dest_store.fsync()
            finally:
                dest_store.close()
            if coverage_bytes(new_data) == new_data["size"]:
                new_data["whole_sha256"] = source.data.get("whole_sha256")
            dest.save()
            _write_readme(dest, source, selected_verified)
        finally:
            source_store.close()
        stats = coverage_stats(new_data)
        return {
            "ok": True,
            "manifest": dest.path,
            "data": dest.data_path,
            "output": dest.output_path,
            "size": new_data["size"],
            "exported_bytes": sum(b - a for a, b in selected_verified),
            "covered_bytes": stats["covered_bytes"],
            "percent": stats["percent"],
            "fully_exported": stats["covered_bytes"] == new_data["size"],
        }


def _copy_export_interval(source_store, dest_store, start: int, end: int, data: dict) -> None:
    bs = data["block_size"]
    first = start // bs
    last = (end - 1) // bs
    for index in range(first, last + 1):
        bstart, bend, length = block_bounds(data, index)
        lo = max(start, bstart)
        hi = min(end, bend)
        if lo >= hi:
            continue
        payload = source_store.read(lo, hi)
        digest = dest_store.write_range(lo, payload)
        if lo == bstart and hi == bend:
            data["blocks"][str(index)] = {"state": "done", "sha256": digest}
        else:
            add_fragment(data, index, lo - bstart, hi - bstart, digest)


def _write_readme(dest: Manifest, source: Manifest, intervals: list[tuple[int, int]]) -> None:
    text = (
        "cdm portable download bundle\n"
        "============================\n\n"
        f"manifest: {os.path.basename(dest.path)}\n"
        f"data:     {os.path.basename(dest.data_path)}\n"
        f"output:   {os.path.basename(dest.output_path)}\n"
        f"size:     {source.data['size']} bytes\n"
        f"etag:     {source.data.get('etag')}\n"
        f"last-modified: {source.data.get('last_modified')}\n\n"
        "verified intervals exported: "
        + (
            ", ".join(f"{a}-{b - 1}" for a, b in intervals[:8])
            + (" ..." if len(intervals) > 8 else "")
            if intervals
            else "none (empty file)"
        )
        + "\n\n"
        "To continue downloading:\n"
        f"  cdm fetch -m {os.path.basename(dest.path)}\n\n"
        "To merge this bundle into another cdm download of the same file:\n"
        f"  cdm import -m OTHER.cdm/state.json --from-manifest {os.path.basename(dest.path)}\n\n"
        "Keep the bundle directory together. Paths are relative to the manifest,\n"
        "so the whole directory can be copied to another machine.\n"
    )
    from .util import atomic_write_bytes

    atomic_write_bytes(
        os.path.join(dest.directory, "README.cdm.txt"), text.encode("utf-8")
    )
