#!/bin/bash
set -euo pipefail

if [[ $# -gt 1 || ($# -eq 1 && $1 != --no-install) ]]; then
    echo "Usage: $0 [--no-install]" >&2
    exit 2
fi

# Stage on the destination volume so an incomplete copy never replaces the app.
begin_stage() {
    target="$1/Antidex.app"
    stage="$(mktemp -d "$1/.antidex-build.XXXXXXXX")"
    app="$stage/Antidex.app"
    trap clean_stage EXIT
}

clean_stage() {
    if [[ -d "$stage/previous.app" && ! -e "$target" ]]; then
        mv "$stage/previous.app" "$target" || return 1
    fi
    rm -rf "$stage"
}

finish_stage() {
    codesign --verify --deep --strict "$app"
    if [[ -e "$target" ]]; then
        mv "$target" "$stage/previous.app"
    fi
    mv "$app" "$target"
    clean_stage
    trap - EXIT
    echo "$target"
}

root="$(cd "$(dirname "$0")/.." && pwd)"
dist="$root/dist"
sparkle="$("$root/mac/prepare-sparkle.sh")"
begin_stage "$dist"
contents="$app/Contents"
resources="$contents/Resources"
mkdir -p "$contents/MacOS" "$contents/Frameworks" "$resources/web" "$resources/collectors" "$resources/skills/codex-use"

ditto "$sparkle/Sparkle.framework" "$contents/Frameworks/Sparkle.framework"
install -m 644 "$sparkle/LICENSE" "$resources/Sparkle-LICENSE.txt"

install -m 644 "$root"/{antidex,dependency_check,pricing,rate_updates,quota_forecast,quota_week,storage}.py "$resources/"
install -m 644 "$root"/collectors/*.py "$resources/collectors/"
install -m 644 "$root/skills/codex-use/SKILL.md" "$resources/skills/codex-use/"
install -m 644 "$root"/web/{index.html,style.css,dropdown.css,dropdown.js,app.js,virtual-list.js,format.js,turn.html,turn.css,turn.js,markdown.js,call-detail.js,monitor.js,settings.html,settings.css,settings.js,logo.svg,codex.svg,antigravity.svg} "$resources/web/"
install -m 644 "$root"/mac/{AppIcon.icns,MenuIcon.png,CommunicationStyle.md} "$resources/"
install -m 644 "$root/mac/Info.plist" "$contents/"

xcrun clang -arch arm64 -arch x86_64 -mmacosx-version-min=13.0 -fobjc-arc -Os -Wall -Wextra \
    -framework AppKit -framework Foundation -framework ServiceManagement -framework WebKit -framework UserNotifications \
    -framework UniformTypeIdentifiers -F"$sparkle" -framework Sparkle -Wl,-rpath,@executable_path/../Frameworks \
    "$root/mac/UpdateInstaller.m" "$root/mac/CodexSkill.m" "$root/mac/CodexStyle.m" \
    "$root/mac/main.m" "$root/mac/AppUpdates.m" "$root/mac/QuotaAlerts.m" "$root/mac/MarkdownRenderer.m" \
    "$root/mac/RuntimeSetup.m" "$root/mac/SetupWindow.m" -o "$contents/MacOS/Antidex"
codesign --force --sign - "$app"
finish_stage

if [[ ${1:-} == --no-install ]]; then
    exit 0
fi

begin_stage /Applications
if [[ -e "$target" || -L "$target" ]]; then
    bundle_id="$(plutil -extract CFBundleIdentifier raw -o - "$dist/Antidex.app/Contents/Info.plist")"
    if [[ -L "$target" || "$(plutil -extract CFBundleIdentifier raw -o - "$target/Contents/Info.plist")" != "$bundle_id" ]]; then
        echo "Refusing to replace an unrelated app or symlink at $target" >&2
        exit 1
    fi
fi
ditto "$dist/Antidex.app" "$app"
finish_stage
