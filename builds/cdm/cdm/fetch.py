"""Download planning, probing, multi-stream workers, and resumable fetching."""

from __future__ import annotations

import dataclasses
import os
import queue
import random
import sys
import threading
import time
from typing import Iterable

from .coverage import block_bounds, coverage_stats, tasks_for_ranges
from .manifest import DATA_NAME, STATE_NAME, Manifest, manifest_path_for_base
from .store import DataStore
from .net import (
    Cancelled,
    ProbeResult,
    Proxy,
    RangeError,
    RangeNotSatisfiable,
    RequestOptions,
    TransferError,
    ValidatorMismatch,
    download_full,
    download_range,
    probe,
    validator_for,
)
from .util import (
    StateError,
    UsageError,
    filename_from_content_disposition,
    filename_from_url,
    file_lock,
    human_bytes,
    human_rate,
    redact_url,
    split_url_credentials,
    utcnow_iso,
)

DEFAULT_BLOCK_SIZE = 1024 * 1024
DEFAULT_TASK_SIZE = 0
DEFAULT_STREAMS = 1
DEFAULT_RETRIES = 3
DEFAULT_RETRY_DELAY = 1.0


@dataclasses.dataclass
class FetchOptions:
    ranges: list[tuple[int, int]] | None = None
    streams: int = DEFAULT_STREAMS
    task_size: int = DEFAULT_TASK_SIZE
    retries: int = DEFAULT_RETRIES
    retry_delay: float = DEFAULT_RETRY_DELAY
    proxies: list[Proxy] = dataclasses.field(default_factory=list)
    stream_proxies: dict[int, Proxy] = dataclasses.field(default_factory=dict)
    reuse_proxies: bool = False
    no_proxy: bool = False
    probe_proxy: Proxy | None = None
    request: RequestOptions = dataclasses.field(default_factory=RequestOptions)
    force: bool = False
    restart: bool = False
    check_remote: bool = True
    fail_fast: bool = False
    quiet: bool = False
    verbose: bool = False
    json_output: bool = False
    progress: bool = True
    cancel_event: threading.Event | None = None


@dataclasses.dataclass
class SharedProgress:
    cancel: threading.Event
    state_lock: threading.Lock
    fatal: BaseException | None = None
    failed: list[dict] = dataclasses.field(default_factory=list)
    tasks_total: int = 0
    tasks_done: int = 0
    bytes_total: int = 0
    bytes_done: int = 0
    interrupted: bool = False
    started_at: float = dataclasses.field(default_factory=time.monotonic)

    def note_fatal(self, exc: BaseException) -> None:
        with self.state_lock:
            if self.fatal is None:
                self.fatal = exc
        self.cancel.set()


def _log(opts: FetchOptions, message: str) -> None:
    if not opts.quiet:
        print(message, file=sys.stderr, flush=True)


def _warn(opts: FetchOptions, message: str) -> None:
    print(f"cdm: warning: {message}", file=sys.stderr, flush=True)


def init_download(
    url: str,
    *,
    output: str | None,
    manifest_path: str | None,
    data_path: str | None,
    block_size: int,
    proxy: Proxy,
    request: RequestOptions,
    force: bool = False,
    quiet: bool = False,
) -> Manifest:
    clean_url, username, password = split_url_credentials(url)
    probe_request = request
    if username is not None and not request.userpwd:
        probe_request = dataclasses.replace(request, userpwd=f"{username}:{password or ''}")
        if not quiet:
            print(
                "cdm: warning: URL credentials are used for this run only and are not stored "
                "in the manifest; use --user on later runs",
                file=sys.stderr,
            )
    if block_size < 4096:
        raise UsageError("block size must be at least 4096 bytes")
    if block_size > 1024 * 1024 * 1024:
        raise UsageError("block size is unreasonably large")

    result = probe(clean_url, proxy=proxy, opts=probe_request)
    derived = (
        filename_from_content_disposition(result.content_disposition)
        or filename_from_url(result.final_url or clean_url)
    )
    output_path = os.path.abspath(output or derived)
    if os.path.isdir(output_path):
        raise UsageError(f"output path is a directory: {output_path}")
    output_dir = os.path.dirname(output_path) or "."
    manifest_file = os.path.abspath(manifest_path or manifest_path_for_base(output_path))
    if data_path:
        data_file = os.path.abspath(data_path)
    elif os.path.basename(manifest_file) == STATE_NAME:
        data_file = os.path.join(os.path.dirname(manifest_file), DATA_NAME)
    else:
        # A custom manifest path gets a sibling data file named after it.
        data_file = manifest_file + ".data"
    os.makedirs(output_dir, exist_ok=True)
    os.makedirs(os.path.dirname(manifest_file) or ".", exist_ok=True)
    os.makedirs(os.path.dirname(data_file) or ".", exist_ok=True)

    with file_lock(manifest_file, exclusive=True):
        if os.path.exists(manifest_file) and not force:
            raise StateError(
                f"manifest already exists: {manifest_file} (use --force to reinitialize)"
            )
        if os.path.exists(data_file) and not force:
            raise StateError(
                f"data file already exists: {data_file} (use --force to overwrite it)"
            )
        if os.path.exists(output_path) and not force and not quiet:
            print(
                f"cdm: warning: output already exists and will not be overwritten without --force: "
                f"{output_path}",
                file=sys.stderr,
            )

        manifest = Manifest.create(
            manifest_file,
            url=clean_url,
            final_url=redact_url(result.final_url),
            output=output_path,
            data_path=data_file,
            size=result.size,
            block_size=block_size,
            accept_ranges=result.accept_ranges,
            etag=result.etag,
            last_modified=result.last_modified,
            content_type=result.content_type,
            content_disposition=result.content_disposition,
        )
        manifest.save()
        fd = os.open(data_file, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o644)
        os.close(fd)
        return manifest


