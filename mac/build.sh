#!/bin/bash
set -euo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
dist="$root/dist"
mkdir -p "$dist"
stage="$(mktemp -d "$dist/.antidex-build.XXXXXXXX")"
trap 'rm -rf "$stage"' EXIT
app="$stage/Antidex.app"
contents="$app/Contents"
resources="$contents/Resources"
mkdir -p "$contents/MacOS" "$resources/web" "$resources/collectors"

install -m 644 "$root"/{antidex,pricing,rate_updates,quota_forecast,quota_week,storage}.py "$resources/"
install -m 644 "$root"/collectors/*.py "$resources/collectors/"
install -m 644 "$root"/web/{index.html,style.css,dropdown.css,dropdown.js,app.js,virtual-list.js,format.js,turn.html,turn.css,turn.js,markdown.js,call-detail.js,monitor.js,settings.html,settings.css,settings.js,logo.svg,codex.svg,antigravity.svg} "$resources/web/"
install -m 644 "$root"/mac/{AppIcon.icns,MenuIcon.png} "$resources/"
install -m 644 "$root/mac/Info.plist" "$contents/"

xcrun clang -arch arm64 -arch x86_64 -mmacosx-version-min=13.0 -fobjc-arc -Os -Wall -Wextra \
    -framework AppKit -framework Foundation -framework ServiceManagement -framework WebKit -framework UserNotifications \
    -framework UniformTypeIdentifiers \
    "$root/mac/main.m" "$root/mac/QuotaAlerts.m" "$root/mac/MarkdownRenderer.m" -o "$contents/MacOS/Antidex"
codesign --force --sign - "$app"
codesign --verify --strict "$app"

if [ -e "$dist/Antidex.app" ]; then
    mv "$dist/Antidex.app" "$stage/previous.app"
fi
if ! mv "$app" "$dist/Antidex.app"; then
    if [ -d "$stage/previous.app" ]; then mv "$stage/previous.app" "$dist/Antidex.app"; fi
    exit 1
fi
echo "$dist/Antidex.app"
