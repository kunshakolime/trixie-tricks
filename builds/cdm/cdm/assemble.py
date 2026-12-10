"""Verify a completed compact data file and assemble the final output atomically."""

from __future__ import annotations

import hashlib
import os
import tempfile

from .coverage import block_bounds, coverage_stats, finalize_all_ready
from .manifest import Manifest
from .store import DataStore, PlainFileStore
from .util import (
    StateError,
    VerifyError,
    file_lock,
    human_bytes,
    utcnow_iso,
    write_all,
)


def assemble_manifest(
    manifest_path: str,
    *,
    output: str | None = None,
    force: bool = False,
    keep_data: bool = False,
    verify: bool = False,
) -> dict:
    with file_lock(manifest_path, exclusive=True):
        manifest = Manifest.load(manifest_path)
        return _assemble_locked(
            manifest, output=output, force=force, keep_data=keep_data, verify=verify
        )


def _assemble_locked(
    manifest: Manifest,
    *,
    output: str | None,
    force: bool,
    keep_data: bool,
    verify: bool,
) -> dict:
    data = manifest.data
    size = data["size"]
    output_path = os.path.abspath(output) if output else manifest.output_path
    if os.path.isdir(output_path):
        raise StateError(f"output path is a directory: {output_path}")

    store = DataStore(manifest)
    marker = data.get("assembled")
    if marker and not force and os.path.isfile(output_path):
        # A previous assemble already published and verified this output. Be
        # idempotent: clean up any data left behind by an interrupted cleanup,
        # and only re-hash when --verify is requested.
        expected = data.get("whole_sha256") or marker.get("sha256")
        whole = expected
        if verify:
            whole = _hash_file(output_path, size)
            if expected and expected != whole:
                raise VerifyError(
                    f"whole-file SHA-256 mismatch: expected {expected}, got {whole}"
                )
            data["whole_sha256"] = whole
        kept = bool(marker.get("data_kept"))
        if not kept and os.path.isfile(store.path):
            try:
                os.unlink(store.path)
            except OSError:
                kept = True
        marker["data_kept"] = kept
        manifest.save()
        return _summary(
            manifest, whole, output_path, already_assembled=True, kept=kept
        )

    already_assembled = False
    if store.exists:
        store.open(create=False)
        source = store
    elif os.path.exists(output_path):
        # The data file was removed after a successful assembly. The output is
        # the assembled file; its block hashes still prove it is the same.
        source = PlainFileStore(output_path, size)
        already_assembled = True
    else:
        raise StateError(f"data file not found: {store.path}")

    try:
        stats = coverage_stats(data)
        if not already_assembled and stats["covered_bytes"] != size:
            missing = size - stats["covered_bytes"]
            raise StateError(
                f"cannot assemble: {human_bytes(missing)} still missing "
                f"({stats['blocks_pending']} pending blocks, {stats['blocks_partial']} partial)"
            )
        if os.path.exists(output_path) and not force and not already_assembled:
            raise StateError(f"output already exists: {output_path} (use --force to overwrite)")

        if not already_assembled:
            # A manifest can legitimately contain a fully covered partial block
            # if the process stopped between writing the last fragment and
            # finalizing it. Promote those blocks before verification.
            finalize_all_ready(data, source)

        if already_assembled:
            if not marker:
                # Recovering an output whose assembly marker was never saved.
                # Trust it only if every recorded block verifies against it.
                if stats["covered_bytes"] != size:
                    raise StateError(
                        "output exists but the data file is missing and the "
                        "manifest coverage is incomplete; cannot verify the output"
                    )
                for index in range(data["block_count"]):
                    start, end, _ = block_bounds(data, index)
                    entry = data.get("blocks", {}).get(str(index))
                    if not entry or entry.get("state") != "done":
                        raise VerifyError(f"block {index} is not complete")
                    actual = source.hash_range(start, end)
                    if actual != entry.get("sha256"):
                        raise VerifyError(
                            f"block {index} SHA-256 mismatch in existing output"
                        )
            expected = data.get("whole_sha256")
            whole = expected
            if verify or not marker:
                whole = source.hash_range(0, size) if size else hashlib.sha256().hexdigest()
                if expected and expected != whole:
                    raise VerifyError(
                        f"whole-file SHA-256 mismatch: expected {expected}, got {whole}"
                    )
                data["whole_sha256"] = whole
            manifest.save()
            return _summary(
                manifest, whole, output_path, already_assembled=True, kept=False
            )

        whole = None
        if (
            not verify
            and not keep_data
            and size > 0
            and data.get("data", {}).get("segments") == [[0, size, 0]]
            and store.physical_size() == size
        ):
            directory = os.path.dirname(os.path.abspath(output_path)) or "."
            os.makedirs(directory, exist_ok=True)
            source.close()
            try:
                os.replace(store.path, output_path)
            except OSError:
                store.open(create=False)
                whole = _write_and_hash(manifest, source, output_path, force=force, verify=verify)
        else:
            whole = _write_and_hash(manifest, source, output_path, force=force, verify=verify)
    finally:
        source.close()

    if whole is not None:
        data["whole_sha256"] = whole
    if os.path.abspath(output_path) != os.path.abspath(manifest.output_path):
        # Persist an explicit --output choice so later commands look at the
        # file that was actually published.
        manifest.set_paths(output=output_path, data_path=manifest.data_path)
    kept = bool(keep_data)
    data["assembled"] = {
        "output": os.path.relpath(output_path, manifest.directory),
        "sha256": whole,
        "at": utcnow_iso(),
        "data_kept": kept,
    }
    # Record the successful assembly before deleting the data file, so a crash
    # during cleanup leaves a manifest that still knows the output is complete.
    manifest.save()
    if not keep_data:
        try:
            os.unlink(store.path)
        except FileNotFoundError:
            pass
        except OSError:
            # The output is already complete; a leftover data file is harmless
            # and is reported as kept.
            kept = True
            data["assembled"]["data_kept"] = True
            manifest.save()
    return _summary(manifest, whole, output_path, already_assembled=False, kept=kept)