def assign_proxies(
    manifest: Manifest, opts: FetchOptions, count: int
) -> list[Proxy]:
    if opts.no_proxy:
        return [Proxy.direct() for _ in range(count)]
    for worker_id in opts.stream_proxies:
        if worker_id < 0 or worker_id >= count:
            raise UsageError(
                f"--stream-proxy {worker_id}=... refers to a stream that will not exist "
                f"({count} stream(s) planned)"
            )
    stored = manifest.data.get("streams") or []
    assignments: list[Proxy] = []
    for i in range(count):
        pinned = opts.stream_proxies.get(i)
        if pinned is not None:
            assignments.append(pinned)
            continue
        if opts.proxies:
            assignments.append(opts.proxies[i % len(opts.proxies)])
            continue
        if opts.reuse_proxies and i < len(stored):
            raw = stored[i].get("proxy") if isinstance(stored[i], dict) else None
            if raw:
                assignments.append(Proxy.parse(str(raw)))
                continue
        assignments.append(Proxy.direct())
    return assignments


def run_fetch(manifest_path: str, opts: FetchOptions) -> dict:
    with file_lock(manifest_path, exclusive=True):
        manifest = Manifest.load(manifest_path)
        data = manifest.data
        store = DataStore(manifest)
        data_exists = store.exists
        output_exists = os.path.isfile(manifest.output_path)
        if not data_exists:
            if data.get("assembled") and output_exists and not opts.restart:
                return _summary(
                    manifest, ok=True, tasks_total=0, tasks_done=0, failed=[]
                )
            if data.get("blocks") or data["data"]["segments"]:
                # The recorded coverage points at bytes that are no longer on
                # disk.  Keeping those hashes would make fetch a no-op and make
                # a later assemble fail.
                _warn(
                    opts,
                    "data file is missing; discarding stale block progress and "
                    "downloading again",
                )
                data["blocks"] = {}
                data["whole_sha256"] = None
                data["assembled"] = None
                data["data"]["segments"].clear()
                manifest.save()
        store.open(create=True)
        try:
            return _run_fetch_locked(manifest, store, opts)
        finally:
            store.close()


