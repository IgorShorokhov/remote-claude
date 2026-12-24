#!/bin/sh
# Remote Claude for Mac: builds the app on this Mac from the sources inside this file. Run it as yourself: sh remote-claude-mac.sh
set -eu
PORTAL='@PORTAL@'
export PORTAL_ALTERNATES='@ALTERNATES@'
export PORTAL_BUILD='@BUILD@'
APP=${REMOTE_CLAUDE_APP:-"$HOME/Applications/Remote Claude.app"}
[ "$(uname -s)" = Darwin ] || { echo "This one is for a Mac." >&2; exit 1; }
ready() { xcode-select -p >/dev/null 2>&1 && xcrun --show-sdk-path >/dev/null 2>&1 && xcrun --find swiftc >/dev/null 2>&1; }
if ! ready; then
  if [ ! -t 1 ]; then
    echo "Install Apple's Command Line Tools first:  xcode-select --install   then try again." >&2
    exit 1
  fi
  echo "  Apple's Command Line Tools are needed (free, from Apple)."
  echo "  Press Install in the window that opens. This script continues by itself when they are ready."
  xcode-select --install >/dev/null 2>&1 || true
  waited=0
  until ready; do
    sleep 5
    waited=$((waited + 5))
    if [ "$waited" -ge 5400 ]; then
      echo "The tools are still not there. Run  xcode-select --install  and then this script again." >&2
      exit 1
    fi
    [ $((waited % 60)) -ne 0 ] || echo "  Still waiting for the Command Line Tools, $((waited / 60)) min..."
  done
fi
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
base64 --decode > "$TMP/files.tgz" <<'FILES'
@FILES_B64@
FILES
tar -xzf "$TMP/files.tgz" -C "$TMP"
sh "$TMP/build.sh" "$PORTAL" "$APP"
# An update is started by the app itself, and pkill and pgrep leave out their own ancestors unless told -a.
pkill -a -x RemoteClaude 2>/dev/null || true
for _ in 1 2 3 4 5 6 7 8 9 10; do
  pgrep -a -x RemoteClaude >/dev/null 2>&1 || break
  sleep 0.5
done
pkill -9 -a -x RemoteClaude 2>/dev/null || true
for _ in 1 2 3 4 5; do
  open "$APP" && exit 0
  sleep 1
done
echo "The new version is ready, but macOS did not open it. Open Remote Claude by hand." >&2
exit 1
