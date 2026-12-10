# cdm — portable multi-stream download manager

`cdm` is a curl/libcurl-backed command-line download manager written in Python.
It splits a download into byte ranges, fetches them concurrently, records a
SHA-256 hash for every completed block, and can resume or stitch together
partial downloads created by other `cdm` instances — even when those instances
used a different block size.

The design goals are:

- **Compact** — a slice stores only the bytes it downloaded. A 10-way split of
  a 10 GB file occupies about 10 GB in total, not 100 GB.
- **Resumable** — progress lives in a versioned JSON state file plus a compact
  data file. A crash loses at most a couple of seconds of recorded progress.
- **Portable** — manifest paths are relative to the manifest, and import/export
  uses byte coverage rather than instance-specific chunk boundaries.
- **Verifiable** — every block and partial fragment is hashed, and assembly
  checks the whole file before atomically publishing it.
- **Proxy-aware** — streams can be split between direct connections and one or
  more HTTP/SOCKS proxies, with optional per-stream pinning.
- **Safe by default** — ETag, Last-Modified and size changes stop a resume
  unless you explicitly override them.

## Install

### One-line installer (Linux and macOS)

```sh
wget -qO- https://raw.githubusercontent.com/kunshakolime/trixie-tricks/main/builds/cdm/install.sh | sh
```

The installer downloads the source to `~/.local/share/cdm/src`, creates a
private virtual environment in `~/.local/share/cdm/venv`, installs the
dependencies from `requirements.txt`, and symlinks a small launcher into a
directory on your `PATH` (`~/.local/bin` by default). Re-run the same command
to update.

Choose different locations or install a specific tag:

```sh
wget -qO- https://raw.githubusercontent.com/kunshakolime/trixie-tricks/main/builds/cdm/install.sh \
  | CDM_VERSION=v0.1.0 CDM_HOME="$HOME/apps/cdm" CDM_BIN_DIR="$HOME/bin" sh
```

Uninstall:

```sh
rm -f ~/.local/bin/cdm
rm -rf ~/.local/share/cdm
```

### From source

```sh
git clone https://github.com/kunshakolime/trixie-tricks.git
cd trixie-tricks/builds/cdm
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install -r requirements.txt
python3 -m cdm doctor
```

You can also run `python3 -m cdm ...` directly from the checkout.

## Requirements

- Python 3.10+
- the `venv` module for your Python (`python3-venv` on Debian/Ubuntu)
- libcurl development headers and a C compiler when no prebuilt `pycurl`
  wheel exists for your platform

The installer creates the virtual environment and installs dependencies for
you. If `pycurl` has to be compiled, install the build prerequisites first:

```sh
# Debian / Ubuntu
sudo apt install python3 python3-venv python3-dev libcurl4-openssl-dev build-essential

# Fedora
sudo dnf install python3 python3-devel libcurl-devel gcc

# macOS
xcode-select --install
```

`cdm doctor` prints the Python, pycurl and libcurl versions and shows any
environment proxy variables. Direct streams deliberately ignore
`http_proxy`/`https_proxy`/`all_proxy`; only `--proxy` and `--stream-proxy`
assignments are used.

## Quick start

A URL on its own downloads, verifies and assembles the file:

```sh
cdm https://example.com/big.iso -o big.iso
```

Re-run the same command to resume after a crash or network failure. If the
file is already complete, it verifies and reports that it is assembled.

The individual commands are still available when you want manual control:

```sh
cdm init https://example.com/big.iso -o big.iso   # probe + create state
cdm status big.iso                                 # inspect coverage
cdm fetch big.iso --streams 8                      # fetch only
cdm verify big.iso --whole                         # re-hash everything
cdm assemble big.iso                               # verify + publish
```

A positional argument to `status`/`fetch`/`verify`/`assemble`/`import`/`export`
can be the output name, the bundle directory, or the state file:

```sh
cdm status big.iso
cdm status big.iso.cdm
cdm fetch -m big.iso.cdm/state.json
```

A download is stored as a compact bundle directory:

```text
big.iso                      # final output (created by assemble)
big.iso.cdm/
  state.json                 # versioned JSON manifest
  data                       # only the bytes actually downloaded
```

Downloading a URL leaves the bundle in place and removes the compact data file
after a successful assembly. Use `--no-assemble` to stop after fetching,
`--keep-data` to keep the data after assembly, or `--range` to fetch only
selected byte ranges (partial ranges are not assembled automatically).

## How it works

