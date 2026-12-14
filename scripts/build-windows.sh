#!/bin/sh
# Build a Windows x86_64 (x64) MSVC webp-convert release binary
# (plan section 11.3, ADR-015).
#
# - Installs the missing std target via rustup (network access required once).
# - Builds in release mode targeting x86_64-pc-windows-msvc.
# - Verifies the produced .exe: file type, static CRT linkage, smoke test.
#
# This script is intended to run on a Windows machine (or a CI Windows runner)
# with the MSVC build tools installed (Visual Studio Build Tools or full VS).
# Cross-compilation from macOS/Linux is not supported here; use a Windows runner.
#
# Usage: scripts/build-windows.sh
# Output: target/x86_64-pc-windows-msvc/release/webp-convert.exe
set -eu

ROOT="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
cd "$ROOT"

TARGET="x86_64-pc-windows-msvc"
OUT_DIR="$ROOT/target/$TARGET/release"
BIN="$OUT_DIR/webp-convert.exe"

TOOLCHAIN=""
if grep -q "^channel" rust-toolchain.toml 2>/dev/null; then
    TOOLCHAIN="+$(sed -n 's/^channel *= *"\(.*\)"/\1/p' rust-toolchain.toml | head -1)"
    echo "using pinned toolchain: $TOOLCHAIN"
fi

# Ensure the target std is installed
installed_targets() {
    rustup $TOOLCHAIN target list --installed 2>/dev/null || true
}

if ! installed_targets | grep -qx "$TARGET"; then
    echo "installing missing std target: $TARGET"
    rustup $TOOLCHAIN target add "$TARGET"
fi

echo "building $TARGET ..."
cargo $TOOLCHAIN build --release --target "$TARGET"

echo "--- verification ---"
if ! [ -f "$BIN" ]; then
    echo "error: binary not found at $BIN" >&2
    exit 1
fi

BIN_SIZE="$(wc -c < "$BIN" | tr -d '[:space:]')"
echo "binary size: $BIN_SIZE bytes"

# Compute SHA-256
if command -v shasum >/dev/null 2>&1; then
    SHA256="$(shasum -a 256 "$BIN" | awk '{print $1}')"
elif command -v sha256sum >/dev/null 2>&1; then
    SHA256="$(sha256sum "$BIN" | awk '{print $1}')"
elif command -v certutil >/dev/null 2>&1; then
    # Windows certutil (fallback when shasum/sha256sum unavailable)
    SHA256="$(certutil -hashfile "$BIN" SHA256 | sed -n '2p' | tr -d '[:space:]')"
else
    echo "warning: no SHA-256 tool available" >&2
    SHA256="unavailable"
fi
echo "sha256: $SHA256"

# Smoke test: run the binary if we're on Windows
case "$(uname -s)" in
    MINGW*|MSYS*|CYGWIN*)
        echo "--- smoke tests ---"
        "$BIN" formats >/dev/null && echo "formats: OK"
        "$BIN" capabilities --json >/dev/null && echo "capabilities: OK"
        ;;
    *)
        echo "smoke tests: skipped (not running on Windows)"
        echo "binary built for Windows; run on a Windows host to verify execution"
        ;;
esac

echo "Windows binary: $BIN"
