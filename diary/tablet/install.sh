#!/bin/sh
# Build the Diary app (static ARM64 musl) and install it as an AppLoad app.
set -e
cd "$(dirname "$0")"
RM_HOST=${RM_HOST:-remarkable}

RUST_LLD=$(find "$HOME/.rustup/toolchains" -name rust-lld 2>/dev/null | head -n 1)
if [ -n "$RUST_LLD" ]; then
  CARGO_TARGET_AARCH64_UNKNOWN_LINUX_MUSL_LINKER="$RUST_LLD" \
  CARGO_TARGET_AARCH64_UNKNOWN_LINUX_MUSL_RUSTFLAGS="-C linker-flavor=ld.lld" \
    cargo build --release --target aarch64-unknown-linux-musl
  BIN=target/aarch64-unknown-linux-musl/release/diary
else
  cargo zigbuild --release --target aarch64-unknown-linux-gnu.2.39
  BIN=target/aarch64-unknown-linux-gnu/release/diary
fi

STAGE=$(mktemp -d)/diary
mkdir -p "$STAGE"
cp -f "$BIN" "$STAGE/diary"
cp -f run.sh "$STAGE/run.sh"
chmod 755 "$STAGE/diary" "$STAGE/run.sh"
cp -f external.manifest.json icon.png "$STAGE/"
chmod 644 "$STAGE/external.manifest.json" "$STAGE/icon.png"

ssh "$RM_HOST" 'killall diary 2>/dev/null; true'
RM_HOST="$RM_HOST" ../../tools/push.sh "$STAGE" /home/root/xovi/exthome/appload
rm -rf "$(dirname "$STAGE")"
