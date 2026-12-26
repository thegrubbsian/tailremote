#!/bin/bash
set -eu
cd "$(dirname "$0")"

case "$*" in
    "") destination="$HOME/Applications" ;;
    --system) destination=/Applications ;;
    *) echo "Usage: $0 [--system]" >&2; exit 2 ;;
esac
app="$destination/TailRemote.app"
mkdir -p "$destination"
if [[ -L "$app" || -e "$app" && "$(defaults read "$app/Contents/Info" CFBundleIdentifier)" != com.reddawn.tailremote ]]; then
    echo "Another app occupies $app." >&2
    exit 1
fi
if pgrep -x -u "$UID" TailRemote >/dev/null; then
    echo "Quit TailRemote before installing, or use ./macos/build.sh to build without installing." >&2
    exit 1
fi
./build.sh
stage=$(mktemp -d "$destination/.tailremote-install.XXXXXX")
trap 'rm -rf "$stage/new.app"; rmdir "$stage"' EXIT
ditto .build/TailRemote.app "$stage/new.app"
codesign --verify --deep --strict "$stage/new.app"
if [[ -d "$app" ]]; then mv "$app" "$stage/previous.app"; fi
if ! mv "$stage/new.app" "$app"; then
    if [[ -d "$stage/previous.app" ]]; then mv "$stage/previous.app" "$app"; fi
    exit 1
fi
rm -rf "$stage/previous.app"

cli_target="$app/Contents/MacOS/TailRemote"
if [[ -d /opt/homebrew/bin && -w /opt/homebrew/bin ]]; then
    ln -sf "$cli_target" /opt/homebrew/bin/tailremote
    printf 'Installed %s (CLI: /opt/homebrew/bin/tailremote)\n' "$app"
else
    mkdir -p "$HOME/.local/bin"
    ln -sf "$cli_target" "$HOME/.local/bin/tailremote"
    printf 'Installed %s (CLI: %s/.local/bin/tailremote)\n' "$app" "$HOME"
fi