1. `init` probes the URL (HEAD, then a `Range: bytes=0-0` GET if needed) for
   size, range support, `ETag` and `Last-Modified`, then creates the manifest
   and an empty compact data file.
2. `fetch` computes the missing byte intervals, splits them across the
   requested number of streams (1 HTTP request per stream by default, or capped
   with `--task-size`), and runs each stream with its own `pycurl` handle and
   proxy assignment.
3. Each task reserves a contiguous region of the compact data file. As each
   1 MiB block completes and passes SHA-256 hashing, it is committed to the
   logical map and flushed to disk every couple of seconds for resume safety.
4. Completed blocks are recorded as `done` with their SHA-256. Partially
   received blocks are recorded as `partial` with hashed fragments. The data
   file contains only those verified bytes; logical holes read as zeros.
5. `assemble` re-hashes all blocks (and the whole file), promotes fully covered
   fragments, streams the verified ranges into a temporary full-size output,
   and atomically renames it into place.

Defaults: **1 MiB** blocks, **1** stream, **3** retries, **30 s** connect
timeout, TLS verification **on**, environment proxies **ignored**.

### Ranges are HTTP-inclusive

Byte ranges use the same inclusive bounds as an HTTP `Range` header. Internally
everything is half-open, but on the command line:

| Spec | Meaning |
| --- | --- |
| `10-19` | bytes 10 through 19 (10 bytes) |
| `10-` | byte 10 to end of file |
| `-1024` | final 1024 bytes |
| `42` | the single byte at offset 42 |
| `0%-50%` | first half (exact fractional boundary) |
| `50%-100%` | second half |
| `1/2` | first half (`K/N` equal slice) |
| `2/2` | second half |
| `2/3` | middle third |

Percentages and `K/N` slices avoid manual offsets. Slices use
`floor(size * K / N)` boundaries, so consecutive slices tile the file exactly
with no overlap and no gaps: `1/2` + `2/2`, or `1/3` + `2/3` + `3/3`, always
cover the whole file.

Ranges are repeatable and comma-separated:

```sh
cdm fetch big.iso --range 0-1073741823 --range -268435456
cdm fetch big.iso --range 0%-50% --range 50%-100%
cdm fetch big.iso --range-file ranges.txt
cdm fetch big.iso --range 2/3
```

Lines in a range file may contain `#` comments.

## Safety: validators, `--force` and `--restart`

Before fetching, `cdm` re-probes the remote file and compares its size, ETag and
Last-Modified with the manifest:

- A **size change** is always fatal because it invalidates the block map.
  `--restart` discards the old blocks and starts over with the new size.
- An **ETag/Last-Modified change** is fatal by default. `--restart` discards
  partial data and begins a clean download; `--force` continues anyway and
  updates the manifest validators. `--force` is unsafe when the old and new
  files are different, because bytes from both versions may be mixed.
- If the server stops advertising range support, `--restart` switches to a
  single-stream full download. Without `--restart` the fact is an error.
- `--restart --no-check-remote` is rejected without touching partial data,
  because there is no fresh metadata to restart against.

Each range request also sends `If-Range` (when an ETag or Last-Modified is
known) and validates the returned `206` status, `Content-Range`, size and
validators. A server that ignores the range and returns `200` is reported
instead of silently writing the wrong bytes.

## Proxies

By default all streams connect directly. Add proxies to a round-robin pool:

```sh
# Alternate streams between direct and two proxies
cdm fetch big.iso --streams 6 \
    --proxy direct \
    --proxy http://127.0.0.1:8080 \
    --proxy socks5h://127.0.0.1:1080
```

Pin individual 0-based streams:

```sh
cdm fetch big.iso --streams 4 \
    --stream-proxy 0=direct \
    --stream-proxy 1=direct \
    --stream-proxy 2=http://proxy.example:3128 \
    --stream-proxy 3=socks5h://127.0.0.1:1080
```

Other proxy options:

- `--probe-proxy URL` — use a specific proxy for the metadata probe (default:
  the first `--proxy`, or direct).
- `--no-proxy` — force every stream direct; cannot be combined with other
  proxy flags.
- `--reuse-proxies` — when no `--proxy` is given, reuse the redacted proxy
  assignments recorded in the manifest. Credentials are never stored, so supply
  them again with `--stream-proxy`/`--proxy` if needed.

Supported schemes: `http`, `https`, `socks4`, `socks4a`, `socks5`, `socks5h`.
Proxy credentials in a proxy URL are kept in memory only; manifests store the
redacted form plus the proxy kind.