def _run_fetch_locked(manifest: Manifest, store: DataStore, opts: FetchOptions) -> dict:
    data = manifest.data
    size = data["size"]
    probe_proxy = opts.probe_proxy or (
        opts.proxies[0] if opts.proxies else Proxy.direct()
    )
    if opts.no_proxy:
        probe_proxy = Proxy.direct()

    result: ProbeResult | None = None
    if opts.check_remote:
        try:
            result = probe(
                data["final_url"] or data["url"], proxy=probe_proxy, opts=opts.request
            )
        except TransferError as exc:
            _warn(opts, f"remote check failed ({exc}); continuing with stored metadata")

    if result is not None:
        if result.size != size:
            # A different file size invalidates the entire block map.
            if not opts.restart:
                raise ValidatorMismatch(
                    f"remote size changed from {size} to {result.size}; "
                    "run with --restart to discard the existing partial data"
                )
            _reset_blocks(manifest, store)
            data["size"] = result.size
            size = result.size
            data["block_count"] = (size + data["block_size"] - 1) // data["block_size"]
            store.set_size(size)
        if not opts.restart:
            mismatch = _validator_mismatch(data, result)
            if mismatch:
                if not opts.force:
                    raise ValidatorMismatch(
                        f"{mismatch}; refusing to mix partial data. "
                        "Use --restart to start over, or --force to continue anyway"
                    )
                _warn(opts, f"{mismatch}; continuing because --force was given")
        data["final_url"] = result.final_url
        if opts.restart or opts.force:
            data["etag"] = result.etag
            data["last_modified"] = result.last_modified
            data["content_type"] = result.content_type
            data["content_disposition"] = result.content_disposition
        if data["accept_ranges"] and not result.accept_ranges:
            if not opts.force and not opts.restart:
                raise StateError(
                    "the server no longer advertises range support; "
                    "use --restart to perform a single-stream full download"
                )
            _warn(opts, "server no longer supports ranges; falling back to a full download")
            _reset_blocks(manifest, store)
            data["accept_ranges"] = False
        elif not data["accept_ranges"] and result.accept_ranges:
            data["accept_ranges"] = True

    if opts.restart:
        if result is None:
            raise StateError(
                "--restart needs a successful remote check to obtain current metadata; "
                "partial data was left untouched"
            )
        _reset_blocks(manifest, store)

    if size == 0:
        data["ranges"] = {"last_requested": [], "last_fetch_at": utcnow_iso()}
        manifest.save()
        return _summary(manifest, ok=True, tasks_total=0, tasks_done=0, failed=[])

    if not data["accept_ranges"]:
        return _fetch_without_ranges(manifest, store, opts)

    selected = opts.ranges or [(0, size)]
    data["ranges"] = {
        "last_requested": [[a, b] for a, b in selected],
        "last_fetch_at": utcnow_iso(),
    }
    tasks = tasks_for_ranges(
        data, selected, opts.task_size, desired_tasks=max(1, opts.streams)
    )
    if not tasks:
        manifest.save()
        _log(opts, "nothing to do: the selected ranges are already complete")
        return _summary(manifest, ok=True, tasks_total=0, tasks_done=0, failed=[])

    requested_streams = max(1, opts.streams)
    proxies = assign_proxies(manifest, opts, requested_streams)
    stream_count = max(1, min(requested_streams, len(tasks)))
    proxies = proxies[:stream_count]
    if any(worker >= stream_count for worker in opts.stream_proxies):
        _warn(
            opts,
            "some --stream-proxy pins refer to streams that will not run because "
            "there are fewer range tasks than requested streams",
        )
    data["streams"] = [
        {
            "id": i,
            "proxy": p.display,
            "kind": p.kind,
            "requests": 0,
            "bytes": 0,
            "errors": 0,
        }
        for i, p in enumerate(proxies)
    ]
    manifest.save()

    shared = SharedProgress(
        cancel=opts.cancel_event or threading.Event(),
        state_lock=threading.Lock(),
        tasks_total=len(tasks),
        tasks_done=0,
        bytes_total=sum(b - a for a, b in tasks),
    )
    work: queue.Queue[tuple[int, int]] = queue.Queue()
    for task in tasks:
        work.put(task)

    mf = manifest
    threads = [
        threading.Thread(
            target=_worker_loop,
            args=(i, proxies[i], mf, store, opts, shared, work),
            name=f"cdm-stream-{i}",
            daemon=True,
        )
        for i in range(stream_count)
    ]
    for thread in threads:
        thread.start()

    _monitor(manifest, opts, shared, threads, store)
    for thread in threads:
        thread.join()

    with shared.state_lock:
        # Flush the data before publishing block hashes, so a power loss can
        # never leave the manifest claiming bytes that are not on disk.
        store.fsync()
        manifest.save()
    if shared.fatal is not None:
        raise shared.fatal
    if shared.cancel.is_set() or shared.interrupted:
        raise Cancelled("download cancelled")
    ok = not shared.failed
    if not ok:
        _warn(opts, f"{len(shared.failed)} range task(s) failed; run fetch again to resume")
    return _summary(
        manifest,
        ok=ok,
        tasks_total=shared.tasks_total,
        tasks_done=shared.tasks_done,
        failed=shared.failed,
    )


