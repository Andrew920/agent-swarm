#!/usr/bin/env bash
# Build Swarm.app (release) and install it to ~/Applications. Usage: scripts/bundle.sh [--no-install]
set -euo pipefail
cd "$(dirname "$0")/.."
export PATH="$HOME/.cargo/bin:$PATH"

cargo build --release
app=target/Swarm.app
rm -rf "$app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
cp target/release/swarm "$app/Contents/MacOS/Swarm"

# Icon from the repo's SVG: Quick Look renders it, iconutil packs the sizes.
icon_src=../assets/icon.svg
if [ -f "$icon_src" ]; then
  work=$(mktemp -d)
  qlmanage -t -s 1024 -o "$work" "$icon_src" >/dev/null 2>&1 || true
  png="$work/$(basename "$icon_src").png"
  if [ -f "$png" ]; then
    set=$work/Swarm.iconset
    mkdir -p "$set"
    for s in 16 32 128 256 512; do
      sips -z $s $s "$png" --out "$set/icon_${s}x${s}.png" >/dev/null
      sips -z $((s * 2)) $((s * 2)) "$png" --out "$set/icon_${s}x${s}@2x.png" >/dev/null
    done
    iconutil -c icns "$set" -o "$app/Contents/Resources/Swarm.icns"
  fi
  rm -rf "$work"
fi

version=$(grep -m1 '^version' Cargo.toml | cut -d'"' -f2)
cat > "$app/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key><string>Swarm</string>
  <key>CFBundleDisplayName</key><string>Swarm</string>
  <key>CFBundleIdentifier</key><string>com.montalabs.swarm</string>
  <key>CFBundleExecutable</key><string>Swarm</string>
  <key>CFBundleIconFile</key><string>Swarm</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>CFBundleShortVersionString</key><string>$version</string>
  <key>CFBundleVersion</key><string>$version</string>
  <key>LSMinimumSystemVersion</key><string>13.0</string>
  <key>NSHighResolutionCapable</key><true/>
  <key>NSPrincipalClass</key><string>NSApplication</string>
  <key>NSMicrophoneUsageDescription</key><string>Swarm listens while you talk a new task through with the intake agent (⌘T).</string>
</dict>
</plist>
PLIST

codesign --force --deep --sign - "$app" >/dev/null
echo "built $app"
if [ "${1:-}" != "--no-install" ]; then
  mkdir -p "$HOME/Applications"
  rm -rf "$HOME/Applications/Swarm.app"
  cp -R "$app" "$HOME/Applications/Swarm.app"
  echo "installed $HOME/Applications/Swarm.app"
fi