> Streams beyond the number of remaining range tasks are not started. A
> `--stream-proxy` pin for a stream that will not run produces a warning.

## Sharing partial downloads

### Export a portable bundle

```sh
cdm export big.iso --to /mnt/usb/big-iso-bundle
```

This writes a self-contained compact bundle:

```text
/mnt/usb/big-iso-bundle/
  big.iso.cdm/
    README.cdm.txt
    state.json
    data
```

The data file contains only the verified byte ranges that were exported, so it
needs no sparse-file support and is exactly as large as the useful payload.

Copy the directory to another machine and continue:

```sh
cdm fetch /mnt/usb/big-iso-bundle/big.iso
```

Export only selected ranges if desired:

```sh
cdm export big.iso --to bundle --range 0-4294967295
cdm export big.iso --to bundle --range 1/2
```

An already assembled download can be exported too; the output file is used as
the byte source. Existing bundles are not overwritten unless `--force` is given.

### Import from another instance

`import` merges verified bytes from a source bundle into the target,
independent of either instance's block size:

```sh
cdm import target.bin --from /media/usb/source.bin.cdm/state.json
```

The source's completed blocks and partial fragments are re-hashed against its
data file before anything is copied. (If the source has already been assembled
and its data file was removed, the source output is verified instead.) Verified
intervals are then intersected with the target's missing intervals and copied
with fresh target-side hashes.

Safety rules:

- Both manifests must describe the same size.
- They must share an identical ETag or Last-Modified. If they share no
  validator, `--force` is required.
- Overlapping bytes that disagree are an error by default. Use
  `--prefer target` to keep the target's bytes or `--prefer source` to overwrite
  the target with the source's verified bytes.
- `--no-verify-source` skips re-hashing the source (faster, less safe).
- `--dry-run` reports how many bytes would be adopted **without creating or
  modifying the target data file**.

You can also import from a bundle directory, or a directory containing exactly
one `*.cdm/state.json`:

```sh
cdm import target.bin --from /mnt/usb/bundle
cdm import target.bin --from /mnt/usb/bundle/source.bin.cdm
```

### Split a file between two instances

`K/N` selects the K-th of N equal parts, so you never compute offsets. A
single `K/N` range automatically gets its own bundle, which means two processes
can run at the same time against the same final output. If you omit `-o`, the
final output name comes from the URL; `-o` overrides it:

```sh
# Terminal / machine A — names derived from the URL (big.iso)
cdm https://example.com/big.iso -r 1/2 --streams 4

# Terminal / machine B, at the same time
cdm https://example.com/big.iso -r 2/2 --streams 4
```

Or choose the output name yourself; both slices still write to the same final
`big.iso` only when you stitch:

```sh
cdm https://example.com/big.iso -o big.iso -r 1/2
cdm https://example.com/big.iso -o big.iso -r 2/2
```

Either way, each command creates its own compact state:

- `big.iso.1of2.cdm/state.json` + `big.iso.1of2.cdm/data`
- `big.iso.2of2.cdm/state.json` + `big.iso.2of2.cdm/data`

Neither assembles on its own because neither covers the whole file. Each can
use its own `--proxy`, `--stream-proxy`, `--streams`, `--retries`, and so on.
The two data files together hold only the bytes downloaded by their slice; the
full remote size is never allocated twice.

When both finish, stitch them in one command:

```sh
cdm stitch big.iso.1of2.cdm/state.json big.iso.2of2.cdm/state.json
```

The target can also be given as the bundle directory or output name:

```sh
cdm stitch big.iso.1of2.cdm big.iso.2of2.cdm
```

`stitch` imports every source into the first manifest, verifies the merged
coverage, and atomically writes the output stored in that manifest (`big.iso`
here). Source bundles are left untouched, so you can stitch in a different
order or add more slices later:

```sh
cdm stitch big.iso.1of3.cdm big.iso.2of3.cdm big.iso.3of3.cdm
```

If the slices do not fully cover the file, `stitch` fails with a “still
missing” message; fetch the remaining bytes and run it again. Sources must
agree on size and share an identical ETag or Last-Modified, like `import`.

For a single instance, percentage ranges are a convenient alternative:

```sh
cdm fetch big.iso --range 0%-50%
cdm fetch big.iso --range 50%-100%
cdm assemble big.iso
```

Use the `K/N` form rather than byte ranges or percentages when you need
automatic separate bundle names for parallel instances.

## Command reference

