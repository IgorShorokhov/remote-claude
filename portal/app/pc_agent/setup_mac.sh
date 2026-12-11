#!/bin/sh
# Remote Claude for Mac: builds the app on this Mac from the sources inside this file. Run it as yourself: sh remote-claude-mac.sh
set -eu
PORTAL='@PORTAL@'
export PORTAL_ALTERNATES='@ALTERNATES@'
[ "$(uname -s)" = Darwin ] || { echo "This one is for a Mac." >&2; exit 1; }
if ! command -v swiftc >/dev/null 2>&1 || ! xcrun --show-sdk-path >/dev/null 2>&1; then
  echo "Install Apple's Command Line Tools first:  xcode-select --install   then run this script again." >&2
  exit 1
fi
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
base64 --decode > "$TMP/files.tgz" <<'FILES'
@FILES_B64@
FILES
tar -xzf "$TMP/files.tgz" -C "$TMP"
sh "$TMP/build.sh" "$PORTAL"
pkill -x RemoteClaude 2>/dev/null || true
open "$HOME/Applications/Remote Claude.app"
