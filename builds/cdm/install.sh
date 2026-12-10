#!/bin/sh
# cdm installer.
#
# Downloads the cdm source, creates a dedicated virtual environment under
# ~/.local/share/cdm, installs its Python dependencies there, and symlinks
# the launcher into a directory on your PATH.
#
# Environment:
#   CDM_REPO        GitHub repository, default "kunshakolime/trixie-tricks"
#   CDM_VERSION     branch or tag to install, default "main"
#   CDM_HOME        install directory, default "$XDG_DATA_HOME/cdm"
#   CDM_BIN_DIR     symlink directory, default a writable directory on PATH
#   CDM_PYTHON      Python interpreter, default "python3"
#   CDM_ARCHIVE_URL override the source archive URL (mirrors/testing)
#
# Example:
#   wget -qO- https://raw.githubusercontent.com/kunshakolime/trixie-tricks/main/builds/cdm/install.sh | sh

set -eu

REPO="${CDM_REPO:-kunshakolime/trixie-tricks}"
VERSION="${CDM_VERSION:-main}"
PYTHON="${CDM_PYTHON:-python3}"
DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
CDM_HOME="${CDM_HOME:-$DATA_HOME/cdm}"
BIN_DIR="${CDM_BIN_DIR:-}"
ARCHIVE_URL="${CDM_ARCHIVE_URL:-}"

say() { printf '%s\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }

fetch() {
    url=$1
    out=$2
    if command -v wget >/dev/null 2>&1; then
        wget -qO "$out" "$url"
    elif command -v curl >/dev/null 2>&1; then
        curl -fsSL -o "$out" "$url"
    else
        die "wget or curl is required"
    fi
}

command -v "$PYTHON" >/dev/null 2>&1 || die "$PYTHON was not found"
"$PYTHON" - <<'PY' || die "Python 3.10 or newer is required"
import sys
raise SystemExit(0 if sys.version_info >= (3, 10) else 1)
PY

# Prefer a directory that is already on PATH. Fall back to ~/.local/bin and
# print an export line when it is not.
if [ -z "$BIN_DIR" ]; then
    case ":$PATH:" in
        *":$HOME/.local/bin:"*) BIN_DIR="$HOME/.local/bin" ;;
        *)
            if [ -d /usr/local/bin ] && [ -w /usr/local/bin ]; then
                BIN_DIR=/usr/local/bin
            else
                BIN_DIR="$HOME/.local/bin"
            fi
            ;;
    esac
fi

if [ -z "$ARCHIVE_URL" ]; then
    case "$VERSION" in
        main|master)
            ARCHIVE_URL="https://github.com/$REPO/archive/refs/heads/$VERSION.tar.gz"
            ;;
        v*)
            ARCHIVE_URL="https://github.com/$REPO/archive/refs/tags/$VERSION.tar.gz"
            ;;
        *)
            ARCHIVE_URL="https://github.com/$REPO/archive/refs/tags/v$VERSION.tar.gz"
            ;;
    esac
fi

tmp=$(mktemp -d 2>/dev/null || mktemp -d -t cdm)
trap 'rm -rf "$tmp"' 0 1 2 15

say "Downloading cdm ($VERSION)..."
fetch "$ARCHIVE_URL" "$tmp/cdm.tar.gz" || die "could not download $ARCHIVE_URL"
mkdir -p "$tmp/src"
tar -xzf "$tmp/cdm.tar.gz" -C "$tmp/src" --strip-components=1 \
    || die "could not extract the cdm source archive"
src_dir="$tmp/src"
if [ -f "$src_dir/builds/cdm/requirements.txt" ]; then
    src_dir="$src_dir/builds/cdm"
fi
[ -f "$src_dir/requirements.txt" ] || die "archive does not look like the cdm source"

mkdir -p "$CDM_HOME"
rm -rf "$CDM_HOME/src"
mkdir -p "$CDM_HOME/src"
cp -R "$src_dir/." "$CDM_HOME/src/"
venv_python="$CDM_HOME/venv/bin/python"

if [ ! -x "$venv_python" ] || ! "$venv_python" -c 'import sys' >/dev/null 2>&1; then
    say "Creating virtual environment in $CDM_HOME/venv"
    rm -rf "$CDM_HOME/venv"
    "$PYTHON" -m venv "$CDM_HOME/venv" \
        || die "could not create a virtual environment; install the venv module for $PYTHON"
fi

say "Installing Python dependencies..."
"$venv_python" -m pip install --upgrade pip setuptools wheel
if ! "$venv_python" -m pip install --upgrade -r "$src_dir/requirements.txt"; then
    die "pip could not install cdm's dependencies.
pycurl needs libcurl development headers and a C compiler.
  Debian/Ubuntu: sudo apt install python3-venv python3-dev libcurl4-openssl-dev build-essential
  Fedora:        sudo dnf install python3-devel libcurl-devel gcc
  macOS:         xcode-select --install
Then re-run this installer."
fi

# The source is not pip-installed, so provide a small launcher that points the
# virtual environment's Python at the source directory.
launcher="$CDM_HOME/venv/bin/cdm"
cat > "$launcher" <<EOF
#!/bin/sh
PYTHONPATH="$CDM_HOME/src\${PYTHONPATH:+:\$PYTHONPATH}"
export PYTHONPATH
exec "$CDM_HOME/venv/bin/python" -m cdm "\$@"
EOF
chmod 0755 "$launcher"

mkdir -p "$BIN_DIR" || die "could not create $BIN_DIR"
[ -w "$BIN_DIR" ] || die "$BIN_DIR is not writable; set CDM_BIN_DIR to a writable PATH directory"
if [ -d "$BIN_DIR/cdm" ] && [ ! -L "$BIN_DIR/cdm" ]; then
    die "$BIN_DIR/cdm is a directory; move it out of the way first"
fi
ln -sfn "$launcher" "$BIN_DIR/cdm"

say "Installed source in $CDM_HOME/src"
say "Created virtual environment in $CDM_HOME/venv"
say "Linked $BIN_DIR/cdm"
case ":$PATH:" in
    *":$BIN_DIR:"*) ;;
    *) say "Add it to PATH: export PATH=\"$BIN_DIR:\$PATH\"" ;;
esac
"$BIN_DIR/cdm" --version
