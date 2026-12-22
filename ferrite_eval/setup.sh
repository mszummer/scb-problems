#!/bin/bash
# setup.sh : prepare a sandbox for writing and testing Ferrite tasks. Safe to run again.
# Installs the Ferrite CLI, Rust 1.89.0 and uv for this user, and puts a copy of the SDK in /tmp/sdk/vendor.
set -e
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
if ! command -v cc >/dev/null || ! command -v curl >/dev/null; then
  S=""; [ "$(id -u)" = 0 ] || S=sudo
  $S apt-get update -qq && $S apt-get install -y -qq build-essential curl ca-certificates git python3 procps >/dev/null
fi
command -v uv >/dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh
command -v rustup >/dev/null || curl -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal --default-toolchain 1.89.0
rustup toolchain install 1.89.0 --profile minimal >/dev/null 2>&1
command -v ferrite >/dev/null || curl -fsSL https://downloads.ferrite.cloud/install.sh | sh -s -- --no-agents
if [ ! -f /tmp/sdk/vendor/ferrite-app/Cargo.toml ]; then
  mkdir -p /tmp/sdk && ferrite new hello sdkseed --dir /tmp/sdk >/dev/null && cp -r /tmp/sdk/sdkseed/vendor /tmp/sdk/vendor
fi
ferrite --version | head -1; cargo --version; uv --version; ls /tmp/sdk/vendor
echo SETUP_OK
