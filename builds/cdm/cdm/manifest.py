"""Portable JSON manifest / state file for a compact download bundle."""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path

from .coverage import block_count
from .store import LAYOUT
from .util import StateError, atomic_write_json, is_sha256, utcnow_iso

MANIFEST_FORMAT = "cdm-manifest"
MANIFEST_VERSION = 1

BUNDLE_SUFFIX = ".cdm"
STATE_NAME = "state.json"
DATA_NAME = "data"


def bundle_dir_for(base: str) -> str:
    return os.path.normpath(base) + BUNDLE_SUFFIX


def manifest_path_for_base(base: str) -> str:
    return os.path.join(bundle_dir_for(base), STATE_NAME)


def data_path_for_base(base: str) -> str:
    return os.path.join(bundle_dir_for(base), DATA_NAME)


class Manifest:
    def __init__(self, path: str | os.PathLike[str], data: dict):
        self.path = os.path.abspath(os.fspath(path))
        self.data = data

    # ------------------------------------------------------------------ load
    @classmethod
    def load(cls, path: str | os.PathLike[str]) -> "Manifest":
        path = os.path.abspath(os.fspath(path))
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError as exc:
            raise StateError(f"manifest not found: {path}") from exc
        except OSError as exc:
            raise StateError(f"cannot read manifest {path}: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise StateError(f"manifest {path} is not valid JSON: {exc}") from exc
        except UnicodeDecodeError as exc:
            raise StateError(f"manifest {path} is not a UTF-8 JSON file") from exc
        manifest = cls(path, data)
        manifest.validate()
        return manifest

    @classmethod
    def create(
        cls,
        path: str | os.PathLike[str],
        *,
        url: str,
        final_url: str,
        output: str,
        data_path: str,
        size: int,
        block_size: int,
        accept_ranges: bool,
        etag: str | None,
        last_modified: str | None,
        content_type: str | None = None,
        content_disposition: str | None = None,
    ) -> "Manifest":
        path = os.path.abspath(os.fspath(path))
        manifest_dir = os.path.dirname(path)
        data = {
            "format": MANIFEST_FORMAT,
            "version": MANIFEST_VERSION,
            "id": str(uuid.uuid4()),
            "created_at": utcnow_iso(),
            "updated_at": utcnow_iso(),
            "url": url,
            "final_url": final_url,
            "output": _portable_path(output, manifest_dir),
            "data": {
                "layout": LAYOUT,
                "path": _portable_path(data_path, manifest_dir),
                "segments": [],
            },
            "size": int(size),
            "block_size": int(block_size),
            "block_count": block_count(int(size), int(block_size)),
            "accept_ranges": bool(accept_ranges),
            "etag": etag,
            "last_modified": last_modified,
            "content_type": content_type,
            "content_disposition": content_disposition,
            "whole_sha256": None,
            "blocks": {},
            "streams": [],
            "ranges": {"last_requested": None, "last_fetch_at": None},
            "assembled": None,
        }
        manifest = cls(path, data)
        manifest.validate()
        return manifest

    # ----------------------------------------------------------------- paths
    @property
    def directory(self) -> str:
        return os.path.dirname(self.path) or "."

    def resolve(self, value: str) -> str:
        if os.path.isabs(value):
            return os.path.normpath(value)
        return os.path.normpath(os.path.join(self.directory, value))

    @property
    def data_path(self) -> str:
        return self.resolve(self.data["data"]["path"])

    @property
    def output_path(self) -> str:
        return self.resolve(self.data["output"])

    def set_paths(self, *, output: str, data_path: str) -> None:
        self.data["output"] = _portable_path(output, self.directory)
        self.data["data"]["path"] = _portable_path(data_path, self.directory)

    # -------------------------------------------------------------- validate
    def validate(self) -> None:
        data = self.data
        if not isinstance(data, dict):
            raise StateError("manifest root must be a JSON object")
        if data.get("format") != MANIFEST_FORMAT:
            raise StateError(f"not a cdm manifest (format={data.get('format')!r})")
        version = data.get("version")
        if version != MANIFEST_VERSION:
            raise StateError(
                f"unsupported manifest version {version!r}; this build supports {MANIFEST_VERSION}"
            )
        for key in ("url", "final_url", "output", "created_at", "updated_at"):
            if not isinstance(data.get(key), str):
                raise StateError(f"manifest field {key!r} is missing or not a string")
        if not data["url"]:
            raise StateError("manifest URL is empty")
        for key in ("size", "block_size", "block_count"):
            if not isinstance(data.get(key), int) or data[key] < 0:
                raise StateError(f"manifest field {key!r} must be a non-negative integer")
        if data["block_size"] <= 0:
            raise StateError("block_size must be positive")
        expected = block_count(data["size"], data["block_size"])
        if data["block_count"] != expected:
            raise StateError(
                f"manifest block_count {data['block_count']} does not match size/block_size ({expected})"
            )
        if not isinstance(data.get("accept_ranges"), bool):
            raise StateError("manifest field 'accept_ranges' must be a boolean")
        if data.get("etag") is not None and not isinstance(data["etag"], str):
            raise StateError("etag must be a string or null")
        if data.get("last_modified") is not None and not isinstance(data["last_modified"], str):
            raise StateError("last_modified must be a string or null")
        if data.get("whole_sha256") is not None and not is_sha256(data["whole_sha256"]):
            raise StateError("whole_sha256 is invalid")

        storage = data.get("data")
        if not isinstance(storage, dict):
            raise StateError("manifest field 'data' must be an object")
        if storage.get("layout") != LAYOUT:
            raise StateError(f"unsupported data layout {storage.get('layout')!r}")
        if not isinstance(storage.get("path"), str) or not storage["path"]:
            raise StateError("manifest data.path must be a non-empty string")
        segments = storage.get("segments")
        if not isinstance(segments, list):
            raise StateError("manifest data.segments must be a list")
        last_end = 0
        for segment in segments:
            if not isinstance(segment, (list, tuple)) or len(segment) != 3:
                raise StateError("malformed data segment in manifest")
            try:
                start, end, phys = (int(v) for v in segment)
            except (TypeError, ValueError) as exc:
                raise StateError("malformed data segment in manifest") from exc
            if not (0 <= start < end <= data["size"]) or phys < 0:
                raise StateError("data segment outside file bounds")
            if start < last_end:
                raise StateError("data segments overlap or are not sorted")
            last_end = end

        blocks = data.get("blocks")
        if not isinstance(blocks, dict):
            raise StateError("manifest field 'blocks' must be an object")
        for key, entry in blocks.items():
            try:
                index = int(key)
            except (TypeError, ValueError) as exc:
                raise StateError(f"invalid block key {key!r}") from exc
            if index < 0 or index >= data["block_count"]:
                raise StateError(f"block key {index} out of range")
            if not isinstance(entry, dict):
                raise StateError(f"block {index} must be an object")
            state = entry.get("state")
            if state == "done":
                if not is_sha256(entry.get("sha256")):
                    raise StateError(f"block {index} is done but has no valid SHA-256")
            elif state == "partial":
                fragments = entry.get("fragments")
                if not isinstance(fragments, list):
                    raise StateError(f"block {index} partial state needs a fragments list")
                block_start = index * data["block_size"]
                length = min(data["block_size"], data["size"] - block_start)
                last_end = 0
                for fragment in fragments:
                    if not isinstance(fragment, dict):
                        raise StateError(f"block {index} has a malformed fragment")
                    try:
                        start = int(fragment["start"])
                        end = int(fragment["end"])
                    except (KeyError, TypeError, ValueError) as exc:
                        raise StateError(f"block {index} has a malformed fragment") from exc
                    if not (0 <= start < end <= length):
                        raise StateError(f"block {index} fragment outside block bounds")
                    if start < last_end:
                        raise StateError(f"block {index} has overlapping fragments")
                    last_end = end
                    if not is_sha256(fragment.get("sha256")):
                        raise StateError(f"block {index} fragment has an invalid SHA-256")
            elif state not in ("pending",):
                raise StateError(f"block {index} has unknown state {state!r}")
        streams = data.get("streams")
        if streams is not None and not isinstance(streams, list):
            raise StateError("manifest field 'streams' must be a list")
        assembled = data.get("assembled")
        if assembled is not None and not isinstance(assembled, dict):
            raise StateError("manifest field 'assembled' must be an object or null")

    # ------------------------------------------------------------------ save
    def save(self) -> None:
        self.data["updated_at"] = utcnow_iso()
        self.validate()
        atomic_write_json(self.path, self.data)

    def summary(self) -> dict:
        from .coverage import coverage_stats

        stats = coverage_stats(self.data)
        return {
            "manifest": self.path,
            "url": self.data["url"],
            "final_url": self.data["final_url"],
            "output": self.output_path,
            "data": self.data_path,
            "size": self.data["size"],
            "block_size": self.data["block_size"],
            "block_count": self.data["block_count"],
            "accept_ranges": self.data["accept_ranges"],
            "etag": self.data.get("etag"),
            "last_modified": self.data.get("last_modified"),
            "whole_sha256": self.data.get("whole_sha256"),
            "assembled": self.data.get("assembled"),
            "streams": self.data.get("streams") or [],
            **stats,
        }


def _portable_path(path: str, manifest_dir: str) -> str:
    """Store a path relative to the manifest when possible."""
    path = os.path.normpath(os.path.abspath(path))
    try:
        relative = os.path.relpath(path, manifest_dir)
    except ValueError:
        return path
    return relative


def load_manifest(path: str | os.PathLike[str]) -> Manifest:
    return Manifest.load(path)


def write_manifest_copy(manifest: Manifest, path: str | os.PathLike[str]) -> Manifest:
    """Write a copy of *manifest* to a new path, rebasing paths if needed."""
    target = os.path.abspath(os.fspath(path))
    data = json.loads(json.dumps(manifest.data))
    data["output"] = _portable_path(manifest.output_path, os.path.dirname(target))
    data["data"]["path"] = _portable_path(manifest.data_path, os.path.dirname(target))
    copy = Manifest(target, data)
    copy.save()
    return copy


def _is_state_file(path: str) -> bool:
    return os.path.isfile(path) and os.path.basename(path) == STATE_NAME


def manifest_path_for(target: str | None, manifest_arg: str | None) -> str:
    """Resolve a target / ``-m`` value to a bundle's ``state.json`` path."""
    if manifest_arg:
        explicit = os.path.abspath(manifest_arg)
        if os.path.isdir(explicit):
            candidate = os.path.join(explicit, STATE_NAME)
            if os.path.isfile(candidate):
                return candidate
            raise StateError(f"no {STATE_NAME} in {explicit}")
        return explicit

    if not target:
        raise StateError("no manifest specified; use -m MANIFEST or pass an output name")

    target = os.path.abspath(target)
    if os.path.isdir(target):
        candidate = os.path.join(target, STATE_NAME)
        if os.path.isfile(candidate):
            return candidate
        found = sorted(
            str(p) for p in Path(target).glob(f"*{BUNDLE_SUFFIX}/{STATE_NAME}") if p.is_file()
        )
        if len(found) == 1:
            return found[0]
        if len(found) > 1:
            raise StateError(f"multiple bundles in {target}; use -m")
        raise StateError(f"no {BUNDLE_SUFFIX}/ directory containing {STATE_NAME} in {target}")

    if os.path.isfile(target):
        if _is_state_file(target):
            return target
        # The target is probably the output file; use its sidecar bundle.
        candidate = os.path.join(bundle_dir_for(target), STATE_NAME)
        if os.path.isfile(candidate):
            return candidate
        raise StateError(f"manifest not found: {target} (tried {candidate})")

    if os.path.basename(target) == STATE_NAME:
        return target
    if target.endswith(BUNDLE_SUFFIX):
        candidate = os.path.join(target, STATE_NAME)
        if os.path.isfile(candidate):
            return candidate
        raise StateError(f"manifest not found: {candidate}")

    candidate = os.path.join(bundle_dir_for(target), STATE_NAME)
    if os.path.isfile(candidate):
        return candidate
    raise StateError(f"manifest not found: {target} (tried {candidate})")


def resolve_manifest_reference(path: str) -> str:
    """Resolve a source manifest given a bundle directory, state file, or output name."""
    return manifest_path_for(path, None)
