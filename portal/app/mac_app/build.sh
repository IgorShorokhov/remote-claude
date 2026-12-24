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

# macOS remembers permissions by the signature. A key made once on this Mac keeps the signature the same in every update;
# without it (an ad-hoc signature) each new build would have to be allowed again.
KEYS=${REMOTE_CLAUDE_KEYS:-"$HOME/Library/Application Support/RemoteClaude/signing"}
CHAIN="$KEYS/signing.keychain-db"
make_key() {
  umask 077
  rm -rf "$KEYS"
  mkdir -p "$KEYS"
  /usr/bin/openssl rand -hex 24 > "$KEYS/password"
  SECRET=$(cat "$KEYS/password")
  cat > "$BUILD/key.conf" <<'CONF'
[req]
distinguished_name = name
x509_extensions = usage
prompt = no
[name]
CN = Remote Claude (made on this Mac)
[usage]
basicConstraints = critical,CA:false
keyUsage = critical,digitalSignature
extendedKeyUsage = critical,codeSigning
CONF
  /usr/bin/openssl req -x509 -newkey rsa:2048 -nodes -days 7300 -config "$BUILD/key.conf" -keyout "$BUILD/key.pem" -out "$BUILD/cert.pem" 2>/dev/null &&
  /usr/bin/openssl pkcs12 -export -inkey "$BUILD/key.pem" -in "$BUILD/cert.pem" -out "$BUILD/key.p12" -passout "pass:$SECRET" &&
  security create-keychain -p "$SECRET" "$CHAIN" &&
  security set-keychain-settings "$CHAIN" &&
  security unlock-keychain -p "$SECRET" "$CHAIN" &&
  security import "$BUILD/key.p12" -k "$CHAIN" -P "$SECRET" -T /usr/bin/codesign >/dev/null &&
  security set-key-partition-list -S apple-tool:,apple: -s -k "$SECRET" "$CHAIN" >/dev/null 2>&1 &&
  /usr/bin/openssl x509 -in "$BUILD/cert.pem" -noout -fingerprint -sha1 | sed 's/.*=//; s/://g' > "$KEYS/identity"
}
sign() {
  [ -s "$KEYS/identity" ] && [ -f "$CHAIN" ] || ( make_key ) || return 1
  security unlock-keychain -p "$(cat "$KEYS/password")" "$CHAIN" || return 1
  codesign --force --deep --timestamp=none --keychain "$CHAIN" --sign "$(cat "$KEYS/identity")" "$APP" && codesign --verify --deep "$APP"
}
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
TARGET="$(uname -m)-apple-macosx13.0"
echo "  Building the app, this takes about a minute..."
swiftc -O -swift-version 5 -target "$TARGET" -o "$APP/Contents/MacOS/RemoteClaude" "$SRC/main.swift" "$SRC/Browser.swift"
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
<key>CFBundleShortVersionString</key><string>2.3</string>
<key>CFBundleVersion</key><string>5</string>
<key>PortalBuild</key><string>${PORTAL_BUILD:-}</string>
<key>LSMinimumSystemVersion</key><string>13.0</string>
<key>NSHighResolutionCapable</key><true/>
<key>NSAppTransportSecurity</key><dict><key>NSAllowsArbitraryLoadsInWebContent</key><true/></dict>
<key>NSMicrophoneUsageDescription</key><string>Voice input in your chats.</string>
<key>NSDesktopFolderUsageDescription</key><string>Claude opens and changes files here when you ask it to.</string>
<key>NSDocumentsFolderUsageDescription</key><string>Claude opens and changes files here when you ask it to.</string>
<key>NSDownloadsFolderUsageDescription</key><string>Claude opens and changes files here when you ask it to.</string>
<key>NSRemovableVolumesUsageDescription</key><string>Claude opens and changes files here when you ask it to.</string>
<key>NSNetworkVolumesUsageDescription</key><string>Claude opens and changes files here when you ask it to.</string>
<key>NSAppleEventsUsageDescription</key><string>Claude controls other apps when you ask it to.</string>
<key>NSLocalNetworkUsageDescription</key><string>Claude reaches devices in your network when you ask it to.</string>
<key>CFBundleURLTypes</key><array><dict><key>CFBundleURLName</key><string>app.claude-portal.mac</string><key>CFBundleURLSchemes</key><array><string>remoteclaude</string></array></dict></array>
<key>PortalURL</key><string>$PORTAL</string>
<key>PortalAlternates</key><string>${PORTAL_ALTERNATES:-}</string>
</dict></plist>
PLIST
if sign 2>"$BUILD/sign.log"; then
  echo "  Signed with this Mac's own key: permissions stay after updates."
else
  cat "$BUILD/sign.log" >&2
  echo "  Signed without a key: macOS will ask for permissions again after an update." >&2
  codesign --force --deep --sign - "$APP"
fi
mkdir -p "$(dirname "$DEST")"
rm -rf "$DEST"
mv "$APP" "$DEST"
echo "  Built: $DEST"