def _validator_mismatch(data: dict, result: ProbeResult) -> str | None:
    if data.get("etag") and result.etag and data["etag"] != result.etag:
        return f"remote ETag changed from {data['etag']!r} to {result.etag!r}"
    if (
        not data.get("etag")
        and data.get("last_modified")
        and result.last_modified
        and data["last_modified"] != result.last_modified
    ):
        return (
            "remote Last-Modified changed from "
            f"{data['last_modified']!r} to {result.last_modified!r}"
        )
    return None


def _reset_blocks(manifest: Manifest, store: DataStore) -> None:
    manifest.data["blocks"] = {}
    manifest.data["whole_sha256"] = None
    manifest.data["assembled"] = None
    store.reset()


def _segments_for_task(
    manifest: dict, start: int, end: int
) -> list[tuple[int, int, int]]:
    block_size = manifest["block_size"]
    first = start // block_size
    last = (end - 1) // block_size
    segments = []
    for index in range(first, last + 1):
        bstart, bend, _ = block_bounds(manifest, index)
        lo = max(start, bstart)
        hi = min(end, bend)
        if lo < hi:
            segments.append((index, lo, hi))
    return segments


def _worker_loop(
    worker_id: int,
    proxy: Proxy,
    manifest: Manifest,
    store: DataStore,
    opts: FetchOptions,
    shared: SharedProgress,
    work: queue.Queue[tuple[int, int]],
) -> None:
    while not shared.cancel.is_set():
        try:
            start, end = work.get_nowait()
        except queue.Empty:
            return
        try:
            _run_task_with_retries(worker_id, proxy, manifest, store, opts, shared, start, end)
        except Cancelled:
            shared.cancel.set()
            return
        except ValidatorMismatch as exc:
            shared.note_fatal(exc)
            return
        except (RangeError, RangeNotSatisfiable) as exc:
            shared.note_fatal(exc)
            return
        except BaseException as exc:  # unexpected: stop all streams
            shared.note_fatal(exc)
            return
        finally:
            work.task_done()


def _run_task_with_retries(
    worker_id: int,
    proxy: Proxy,
    manifest: Manifest,
    store: DataStore,
    opts: FetchOptions,
    shared: SharedProgress,
    start: int,
    end: int,
) -> None:
    attempts = max(0, opts.retries) + 1
    cur_start = start
    committed_end = start
    last_error: BaseException | None = None
    for attempt in range(1, attempts + 1):
        if shared.cancel.is_set():
            raise Cancelled("download cancelled")
        if committed_end > cur_start:
            cur_start = committed_end
            if cur_start >= end:
                with shared.state_lock:
                    shared.tasks_done += 1
                return
        segments = _segments_for_task(manifest.data, cur_start, end)
        writer = store.writer(cur_start, end)

        def on_segment(block_index: int, seg_start: int, seg_end: int, digest: str) -> None:
            nonlocal committed_end
            with shared.state_lock:
                writer.commit_range(seg_start, seg_end)
                _commit_block_segment(manifest, store, block_index, seg_start, seg_end, digest)
                shared.bytes_done += seg_end - seg_start
                _stream_stat(manifest, worker_id, bytes_=seg_end - seg_start)
                if seg_end > committed_end:
                    committed_end = seg_end

        try:
            download_range(
                manifest.data["final_url"] or manifest.data["url"],
                start=cur_start,
                end=end,
                total_size=manifest.data["size"],
                writer=writer,
                segments=segments,
                block_size=manifest.data["block_size"],
                proxy=proxy,
                opts=opts.request,
                if_range=validator_for(manifest),
                expected_etag=manifest.data.get("etag"),
                expected_last_modified=manifest.data.get("last_modified"),
                cancel_event=shared.cancel,
                on_segment=on_segment,
            )
            with shared.state_lock:
                shared.tasks_done += 1
                _stream_stat(manifest, worker_id, requests=1)
            if opts.verbose and not opts.quiet:
                _log(opts, f"stream {worker_id}: {start}-{end - 1} ok ({human_bytes(end - start)})")
            return
        except (Cancelled, ValidatorMismatch, RangeError, RangeNotSatisfiable):
            raise
        except TransferError as exc:
            last_error = exc
            if not exc.transient:
                raise
            if attempt >= attempts:
                break
            delay = exc.retry_after
            if delay is None:
                delay = min(opts.retry_delay * (2 ** (attempt - 1)), 60.0)
            delay = min(delay, 300.0)
            delay += random.uniform(0, min(0.5, delay * 0.1))
            if opts.verbose and not opts.quiet:
                _log(
                    opts,
                    f"stream {worker_id}: {start}-{end - 1} failed ({exc}); "
                    f"retry {attempt}/{opts.retries} in {delay:.1f}s",
                )
            if shared.cancel.wait(delay):
                raise Cancelled("download cancelled")
        except OSError as exc:
            last_error = exc
            if attempt >= attempts:
                break
            delay = min(opts.retry_delay * (2 ** (attempt - 1)), 30.0)
            if opts.verbose and not opts.quiet:
                _log(opts, f"stream {worker_id}: I/O error ({exc}); retrying in {delay:.1f}s")
            if shared.cancel.wait(delay):
                raise Cancelled("download cancelled")

    with shared.state_lock:
        _stream_stat(manifest, worker_id, errors=1)
        shared.failed.append(
            {
                "start": start,
                "end": end,
                "error": str(last_error) if last_error else "unknown error",
            }
        )
    if opts.fail_fast:
        shared.note_fatal(last_error or TransferError("range failed"))
    else:
        _warn(
            opts,
            f"stream {worker_id}: giving up on {start}-{end - 1}: {last_error}",
        )


