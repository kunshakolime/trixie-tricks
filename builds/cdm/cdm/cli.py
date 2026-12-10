"""Command-line interface for cdm."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import signal
import sys
import threading

from . import __version__
from .assemble import assemble_manifest
from .fetch import (
    DEFAULT_BLOCK_SIZE,
    DEFAULT_RETRIES,
    DEFAULT_STREAMS,
    DEFAULT_TASK_SIZE,
    FetchOptions,
    init_download,
    run_fetch,
)
from .inspect import doctor, format_status, status_manifest, verify_manifest
from .manifest import (
    BUNDLE_SUFFIX,
    Manifest,
    manifest_path_for,
    manifest_path_for_base,
)
from .net import Cancelled, Proxy, RequestOptions
from .ranges import parse_range_files, parse_range_specs
from .transfer import export_to, import_from
from .util import (
    CdmError,
    NetworkError,
    StateError,
    UsageError,
    VerifyError,
    filename_from_url,
    human_bytes,
    parse_size,
)

PROG = "cdm"


def _size_arg(value: str) -> int:
    return parse_size(value)


def _shared_parents():
    display = argparse.ArgumentParser(add_help=False)
    display.add_argument("-q", "--quiet", action="store_true", help="suppress progress messages")
    display.add_argument("--json", action="store_true", help="print machine-readable JSON")
    display.add_argument("--no-progress", action="store_true", help="disable the progress line")
    display.add_argument("-v", "--verbose", action="store_true", help="verbose diagnostics")

    manifest_parent = argparse.ArgumentParser(add_help=False)
    manifest_parent.add_argument(
        "target", nargs="?", help="manifest path, output name, or bundle directory"
    )
    manifest_parent.add_argument("-m", "--manifest", help="manifest path")

    net_parent = argparse.ArgumentParser(add_help=False)
    net_parent.add_argument(
        "-H", "--header", action="append", default=[], metavar="'Name: value'", help="extra HTTP header"
    )
    net_parent.add_argument("--user", metavar="USER:PASS", help="HTTP basic/digest credentials")
    net_parent.add_argument(
        "--user-agent", default=f"{PROG}/{__version__} (+libcurl)", help="HTTP User-Agent"
    )
    net_parent.add_argument("--insecure", action="store_true", help="do not verify TLS certificates")
    net_parent.add_argument("--connect-timeout", type=float, default=30.0, metavar="SEC")
    net_parent.add_argument("--timeout", type=float, default=0.0, metavar="SEC", help="total request timeout (0 = none)")
    net_parent.add_argument("--low-speed", type=_size_arg, default=0, metavar="BYTES/S")
    net_parent.add_argument(
        "--low-speed-time", type=float, default=60.0, metavar="SEC",
        help="abort after this long below --low-speed",
    )
    net_parent.add_argument("--max-speed", type=_size_arg, default=0, metavar="BYTES/S")
    net_parent.add_argument("--ipv4", action="store_true", help="force IPv4")
    net_parent.add_argument("--ipv6", action="store_true", help="force IPv6")

    proxy_parent = argparse.ArgumentParser(add_help=False)
    proxy_parent.add_argument(
        "-x",
        "--proxy",
        action="append",
        default=[],
        metavar="URL",
        help=(
            "add a proxy to the round-robin pool; repeat for multiple proxies. "
            "Use 'direct' to include local-network streams."
        ),
    )
    proxy_parent.add_argument(
        "--stream-proxy",
        action="append",
        default=[],
        metavar="N=URL",
        help="pin stream N (0-based) to a proxy or direct; overrides --proxy for that stream",
    )
    proxy_parent.add_argument(
        "--no-proxy", action="store_true", help="force every stream to connect directly"
    )
    proxy_parent.add_argument(
        "--reuse-proxies",
        action="store_true",
        help="reuse proxy assignments recorded in the manifest when no --proxy is given",
    )
    proxy_parent.add_argument(
        "--probe-proxy", metavar="URL", help="proxy used for metadata probes (default: first --proxy)"
    )

    return display, manifest_parent, net_parent, proxy_parent


def build_download_parser() -> argparse.ArgumentParser:
    display, _, net_parent, proxy_parent = _shared_parents()
    parser = argparse.ArgumentParser(
        prog=PROG,
        parents=[net_parent, proxy_parent, display],
        description=(
            "Download a URL: probe it, fetch every missing byte range over multiple "
            "streams, verify the result, and assemble the output. Re-run the same "
            "command to resume."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  cdm https://example.com/big.iso -o big.iso\n"
            "  cdm https://example.com/big.iso -r 1/2   (first half, URL-named)\n"
            "  cdm https://example.com/big.iso -r 2/2   (second half)\n"
            "  cdm https://example.com/big.iso -o big.iso -r 2/3\n"
        ),
    )
    parser.add_argument("--version", action="version", version=f"{PROG} {__version__}")
    parser.add_argument("url", help="source URL")
    parser.add_argument("-o", "--output", help="output filename (default: derived from the URL/headers)")
    parser.add_argument("-m", "--manifest", help="manifest path (default: OUTPUT.cdm/state.json)")
    parser.add_argument("--data", help="compact data file (default: OUTPUT.cdm/data)")
    parser.add_argument(
        "-b", "--block-size", type=_size_arg, default=DEFAULT_BLOCK_SIZE, metavar="SIZE",
        help="verification block size at creation time (default: 1MiB)",
    )
    parser.add_argument(
        "-r", "--range", action="append", default=[], metavar="RANGE",
        help="10-19, 10-, -1024, 42, 0%%-50%%, or K/N (1/2 = first half, 2/2 = second); "
        "a single K/N range gets its own bundle automatically",
    )
    parser.add_argument("--range-file", action="append", default=[], metavar="FILE")
    parser.add_argument("-s", "--streams", type=int, default=DEFAULT_STREAMS, metavar="N")
    parser.add_argument(
        "--task-size", type=_size_arg, default=None, metavar="SIZE",
        help="maximum bytes per HTTP request (default: unlimited; split by --streams)",
    )
    parser.add_argument("--retries", type=int, default=DEFAULT_RETRIES, metavar="N")
    parser.add_argument("--retry-delay", type=float, default=1.0, metavar="SEC")
    parser.add_argument(
        "--force", action="store_true",
        help="overwrite an existing output and continue despite validator changes (unsafe)",
    )
    parser.add_argument("--restart", action="store_true", help="discard partial data and start over")
    parser.add_argument("--no-check-remote", action="store_true", help="skip the initial remote probe")
    parser.add_argument("--fail-fast", action="store_true", help="cancel all streams after one range fails")
    parser.add_argument(
        "--no-assemble", action="store_true",
        help="fetch only; leave the verified data for a later `cdm assemble`",
    )
    parser.add_argument(
        "--verify", action="store_true",
        help="re-hash blocks and compute whole-file SHA-256 during assembly",
    )
    parser.add_argument("--keep-data", dest="keep_data", action="store_true", help="keep the compact data file after assembly")
    parser.set_defaults(func=cmd_download)
    return parser


def _looks_like_url(value: str) -> bool:
    return "://" in value and not value.startswith("-")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description=(
            "Portable, compact, resumable, multi-stream download manager backed by libcurl. "
            "Run `cdm URL` to download a file; the subcommands below give manual "
            "control. Byte ranges use inclusive bounds, just like HTTP Range requests."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  cdm https://example.com/big.iso -o big.iso\n"
            "  cdm https://example.com/big.iso -r 1/2       (first half, URL-named)\n"
            "  cdm https://example.com/big.iso -r 2/2       (second half)\n"
            "  cdm init https://example.com/big.iso -o big.iso\n"
            "  cdm fetch big.iso.cdm/state.json --range 0-1073741823 --streams 4\n"
            "  cdm stitch big.iso.1of2.cdm/state.json big.iso.2of2.cdm/state.json\n"
            "  cdm fetch big.iso.cdm/state.json --proxy direct --proxy socks5h://127.0.0.1:1080\n"
            "  cdm import big.iso.cdm/state.json --from-manifest /mnt/usb/big.iso.cdm/state.json\n"
            "  cdm assemble big.iso.cdm/state.json\n"
        ),
    )
    parser.add_argument("--version", action="version", version=f"{PROG} {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    display, manifest_parent, net_parent, proxy_parent = _shared_parents()
    # ------------------------------------------------------------------ init
    p = sub.add_parser(
        "init",
        parents=[net_parent, proxy_parent, display],
        help="probe a URL and create a manifest + compact data bundle",
        description="Probe a URL and create a portable manifest plus a compact data file.",
    )
    p.add_argument("url", help="source URL")
    p.add_argument("-o", "--output", help="final output filename (default: derived from URL/headers)")
    p.add_argument("-m", "--manifest", help="manifest path (default: OUTPUT.cdm/state.json)")
    p.add_argument("--data", help="compact data file (default: OUTPUT.cdm/data)")
    p.add_argument(
        "-b", "--block-size", type=_size_arg, default=DEFAULT_BLOCK_SIZE, metavar="SIZE",
        help="verification block size, e.g. 1MiB (default: 1MiB)",
    )
    p.add_argument("--force", action="store_true", help="overwrite an existing manifest/data file")
    p.set_defaults(func=cmd_init)

    # ----------------------------------------------------------------- fetch
    p = sub.add_parser(
        "fetch",
        parents=[manifest_parent, net_parent, proxy_parent, display],
        help="download pending/selected byte ranges",
        description=(
            "Download selected ranges (or everything still missing). Each stream gets its own "
            "curl handle and proxy assignment. Successful blocks are hashed and recorded."
        ),
    )
    p.add_argument(
        "-r", "--range", action="append", default=[], metavar="RANGE",
        help="10-19, 10-, -1024, 42, 0%%-50%%, or K/N (1/2 = first half, 2/2 = second); "
        "repeatable/comma-separated",
    )
    p.add_argument("--range-file", action="append", default=[], metavar="FILE", help="read ranges from FILE")
    p.add_argument("-s", "--streams", type=int, default=DEFAULT_STREAMS, metavar="N")
    p.add_argument(
        "--task-size", type=_size_arg, default=None, metavar="SIZE",
        help="maximum bytes per HTTP request (default: unlimited; split by --streams)",
    )
    p.add_argument("--retries", type=int, default=DEFAULT_RETRIES, metavar="N")
    p.add_argument("--retry-delay", type=float, default=1.0, metavar="SEC")
    p.add_argument("--force", action="store_true", help="continue despite validator changes (unsafe)")
    p.add_argument(
        "--restart", action="store_true",
        help="discard all partial data and start a fresh download of the current remote file",
    )
    p.add_argument("--no-check-remote", action="store_true", help="skip the initial HEAD/range probe")
    p.add_argument("--fail-fast", action="store_true", help="cancel all streams after one range fails")
    p.set_defaults(func=cmd_fetch)

    # ---------------------------------------------------------------- status
    p = sub.add_parser(
        "status",
        parents=[manifest_parent, display],
        help="show coverage, validators, proxies, and remaining ranges",
    )
    p.set_defaults(func=cmd_status)

    # ---------------------------------------------------------------- verify
    p = sub.add_parser(
        "verify",
        parents=[manifest_parent, display],
        help="re-hash recorded blocks/fragments (and optionally the whole file)",
    )
    p.add_argument("--quick", action="store_true", help="validate manifest/state only, do not re-hash data")
    p.add_argument("--whole", action="store_true", help="also verify the whole-file SHA-256")
    p.set_defaults(func=cmd_verify)

    # -------------------------------------------------------------- assemble
    p = sub.add_parser(
        "assemble",
        parents=[manifest_parent, display],
        help="verify all blocks and atomically create the final output",
    )
    p.add_argument("-o", "--output", help="override the manifest output path")
    p.add_argument("--force", action="store_true", help="overwrite an existing output")
    p.add_argument("--keep-data", dest="keep_data", action="store_true", help="keep the compact data file after assembly")
    p.add_argument("--verify", action="store_true", default=False, help="re-hash blocks and compute whole-file SHA-256")
    p.set_defaults(func=cmd_assemble)

    # ---------------------------------------------------------------- import
    p = sub.add_parser(
        "import",
        parents=[manifest_parent, display],
        help="merge verified ranges from another bundle, regardless of block layout",
    )
    p.add_argument(
        "--from", "--from-manifest", dest="from_manifest", required=True, metavar="PATH",
        help="source manifest file or directory containing one",
    )
    p.add_argument("--from-data", dest="from_data", metavar="FILE", help="override the source data file")
    p.add_argument("--force", action="store_true", help="allow merging despite validator differences")
    p.add_argument(
        "--prefer", choices=("error", "target", "source"), default="error",
        help="what to do when overlapping bytes disagree (default: error)",
    )
    p.add_argument("--dry-run", action="store_true", help="report how many bytes would be adopted")
    p.add_argument("--no-verify-source", action="store_true", help="trust source hashes without re-hashing")
    p.set_defaults(func=cmd_import)

    # ---------------------------------------------------------------- stitch
    p = sub.add_parser(
        "stitch",
        parents=[display],
        help="merge one or more manifests and assemble the complete output",
        description=(
            "Import every source manifest listed into the first (target) manifest, "
            "then verify and assemble the complete file. Use this after downloading "
            "different slices in parallel, for example --range 1/2 and --range 2/2."
        ),
    )
    p.add_argument(
        "manifests", nargs="+", metavar="MANIFEST",
        help="target manifest followed by one or more source manifests",
    )
    p.add_argument("-o", "--output", help="override the target output path")
    p.add_argument("--force", action="store_true", help="allow merging despite validator differences and overwrite output")
    p.add_argument("--keep-data", dest="keep_data", action="store_true", help="keep the target data file after assembling")
    p.add_argument(
        "--prefer", choices=("error", "target", "source"), default="error",
        help="what to do when overlapping bytes disagree (default: error)",
    )
    p.add_argument("--no-verify-source", action="store_true", help="trust source hashes without re-hashing")
    p.add_argument("--verify", action="store_true", default=False, help="re-hash blocks and compute whole-file SHA-256 during assembly")
    p.set_defaults(func=cmd_stitch)

    # ---------------------------------------------------------------- export
    p = sub.add_parser(
        "export",
        parents=[manifest_parent, display],
        help="write a portable manifest + compact data bundle for another machine",
    )
    p.add_argument("--to", required=True, metavar="DIR", help="destination directory")
    p.add_argument("-r", "--range", action="append", default=[], metavar="RANGE", help="export only these ranges (byte, percent, or K/N)")
    p.add_argument("--range-file", action="append", default=[], metavar="FILE")
    p.add_argument("--force", action="store_true", help="overwrite an existing bundle")
    p.add_argument("--no-verify-source", action="store_true", help="trust source hashes without re-hashing")
    p.set_defaults(func=cmd_export)

    # ---------------------------------------------------------------- doctor
    p = sub.add_parser(
        "doctor", parents=[display], help="show libcurl/pycurl environment diagnostics"
    )
    p.set_defaults(func=cmd_doctor)

    return parser


def _make_request(args) -> RequestOptions:
    if not math.isfinite(args.connect_timeout) or args.connect_timeout <= 0:
        raise UsageError("--connect-timeout must be a positive number")
    if not math.isfinite(args.timeout) or args.timeout < 0:
        raise UsageError("--timeout must be zero or a positive number")
    if args.low_speed < 0:
        raise UsageError("--low-speed must be zero or positive")
    if not math.isfinite(args.low_speed_time) or args.low_speed_time < 0:
        raise UsageError("--low-speed-time must be zero or a positive number")
    if args.max_speed < 0:
        raise UsageError("--max-speed must be zero or positive")
    return RequestOptions(
        user_agent=args.user_agent,
        userpwd=args.user,
        headers=list(args.header or []),
        insecure=args.insecure,
        connect_timeout=args.connect_timeout,
        timeout=args.timeout,
        low_speed_limit=args.low_speed,
        low_speed_time=args.low_speed_time,
        max_speed=args.max_speed,
        ipv4=args.ipv4,
        ipv6=args.ipv6,
        verbose=args.verbose,
    )


def _parse_proxies(args) -> tuple[list[Proxy], dict[int, Proxy], Proxy | None]:
    proxies = [Proxy.parse(value) for value in (args.proxy or [])]
    pinned: dict[int, Proxy] = {}
    for raw in args.stream_proxy or []:
        if "=" not in raw:
            raise UsageError(f"--stream-proxy expects N=URL, got {raw!r}")
        number, spec = raw.split("=", 1)
        try:
            worker = int(number)
        except ValueError as exc:
            raise UsageError(f"invalid stream number in --stream-proxy {raw!r}") from exc
        if worker < 0:
            raise UsageError(f"invalid stream number in --stream-proxy {raw!r}")
        if worker in pinned:
            raise UsageError(f"stream {worker} was specified more than once")
        pinned[worker] = Proxy.parse(spec)
    probe_proxy = Proxy.parse(args.probe_proxy) if args.probe_proxy else None
    if args.no_proxy and (proxies or pinned or probe_proxy):
        raise UsageError("--no-proxy cannot be combined with --proxy/--stream-proxy/--probe-proxy")
    return proxies, pinned, probe_proxy


def _print_json(obj) -> None:
    print(json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False))


def _manifest_from_args(args) -> str:
    return manifest_path_for(getattr(args, "target", None), getattr(args, "manifest", None))


def _ranges_from_args(args, size: int) -> list[tuple[int, int]] | None:
    values = list(getattr(args, "range", []) or [])
    files = list(getattr(args, "range_file", []) or [])
    if not values and not files:
        return None
    intervals = parse_range_specs(values, size) + parse_range_files(files, size)
    if not intervals:
        raise UsageError("no valid ranges were specified")
    return intervals


_SLICE_LABEL_RE = re.compile(r"^\s*(\d+)\s*/\s*(\d+)\s*$")


def _range_slice_label(args) -> str | None:
    """Return e.g. ``1of2`` when exactly one range is a ``K/N`` slice."""
    values = list(getattr(args, "range", []) or [])
    files = list(getattr(args, "range_file", []) or [])
    if files or len(values) != 1:
        return None
    m = _SLICE_LABEL_RE.match(values[0].strip())
    if not m:
        return None
    return f"{int(m.group(1))}of{int(m.group(2))}"


def cmd_init(args) -> int:
    if args.ipv4 and args.ipv6:
        raise UsageError("--ipv4 and --ipv6 are mutually exclusive")
    proxies, pinned, probe_proxy = _parse_proxies(args)
    if pinned:
        raise UsageError("--stream-proxy is only valid for fetch")
    proxy = probe_proxy or (proxies[0] if proxies else Proxy.direct())
    manifest = init_download(
        args.url,
        output=args.output,
        manifest_path=args.manifest,
        data_path=args.data,
        block_size=args.block_size,
        proxy=proxy,
        request=_make_request(args),
        force=args.force,
        quiet=args.quiet,
    )
    report = {
        "ok": True,
        "manifest": manifest.path,
        "data": manifest.data_path,
        "output": manifest.output_path,
        "url": manifest.data["url"],
        "final_url": manifest.data["final_url"],
        "size": manifest.data["size"],
        "block_size": manifest.data["block_size"],
        "block_count": manifest.data["block_count"],
        "accept_ranges": manifest.data["accept_ranges"],
        "etag": manifest.data["etag"],
        "last_modified": manifest.data["last_modified"],
    }
    if args.json:
        _print_json(report)
    else:
        print(f"Initialized {manifest.path}")
        print(f"  URL:       {report['url']}")
        print(f"  Size:      {human_bytes(report['size'])} ({report['size']} bytes)")
        print(f"  Ranges:    {'yes' if report['accept_ranges'] else 'no (single-stream only)'}")
        print(f"  Blocks:    {report['block_count']} x {human_bytes(report['block_size'])}")
        print(f"  Data:      {manifest.data_path}")
        print(f"  Output:    {manifest.output_path}")
        if report["etag"]:
            print(f"  ETag:      {report['etag']}")
        if report["last_modified"]:
            print(f"  Last-Mod:  {report['last_modified']}")
    return 0


def _validate_fetch_args(args) -> None:
    if args.ipv4 and args.ipv6:
        raise UsageError("--ipv4 and --ipv6 are mutually exclusive")
    if not (1 <= args.streams <= 64):
        raise UsageError("--streams must be between 1 and 64")
    if args.retries < 0:
        raise UsageError("--retries must be >= 0")
    if args.task_size is not None and args.task_size <= 0:
        raise UsageError("--task-size must be positive")
    if not math.isfinite(args.retry_delay) or args.retry_delay < 0:
        raise UsageError("--retry-delay must be zero or a positive number")


def _build_fetch_options(args, ranges, proxies, pinned, probe_proxy) -> FetchOptions:
    return FetchOptions(
        ranges=ranges,
        streams=args.streams,
        task_size=args.task_size if args.task_size is not None else DEFAULT_TASK_SIZE,
        retries=args.retries,
        retry_delay=args.retry_delay,
        proxies=proxies,
        stream_proxies=pinned,
        reuse_proxies=args.reuse_proxies,
        no_proxy=args.no_proxy,
        probe_proxy=probe_proxy,
        request=_make_request(args),
        force=args.force,
        restart=args.restart,
        check_remote=not args.no_check_remote,
        fail_fast=args.fail_fast,
        quiet=args.quiet,
        verbose=args.verbose,
        json_output=args.json,
        progress=not args.no_progress,
    )


def _run_fetch_interruptible(manifest_path: str, opts: FetchOptions) -> dict:
    if threading.current_thread() is not threading.main_thread():
        return run_fetch(manifest_path, opts)
    cancel = threading.Event()
    opts.cancel_event = cancel
    old_int = signal.getsignal(signal.SIGINT)
    old_term = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGINT, lambda signum, frame: cancel.set())
    signal.signal(signal.SIGTERM, lambda signum, frame: cancel.set())
    try:
        return run_fetch(manifest_path, opts)
    finally:
        signal.signal(signal.SIGINT, old_int)
        signal.signal(signal.SIGTERM, old_term)


def _print_fetch_report(args, report: dict, *, assembled: dict | None = None) -> None:
    if args.json:
        payload = dict(report)
        payload["assemble_result"] = assembled
        _print_json(payload)
        return
    print(
        f"Progress: {report['percent']:.2f}%  "
        f"({human_bytes(report['covered_bytes'])} / {human_bytes(report['size'])})"
    )
    print(f"Manifest: {report['manifest']}")
    if report["failed_tasks"]:
        print(f"Failed tasks: {len(report['failed_tasks'])}", file=sys.stderr)
        for failed in report["failed_tasks"][:10]:
            print(
                f"  {failed['start']}-{failed['end'] - 1}: {failed['error']}",
                file=sys.stderr,
            )
    elif assembled is not None:
        verb = "Already assembled" if assembled.get("already_assembled") else "Assembled"
        print(f"{verb}: {assembled['output']}")
        if assembled.get("sha256"):
            print(f"SHA-256: {assembled['sha256']}")
        print(
            f"Data kept: {'yes' if assembled['data_kept'] else 'no (removed after assembly)'}"
        )
    elif report.get("assembled") and report["remaining_bytes"] == 0:
        print(f"Already assembled: {report['output']}")
    elif report["remaining_bytes"] == 0:
        print("Download complete. Run `cdm assemble` to verify and create the output.")
    else:
        print(f"Remaining: {human_bytes(report['remaining_bytes'])}")


def cmd_fetch(args) -> int:
    _validate_fetch_args(args)
    manifest_path = _manifest_from_args(args)
    # Parse ranges against the manifest size so open-ended/suffix ranges work.
    manifest = Manifest.load(manifest_path)
    ranges = _ranges_from_args(args, manifest.data["size"])
    proxies, pinned, probe_proxy = _parse_proxies(args)
    opts = _build_fetch_options(args, ranges, proxies, pinned, probe_proxy)
    report = _run_fetch_interruptible(manifest_path, opts)
    _print_fetch_report(args, report)
    return 0 if report["ok"] else 4


def _prepare_download(args, proxies, probe_proxy) -> tuple[str, Manifest]:
    """Find an existing manifest or initialize a new download."""
    label = _range_slice_label(args)
    explicit_base = os.path.abspath(args.output) if args.output else None
    # Without -o, derive the base name from the URL so that sibling slices
    # share one final output but get distinct bundles.
    base = explicit_base or os.path.abspath(filename_from_url(args.url))
    if args.manifest:
        explicit_manifest = os.path.abspath(args.manifest)
        if os.path.isdir(explicit_manifest) or explicit_manifest.endswith(BUNDLE_SUFFIX):
            manifest_path = manifest_path_for(explicit_manifest, None)
        else:
            manifest_path = explicit_manifest
    else:
        manifest_path = manifest_path_for_base(base + (f".{label}" if label else ""))

    if os.path.isfile(manifest_path):
        if args.data:
            raise UsageError(
                "--data is only used when a download is created; the data path is "
                "already stored in the manifest"
            )
        return manifest_path, Manifest.load(manifest_path)

    data_path = args.data
    proxy = probe_proxy or (proxies[0] if proxies else Proxy.direct())
    manifest = init_download(
        args.url,
        output=base if (explicit_base or label) else None,
        manifest_path=manifest_path,
        data_path=data_path,
        block_size=args.block_size,
        proxy=proxy,
        request=_make_request(args),
        force=args.force,
        quiet=args.quiet,
    )
    return manifest_path, manifest


def cmd_download(args) -> int:
    _validate_fetch_args(args)
    proxies, pinned, probe_proxy = _parse_proxies(args)
    manifest_path, manifest = _prepare_download(args, proxies, probe_proxy)
    ranges = _ranges_from_args(args, manifest.data["size"])
    opts = _build_fetch_options(args, ranges, proxies, pinned, probe_proxy)
    report = _run_fetch_interruptible(manifest_path, opts)

    assembled = None
    if report["ok"] and report["remaining_bytes"] == 0 and not args.no_assemble:
        assembled = assemble_manifest(
            manifest_path,
            output=args.output,
            force=args.force,
            keep_data=args.keep_data,
            verify=args.verify,
        )
    _print_fetch_report(args, report, assembled=assembled)
    return 0 if report["ok"] else 4


def cmd_status(args) -> int:
    report = status_manifest(_manifest_from_args(args))
    if args.json:
        _print_json(report)
    else:
        print(format_status(report))
    return 0


def cmd_verify(args) -> int:
    report = verify_manifest(
        _manifest_from_args(args), deep=not args.quick, whole=args.whole
    )
    if args.json:
        _print_json(report)
    else:
        print(f"Manifest OK: {report['manifest']}")
        print(f"Verified blocks: {report['blocks_done']} done, {report['blocks_partial']} partial")
        print(f"Bytes re-hashed: {human_bytes(report['bytes_checked'])}")
        print(f"Coverage: {report['percent']:.2f}%")
        if report.get("whole_sha256"):
            print(f"Whole SHA-256: {report['whole_sha256']}")
    return 0


def cmd_assemble(args) -> int:
    report = assemble_manifest(
        _manifest_from_args(args),
        output=args.output,
        force=args.force,
        keep_data=args.keep_data,
        verify=args.verify,
    )
    if args.json:
        _print_json(report)
    else:
        if report["already_assembled"]:
            print(f"Already assembled: {report['output']}")
        else:
            print(f"Assembled: {report['output']}")
        print(f"Size: {human_bytes(report['size'])}")
        if report.get("sha256"):
            print(f"SHA-256: {report['sha256']}")
        print(f"Data kept: {'yes' if report['data_kept'] else 'no (removed after assembly)'}")
    return 0


def cmd_import(args) -> int:
    report = import_from(
        _manifest_from_args(args),
        args.from_manifest,
        source_data=args.from_data,
        force=args.force,
        prefer=args.prefer,
        dry_run=args.dry_run,
        verify_source=not args.no_verify_source,
    )
    if args.json:
        _print_json(report)
    else:
        prefix = "Would adopt" if report["dry_run"] else "Adopted"
        print(f"{prefix} {human_bytes(report['adopted_bytes'])} from {report['source_manifest']}")
        print(
            f"Coverage: {report['target_percent_before']:.2f}% -> "
            f"{report['target_percent_after']:.2f}%"
        )
        if report["conflicts"]:
            print(f"Conflicts: {report['conflicts']}", file=sys.stderr)
            for message in report["conflict_messages"][:10]:
                print(f"  {message}", file=sys.stderr)
        print(f"Manifest: {report['manifest']}")
    return 0


def _discover_slice_manifests(target: str) -> list[str]:
    import glob
    import re

    base = os.path.abspath(target)
    pattern = f"{glob.escape(base)}.*of*{BUNDLE_SUFFIX}"
    found: list[tuple[int, int, str]] = []
    for bundle in glob.glob(pattern):
        state = os.path.join(bundle, "state.json")
        if not os.path.isfile(state):
            continue
        suffix = bundle[len(base) + 1 : -len(BUNDLE_SUFFIX)]
        m = re.fullmatch(r"(\d+)of(\d+)", suffix)
        if m:
            found.append((int(m.group(1)), int(m.group(2)), state))
    found.sort()
    return [state for _, _, state in found]


def cmd_stitch(args) -> int:
    if len(args.manifests) == 1:
        discovered = _discover_slice_manifests(args.manifests[0])
        if discovered:
            manifests = discovered
        else:
            manifests = [manifest_path_for(args.manifests[0], None)]
    else:
        manifests = [manifest_path_for(m, None) for m in args.manifests]

    target = manifests[0]

    imports = []
    for source in manifests[1:]:
        imports.append(
            import_from(
                target,
                source,
                force=args.force,
                prefer=args.prefer,
                verify_source=not args.no_verify_source,
            )
        )

    result = assemble_manifest(
        target,
        output=args.output,
        force=args.force,
        keep_data=args.keep_data,
        verify=args.verify,
    )

    if args.json:
        _print_json({"manifest": target, "imports": imports, "assemble": result})
    else:
        for report in imports:
            print(
                f"Adopted {human_bytes(report['adopted_bytes'])} from "
                f"{report['source_manifest']}"
            )
        verb = "Already assembled" if result["already_assembled"] else "Stitched"
        print(f"{verb}: {result['output']}")
        print(f"Size: {human_bytes(result['size'])}")
        if result.get("sha256"):
            print(f"SHA-256: {result['sha256']}")
        print(f"Data kept: {'yes' if result['data_kept'] else 'no (removed after assembly)'}")
    return 0


def cmd_export(args) -> int:
    manifest_path = _manifest_from_args(args)
    manifest = Manifest.load(manifest_path)
    ranges = _ranges_from_args(args, manifest.data["size"])
    report = export_to(
        manifest_path,
        args.to,
        ranges=ranges,
        force=args.force,
        verify_source=not args.no_verify_source,
    )
    if args.json:
        _print_json(report)
    else:
        print(f"Exported {human_bytes(report['exported_bytes'])} to {report['manifest']}")
        print(f"Data: {report['data']}")
        print(f"Coverage: {report['percent']:.2f}%")
        if not report["fully_exported"]:
            print("This bundle is partial; fetch the rest with `cdm fetch` after copying it.")
    return 0


def cmd_doctor(args) -> int:
    report = doctor()
    if args.json:
        _print_json(report)
    else:
        print(f"cdm:      {report['cdm_version']}")
        print(f"python:   {report['python']}")
        print(f"platform: {report['platform']}")
        print(f"curl:     {report['pycurl']}")
        if report["environment_proxies"]:
            print("environment proxy variables (ignored by direct streams):")
            for key, value in sorted(report["environment_proxies"].items()):
                print(f"  {key}={value}")
        else:
            print("environment proxies: none")
        print(report["note"])
    return 0


_SUBCOMMANDS = frozenset(
    {"init", "fetch", "status", "verify", "assemble", "import", "stitch", "export", "doctor"}
)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # Any URL argument (when not invoking a subcommand) means "download it",
    # so flags like -x/--proxy can appear either before or after the URL.
    use_download = bool(argv) and argv[0] not in _SUBCOMMANDS and any(_looks_like_url(a) for a in argv)
    parser = build_download_parser() if use_download else build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        print("cdm: interrupted", file=sys.stderr)
        return 130
    except BrokenPipeError:
        return 0
    except VerifyError as exc:
        print(f"cdm: verification failed: {exc}", file=sys.stderr)
        return exc.exit_code
    except (UsageError, StateError, NetworkError, Cancelled) as exc:
        prefix = "usage error" if isinstance(exc, UsageError) else "error"
        print(f"cdm: {prefix}: {exc}", file=sys.stderr)
        return exc.exit_code
    except CdmError as exc:
        print(f"cdm: error: {exc}", file=sys.stderr)
        return exc.exit_code
    except OSError as exc:
        print(f"cdm: I/O error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