def _hash_file(path: str, size: int) -> str:
    if size == 0:
        return hashlib.sha256().hexdigest()
    with PlainFileStore(path, size) as source:
        return source.hash_range(0, size)


def _write_and_hash(
    manifest: Manifest,
    store,
    output_path: str,
    *,
    force: bool,
    verify: bool,
) -> str | None:
    data = manifest.data
    size = data["size"]
    directory = os.path.dirname(os.path.abspath(output_path)) or "."
    os.makedirs(directory, exist_ok=True)
    fd_out, tmp = tempfile.mkstemp(prefix=".cdm-output-", dir=directory)
    try:
        os.fchmod(fd_out, 0o644)
        os.ftruncate(fd_out, size)
        whole = hashlib.sha256() if verify else None
        for index in range(data["block_count"]):
            start, end, _ = block_bounds(data, index)
            block_hash = hashlib.sha256() if verify else None
            for pos, chunk in store.iter_chunks(start, end):
                write_all(fd_out, chunk, pos)
                if whole is not None:
                    whole.update(chunk)
                if block_hash is not None:
                    block_hash.update(chunk)
            if verify:
                entry = data.get("blocks", {}).get(str(index))
                if not entry or entry.get("state") != "done":
                    raise VerifyError(f"block {index} is not complete")
                expected = entry.get("sha256")
                actual = block_hash.hexdigest()
                if actual != expected:
                    raise VerifyError(
                        f"block {index} SHA-256 mismatch: expected {expected}, got {actual}"
                    )
        os.fsync(fd_out)
        os.close(fd_out)
        fd_out = -1
        if os.path.exists(output_path) and not force:
            raise StateError(f"output already exists: {output_path} (use --force to overwrite)")
        os.replace(tmp, output_path)
        return whole.hexdigest() if whole is not None else None
    except BaseException:
        if fd_out >= 0:
            try:
                os.close(fd_out)
            except OSError:
                pass
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _summary(
    manifest: Manifest, whole: str | None, output_path: str, *, already_assembled: bool, kept: bool
) -> dict:
    return {
        "ok": True,
        "manifest": manifest.path,
        "output": output_path,
        "size": manifest.data["size"],
        "sha256": whole,
        "already_assembled": already_assembled,
        "data_kept": kept,
        "assembled": manifest.data.get("assembled"),
    }
