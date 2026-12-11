#!/bin/sh
set -eu
SRC=$(cd "$(dirname "$0")" && pwd)
PORTAL=$1
DEST=${2:-"$HOME/Applications/Remote Claude.app"}
case "$DEST" in *.app) ;; *) echo "the destination must end with .app" >&2; exit 2 ;; esac
if ! command -v swiftc >/dev/null 2>&1 || ! xcrun --show-sdk-path >/dev/null 2>&1; then
  echo "Install Apple's Command Line Tools first:  xcode-select --install   then run this again." >&2
  exit 1
fi
BUILD=$(mktemp -d)
trap 'rm -rf "$BUILD"' EXIT
APP="$BUILD/app.app"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
TARGET="$(uname -m)-apple-macosx13.0"
echo "  Building the app, this takes about a minute..."
swiftc -O -swift-version 5 -target "$TARGET" -o "$APP/Contents/MacOS/RemoteClaude" "$SRC/main.swift"
swiftc -O -swift-version 5 -target "$TARGET" -o "$APP/Contents/MacOS/rc-elements" "$SRC/Elements.swift"
cp "$SRC/portal_agent.py" "$APP/Contents/Resources/"
if [ -f "$SRC/icon.png" ]; then
  mkdir "$BUILD/icon.iconset"
  for size in 16 32 128 256 512; do
    sips -z $size $size "$SRC/icon.png" --out "$BUILD/icon.iconset/icon_${size}x${size}.png" >/dev/null
  done
  iconutil -c icns "$BUILD/icon.iconset" -o "$APP/Contents/Resources/icon.icns"
fi
cat > "$APP/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleName</key><string>Remote Claude</string>
<key>CFBundleIdentifier</key><string>app.claude-portal.mac</string>
<key>CFBundleExecutable</key><string>RemoteClaude</string>
<key>CFBundleIconFile</key><string>icon</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>CFBundleShortVersionString</key><string>1.0</string>
<key>CFBundleVersion</key><string>1</string>
<key>LSMinimumSystemVersion</key><string>13.0</string>
<key>NSHighResolutionCapable</key><true/>
<key>NSMicrophoneUsageDescription</key><string>Voice input in your chats.</string>
<key>PortalURL</key><string>$PORTAL</string>
<key>PortalAlternates</key><string>${PORTAL_ALTERNATES:-}</string>
</dict></plist>
PLIST
codesign --force --deep --sign - "$APP"
mkdir -p "$(dirname "$DEST")"
rm -rf "$DEST"
mv "$APP" "$DEST"
echo "  Built: $DEST"