def _commit_block_segment(
    manifest: Manifest,
    store: DataStore,
    block_index: int,
    seg_start: int,
    seg_end: int,
    digest: str,
) -> None:
    from .coverage import add_fragment, finalize_block

    block_start, _, length = block_bounds(manifest.data, block_index)
    rel_start = seg_start - block_start
    rel_end = seg_end - block_start
    entry = manifest.data.setdefault("blocks", {}).get(str(block_index))
    if rel_start == 0 and rel_end == length and entry is None:
        # The segment is exactly the whole block, so its hash is the
        # canonical block hash. No extra read needed.
        manifest.data["blocks"][str(block_index)] = {"state": "done", "sha256": digest}
    else:
        add_fragment(manifest.data, block_index, rel_start, rel_end, digest)
        finalize_block(manifest.data, block_index, store)


def _stream_stat(
    manifest: Manifest, worker_id: int | None, *, requests: int = 0, bytes_: int = 0, errors: int = 0
) -> None:
    if worker_id is None:
        return
    streams = manifest.data.get("streams") or []
    if worker_id < len(streams):
        entry = streams[worker_id]
        entry["requests"] = int(entry.get("requests", 0)) + requests
        entry["bytes"] = int(entry.get("bytes", 0)) + bytes_
        entry["errors"] = int(entry.get("errors", 0)) + errors


def _monitor(
    manifest: Manifest,
    opts: FetchOptions,
    shared: SharedProgress,
    threads: list[threading.Thread],
    store: DataStore,
) -> None:
    last_save = time.monotonic()
    last_print = time.monotonic()
    show_progress = opts.progress and not opts.quiet and not opts.json_output
    interactive = show_progress and sys.stderr.isatty()
    try:
        while any(thread.is_alive() for thread in threads):
            if shared.cancel.is_set():
                break
            now = time.monotonic()
            if now - last_save >= 2.0:
                with shared.state_lock:
                    store.fsync()
                    manifest.save()
                last_save = now
            if show_progress and now - last_print >= (0.5 if interactive else 10.0):
                _print_progress(shared, interactive)
                last_print = now
            time.sleep(0.1)
        if interactive:
            _print_progress(shared, interactive)
            print(file=sys.stderr, flush=True)
    except KeyboardInterrupt:
        shared.interrupted = True
        shared.cancel.set()


def _print_progress(shared: SharedProgress, interactive: bool) -> None:
    total = shared.bytes_total or 1
    done = min(shared.bytes_done, shared.bytes_total)
    percent = 100.0 * done / total
    elapsed = max(0.001, time.monotonic() - shared.started_at)
    rate = done / elapsed
    line = (
        f"{percent:6.2f}%  {human_bytes(done)}/{human_bytes(shared.bytes_total)}  "
        f"{human_rate(rate)}  tasks {shared.tasks_done}/{shared.tasks_total}"
    )
    if interactive:
        print("\r" + line + "\x1b[K", end="", file=sys.stderr, flush=True)
    else:
        print(line, file=sys.stderr, flush=True)