| Command | Purpose |
| --- | --- |
| `cdm URL` | Download: probe, fetch, verify and assemble in one command; re-run to resume |
| `cdm init URL` | Probe a URL, create a manifest and compact data bundle |
| `cdm fetch [MANIFEST]` | Download missing or selected ranges |
| `cdm status [MANIFEST]` | Show coverage, validators, streams and missing ranges |
| `cdm verify [MANIFEST]` | Re-hash recorded blocks/fragments; `--whole` checks the whole file |
| `cdm assemble [MANIFEST]` | Verify and atomically publish the output |
| `cdm import [MANIFEST] --from PATH` | Merge verified ranges from another instance |
| `cdm stitch MANIFEST...` | Merge manifests and assemble the complete output |
| `cdm export [MANIFEST] --to DIR` | Write a portable compact bundle |
| `cdm doctor` | Show Python/libcurl/proxy environment diagnostics |

Common flags:

- `-m, --manifest PATH` — explicit manifest path.
- `--json` — machine-readable JSON on stdout.
- `-q, --quiet` — suppress progress and informational messages.
- `--no-progress` — disable the progress line, keep result messages.
- `-v, --verbose` — verbose diagnostics (including curl `VERBOSE` output).

`init` also accepts:

- `-o, --output NAME` — final output name (default derived from URL or
  `Content-Disposition`).
- `--data PATH` — override the compact data file path.
- `-b, --block-size SIZE` — verification block size (default `1MiB`, minimum
  4 KiB).
- `--force` — overwrite an existing manifest/data file.

`cdm URL` accepts the same network, proxy, range, retry and stream flags as
`fetch`, plus:

- `-o, --output NAME` — output filename; also determines the default bundle name.
- `-m, --manifest PATH` — explicit manifest path, useful when resuming.
- `--data PATH` — data path when creating a new download.
- `-b, --block-size SIZE` — verification block size at creation time.
- `-r, --range` — bytes, percentages, or `K/N` slices; a single `K/N` value
  automatically gets its own bundle (output name from URL or `-o`).
- `--range-file` — read ranges from a file.
- `--no-assemble` — fetch only, leaving the data for `cdm assemble`.
- `--keep-data` — keep the compact data file after assembling.

`fetch` also accepts:

- `-r, --range` — bytes (`10-19`, `10-`, `-1024`, `42`), percentages
  (`0%-50%`), or `K/N` slices (`1/2` = first half).
- `--range-file FILE` — read ranges from a file.
- `-s, --streams N` — concurrent streams (default 1).
- `--task-size SIZE` — maximum bytes per HTTP request (default: unlimited; split by `--streams`).
- `--retries N`, `--retry-delay SEC` — retry policy.
- `--force`, `--restart`, `--no-check-remote`, `--fail-fast`.
- `-H, --header 'Name: value'`, `--user USER:PASS`, `--user-agent`.
- `--insecure`, `--ipv4`, `--ipv6`, `--connect-timeout SEC`, `--timeout SEC`.
- `--low-speed BYTES/S`, `--low-speed-time SEC`, `--max-speed BYTES/S`.

Sizes accept forms such as `1048576`, `512KiB`, `1.5MiB`, or `4G`.

## Exit codes

| Code | Meaning |
| --- | --- |
| `0` | Success |
| `1` | Other expected error |
| `2` | Usage error |
| `3` | State/validator error (including a refused import) |
| `4` | Network/protocol error |
| `5` | Verification failure |
| `130` | Interrupted/cancelled |

## Limitations

- HTTP and HTTPS only.
- The server must support byte ranges for multi-stream or resumable fetch. A
  non-range server is downloaded in a single stream and cannot resume.
- The origin must reveal the file size through `Content-Length` (or a `206`
  `Content-Range` total). A chunked, non-range origin that never states its
  size cannot be downloaded.
- Running `fetch` again after assembly reports "already assembled" instead of
  recreating an empty data file. Use `fetch --restart` to deliberately download
  a fresh copy.
- Credentials are never persisted in the manifest. Pass `--user` (or URL
  credentials, for `init` only) on later runs.
- The same manifest should not be fetched concurrently by multiple processes;
  the lock prevents corruption but the second process waits briefly (30 s) and
  then fails with a lock-timeout error.
- Proxy credentials are not stored, so `--reuse-proxies` reuses only the
  redacted endpoint unless credentials are supplied again.
- A retry reuses its reservation, but failed tasks and imports can leave
  unreferenced bytes in the data file. Run `fetch --restart` to reclaim them.
- `stitch` copies source bytes into the target bundle before assembling, so
  peak disk usage can approach two copies of the file until you remove the
  source bundles.
