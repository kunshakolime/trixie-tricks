# cdm — portable multi-stream download manager

A `libcurl`-backed CLI download manager in Python. Downloads files in compact, resumable, SHA-256-verified bundles that can be split across machines or proxies and stitched together.

## Install

```sh
wget -qO- https://raw.githubusercontent.com/kunshakolime/trixie-tricks/main/builds/cdm/install.sh | sh
```

Re-run the same command to update. Uninstall with `rm -f ~/.local/bin/cdm && rm -rf ~/.local/share/cdm`.

<details>
<summary>From source / build prerequisites</summary>

Requires Python 3.10+ and `pycurl` build headers if no wheel exists:

```sh
# Debian / Ubuntu
sudo apt install python3 python3-venv python3-dev libcurl4-openssl-dev build-essential
```

```sh
git clone https://github.com/kunshakolime/trixie-tricks.git
cd trixie-tricks/builds/cdm
python3 -m venv .venv && . .venv/bin/activate
python3 -m pip install -r requirements.txt
python3 -m cdm doctor
```

</details>

## Getting started

Download a file (re-run the same command to resume if interrupted):

```sh
cdm https://example.com/big.iso -o big.iso
```

Use `-s N` for multiple streams, or `--verify` to re-hash and print the whole-file SHA-256 on assembly:

```sh
cdm https://example.com/big.iso -s 4 --verify
```

### Split & stitch across machines or proxies

Download equal `K/N` slices anywhere (each slice gets its own `<file>.KofN.cdm` bundle), then stitch them into the final file:

```sh
# Machine / terminal A
cdm https://example.com/big.iso -r 1/2 -s 4

# Machine / terminal B
cdm https://example.com/big.iso -r 2/2 -s 4

# Combine and assemble (auto-discovers big.iso.*of*.cdm)
cdm stitch big.iso
```

### Manual step-by-step control

```sh
cdm init https://example.com/big.iso -o big.iso   # probe + create bundle
cdm fetch big.iso -s 4                             # download missing ranges
cdm status big.iso                                 # inspect coverage
cdm verify big.iso --whole                         # re-hash blocks (+ whole file)
cdm assemble big.iso                               # build final output
```

All commands accept the output name, the `.cdm` bundle directory, or `state.json`.

## Ranges & proxies

Range specs (`-r/--range`, repeatable/comma-separated, or `--range-file FILE`):

- `10-19`, `10-`, `-1024`, `42` — HTTP-inclusive byte offsets
- `0%-50%`, `50%-100%` — percentages
- `1/2`, `2/2`, `2/3` — `K/N` equal slices (auto-creates separate bundles when used alone)

Proxies (`http`, `https`, `socks4`, `socks4a`, `socks5`, `socks5h`; env proxies are ignored by default):

```sh
# Round-robin pool (-x is an alias for --proxy)
cdm fetch big.iso -s 6 -x direct -x http://127.0.0.1:8080 -x socks5h://127.0.0.1:1080

# Pin specific 0-based streams
cdm fetch big.iso -s 4 --stream-proxy 0=direct --stream-proxy 2=http://proxy.example:3128
```

Other proxy flags: `--probe-proxy URL`, `--no-proxy`, `--reuse-proxies` (reuses redacted endpoints; supply credentials again if needed).

## Sharing bundles (`export` / `import`)

```sh
# Export verified bytes to a portable bundle directory (works even after assembly)
cdm export big.iso --to /mnt/usb/big-iso-bundle

# Resume on another machine, or merge into an existing download
cdm fetch /mnt/usb/big-iso-bundle/big.iso
cdm import target.bin --from /mnt/usb/big-iso-bundle
```

`import` and `stitch` require matching size and validator (`ETag` or `Last-Modified`, unless `--force`), re-hash source bytes (skip with `--no-verify-source`), and accept `--prefer target|source` and `--dry-run`.

## Command reference

| Command | Purpose |
| --- | --- |
| `cdm URL` | Probe, fetch, and assemble in one command |
| `cdm init URL` | Probe URL and create manifest + data bundle |
| `cdm fetch [TARGET]` | Download missing or selected ranges |
| `cdm status [TARGET]` | Show coverage, validators, streams, and missing ranges |
| `cdm verify [TARGET]` | Re-hash recorded blocks (`--whole` for whole-file SHA-256) |
| `cdm assemble [TARGET]` | Publish final output (`--verify` to re-hash) |
| `cdm stitch TARGET...` | Merge slice bundles and assemble |
| `cdm import [TARGET] --from PATH` | Merge verified ranges from another bundle |
| `cdm export [TARGET] --to DIR` | Export a portable bundle |
| `cdm doctor` | Show Python, `pycurl`, `libcurl`, and proxy env info |

Common flags: `-m/--manifest`, `-o/--output`, `-s/--streams N` (default `1`), `--task-size SIZE` (default: unlimited, split by `--streams`), `--retries N` (default `3`), `--retry-delay SEC`, `--restart`, `--force`, `--no-check-remote`, `--no-assemble`, `--keep-data`, `--verify`, `-H/--header`, `--user USER:PASS`, `--insecure`, `--ipv4`/`--ipv6`, `--max-speed`, `--json`, `-q/--quiet`, `-v/--verbose`.

## Exit codes & limits

- **Exit codes:** `0` ok, `1` error, `2` usage, `3` state/validator mismatch, `4` network/protocol error, `5` verification failure, `130` cancelled.
- **Limits:** HTTP/HTTPS only; servers without `Range` support download in 1 stream without resume; servers must provide `Content-Length` or `Content-Range` total; credentials are never saved in `state.json`; one writer lock per manifest (`30 s` timeout).
