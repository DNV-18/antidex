#!/bin/bash
set -euo pipefail

version=2.11.0
sha256=34940e60a4f8a0b1c3bcbb8a6ecc15a0708b55d0b667e9a3bfc732df354bb89e
dist="$(cd "$(dirname "$0")/.." && pwd)/dist"
sdk="$dist/Sparkle-$version"
archive="$sdk.tar.xz"
mkdir -p "$dist"
stage="$(mktemp -d "$dist/.sparkle.XXXXXXXX")"
trap 'rm -rf "$stage"' EXIT

verify_archive() {
    [[ "$(shasum -a 256 < "$1" | cut -d ' ' -f1)" == "$sha256" ]]
}

if [[ ! -f "$archive" ]] || ! verify_archive "$archive"; then
    curl --fail --silent --show-error --location --proto '=https' --retry 3 \
        --connect-timeout 15 --max-time 240 \
        "https://github.com/sparkle-project/Sparkle/releases/download/$version/Sparkle-$version.tar.xz" \
        -o "$stage/download"
    if ! verify_archive "$stage/download"; then
        echo "Sparkle $version SHA-256 mismatch" >&2
        exit 1
    fi
    mv "$stage/download" "$archive"
fi

# Always extract fresh copies of the framework and release signing tools.
mkdir "$stage/sdk"
tar -xf "$archive" -C "$stage/sdk" ./Sparkle.framework ./bin ./LICENSE
if [[ -e "$sdk" || -L "$sdk" ]]; then
    mv "$sdk" "$stage/previous"
fi
mv "$stage/sdk" "$sdk"
echo "$sdk"