def _fetch_without_ranges(manifest: Manifest, store: DataStore, opts: FetchOptions) -> dict:
    data = manifest.data
    size = data["size"]
    if size == 0:
        manifest.save()
        return _summary(manifest, ok=True, tasks_total=0, tasks_done=0, failed=[])
    if coverage_stats(data)["covered_bytes"] == size:
        manifest.save()
        _log(opts, "nothing to do: the file is already complete")
        return _summary(manifest, ok=True, tasks_total=0, tasks_done=0, failed=[])
    selected = opts.ranges or [(0, size)]
    if selected != [(0, size)]:
        raise UsageError(
            "this server does not support byte ranges; only a full download is possible"
        )
    if data.get("blocks"):
        _warn(opts, "discarding partial data: this server cannot resume byte ranges")
        _reset_blocks(manifest, store)
    data["ranges"] = {"last_requested": [[0, size]], "last_fetch_at": utcnow_iso()}
    proxies = assign_proxies(manifest, opts, max(1, opts.streams))[:1]
    data["streams"] = [
        {
            "id": 0,
            "proxy": proxies[0].display,
            "kind": proxies[0].kind,
            "requests": 0,
            "bytes": 0,
            "errors": 0,
        }
    ]
    manifest.save()
    shared = SharedProgress(
        cancel=opts.cancel_event or threading.Event(),
        state_lock=threading.Lock(),
        tasks_total=1,
        bytes_total=size,
    )
    attempts = max(0, opts.retries) + 1
    writer = store.writer(0, size)
    last_error: BaseException | None = None
    for attempt in range(1, attempts + 1):
        try:
            result = download_full(
                data["final_url"] or data["url"],
                total_size=size,
                writer=writer,
                proxy=proxies[0],
                opts=opts.request,
                expected_etag=data.get("etag"),
                expected_last_modified=data.get("last_modified"),
                cancel_event=shared.cancel,
            )
            writer.commit()
            _log(
                opts,
                f"full download complete ({human_bytes(result.bytes_received)})",
            )
            _hash_all_blocks(manifest, store)
            with shared.state_lock:
                shared.tasks_done = 1
                shared.bytes_done = size
                _stream_stat(manifest, 0, requests=1, bytes_=size)
                store.fsync()
                manifest.save()
            return _summary(manifest, ok=True, tasks_total=1, tasks_done=1, failed=[])
        except Cancelled:
            raise
        except ValidatorMismatch:
            raise
        except TransferError as exc:
            last_error = exc
            if not exc.transient or attempt >= attempts:
                break
            delay = exc.retry_after
            if delay is None:
                delay = min(opts.retry_delay * (2 ** (attempt - 1)), 60.0)
            delay = min(delay, 300.0)
            _warn(opts, f"full download failed ({exc}); retrying in {delay:.1f}s")
            if shared.cancel.wait(delay):
                raise Cancelled("download cancelled")
        except OSError as exc:
            last_error = exc
            if attempt >= attempts:
                break
            delay = min(opts.retry_delay * (2 ** (attempt - 1)), 30.0)
            if shared.cancel.wait(delay):
                raise Cancelled("download cancelled")
    _reset_blocks(manifest, store)
    with shared.state_lock:
        _stream_stat(manifest, 0, errors=1)
        manifest.save()
    raise last_error or TransferError("full download failed")


def _hash_all_blocks(manifest: Manifest, store: DataStore) -> None:
    data = manifest.data
    blocks = {}
    for index in range(data["block_count"]):
        start, end, _ = block_bounds(data, index)
        blocks[str(index)] = {"state": "done", "sha256": store.hash_range(start, end)}
    data["blocks"] = blocks


def _summary(
    manifest: Manifest,
    *,
    ok: bool,
    tasks_total: int,
    tasks_done: int,
    failed: list[dict],
) -> dict:
    stats = coverage_stats(manifest.data)
    return {
        "ok": ok,
        "manifest": manifest.path,
        "data": manifest.data_path,
        "output": manifest.output_path,
        "url": manifest.data["url"],
        "size": stats["size"],
        "block_size": manifest.data["block_size"],
        "block_count": manifest.data["block_count"],
        "blocks_done": stats["blocks_done"],
        "blocks_partial": stats["blocks_partial"],
        "blocks_pending": stats["blocks_pending"],
        "covered_bytes": stats["covered_bytes"],
        "remaining_bytes": stats["remaining_bytes"],
        "percent": stats["percent"],
        "tasks_total": tasks_total,
        "tasks_done": tasks_done,
        "failed_tasks": failed,
        "streams": manifest.data.get("streams") or [],
        "assembled": manifest.data.get("assembled"),
    }
