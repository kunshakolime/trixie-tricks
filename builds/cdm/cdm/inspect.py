"""Status, verification, and environment diagnostics."""

from __future__ import annotations

import os
import platform
import sys

import pycurl

from . import __version__
from .coverage import coverage_intervals, coverage_stats, verify_coverage
from .manifest import Manifest
from .ranges import subtract_intervals
from .store import DataStore, PlainFileStore
from .util import (
    StateError,
    VerifyError,
    file_lock,
    format_intervals,
    human_bytes,
    redact_url,
)


def status_manifest(manifest_path: str) -> dict:
    manifest = Manifest.load(manifest_path)
    data = manifest.data
    stats = coverage_stats(data)
    coverage = coverage_intervals(data)
    missing = subtract_intervals([(0, data["size"])], coverage) if data["size"] else []
    store = DataStore(manifest)
    data_exists = store.exists
    data_size = store.physical_size() if data_exists else None
    physical = None
    if data_exists:
        st = os.stat(store.path)
        physical = getattr(st, "st_blocks", 0) * 512
    output_exists = os.path.isfile(manifest.output_path)
    return {
        **manifest.summary(),
        "created_at": data.get("created_at"),
        "updated_at": data.get("updated_at"),
        "content_type": data.get("content_type"),
        "data_exists": data_exists,
        "data_size": data_size,
        "data_physical_bytes": physical,
        "output_exists": output_exists,
        "coverage_intervals": coverage,
        "missing_intervals": missing,
        "complete": stats["covered_bytes"] == stats["size"],
    }


def format_status(report: dict) -> str:
    lines = [
        f"Manifest:   {report['manifest']}",
        f"URL:        {report['url']}",
        f"Output:     {report['output']}",
        f"Data:       {report['data']}",
        f"Size:       {human_bytes(report['size'])} ({report['size']} bytes)",
        f"Blocks:     {report['block_count']} x {human_bytes(report['block_size'])}",
        f"Progress:   {report['percent']:.2f}%  "
        f"({human_bytes(report['covered_bytes'])} / {human_bytes(report['size'])})",
        f"Block map:  {report['blocks_done']} done, {report['blocks_partial']} partial, "
        f"{report['blocks_pending']} pending",
        f"ETag:       {report.get('etag') or '-'}",
        f"Last-Mod:   {report.get('last_modified') or '-'}",
        f"Whole SHA:  {report.get('whole_sha256') or '-'}",
        f"Data file:  {'present' if report['data_exists'] else 'missing'}"
        + (
            f", {human_bytes(report['data_size'])} stored"
            if report["data_exists"]
            else ""
        ),
        f"Output file: {'present' if report['output_exists'] else 'missing'}",
        f"Missing:    {format_intervals(report['missing_intervals'], limit=6)}",
    ]
    streams = report.get("streams") or []
    if streams:
        parts = []
        for stream in streams:
            parts.append(f"{stream.get('id')}={stream.get('proxy', 'direct')}")
        lines.append(f"Streams:    {', '.join(parts)}")
    assembled = report.get("assembled")
    if assembled:
        lines.append(
            f"Assembled:  {assembled.get('at')} -> {assembled.get('output')} "
            f"(data kept: {assembled.get('data_kept')})"
        )
    return "\n".join(lines)


def verify_manifest(
    manifest_path: str, *, deep: bool = True, whole: bool = False
) -> dict:
    with file_lock(manifest_path, exclusive=False):
        manifest = Manifest.load(manifest_path)
        data = manifest.data
        stats = coverage_stats(data)
        store = DataStore(manifest)
        from_output = False
        if store.exists:
            store.open(create=False)
        elif os.path.isfile(manifest.output_path) and data.get("assembled"):
            store = PlainFileStore(manifest.output_path, data["size"])
            from_output = True
        elif deep or whole:
            raise StateError(f"data file not found: {store.path}")

        need_data = deep or whole
        if not need_data and not store.exists:
            store = None
        try:
            report = verify_coverage(data, store, deep=deep)
            whole_digest = None
            whole_ok = None
            if whole and stats["covered_bytes"] != data["size"]:
                raise StateError(
                    "cannot verify the whole file until every block is complete"
                )
            if store is not None and (
                whole or (deep and stats["covered_bytes"] == data["size"])
            ):
                try:
                    whole_digest = store.hash_range(0, data["size"])
                except OSError as exc:
                    raise VerifyError(f"cannot read whole file: {exc}") from exc
                expected = data.get("whole_sha256")
                if expected is not None:
                    whole_ok = expected == whole_digest
                    if not whole_ok:
                        raise VerifyError(
                            f"whole-file SHA-256 mismatch: expected {expected}, got {whole_digest}"
                        )
                else:
                    whole_ok = None
        finally:
            if store is not None:
                store.close()
        return {
            "ok": True,
            "manifest": manifest.path,
            "source": store.path if store is not None else None,
            "verified_from_output": from_output,
            "deep": deep,
            **report,
            **stats,
            "whole_sha256": whole_digest if whole_digest is not None else data.get("whole_sha256"),
            "whole_verified": whole_ok,
        }


def doctor() -> dict:
    env_proxies = {
        key: redact_url(os.environ[key])
        for key in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
        if os.environ.get(key)
    }
    return {
        "cdm_version": __version__,
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "pycurl": getattr(pycurl, "version", "?"),
        "pycurl_version_info": list(pycurl.version_info()) if hasattr(pycurl, "version_info") else None,
        "environment_proxies": env_proxies,
        "note": (
            "Direct streams explicitly override http_proxy/https_proxy/all_proxy; "
            "only --proxy / --stream-proxy assignments are used."
        ),
    }
