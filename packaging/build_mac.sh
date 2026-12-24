#!/bin/bash
# Builds "dist/Library Studio.app" and a zip of it. Run on a Mac (GitHub Actions does this for you).
set -euo pipefail
cd "$(dirname "$0")/.."
python3 -m pip install --upgrade pip
python3 -m pip install -r requirements.txt -r packaging/requirements-mac.txt

# App icon: packaging/icon.png -> build/LibraryStudio.icns
rm -rf build/icon.iconset && mkdir -p build/icon.iconset
for s in 16 32 128 256 512; do
  sips -z $s $s packaging/icon.png --out build/icon.iconset/icon_${s}x${s}.png >/dev/null
  sips -z $((s*2)) $((s*2)) packaging/icon.png --out build/icon.iconset/icon_${s}x${s}@2x.png >/dev/null
done
iconutil -c icns build/icon.iconset -o build/LibraryStudio.icns

VERSION="${VERSION:-1.0.0}"
python3 -m PyInstaller --noconfirm --clean --windowed \
  --name "Library Studio" \
  --icon build/LibraryStudio.icns \
  --osx-bundle-identifier com.vikingcreations.librarystudio \
  desktop.py

# Version + display name in Info.plist
PLIST="dist/Library Studio.app/Contents/Info.plist"
/usr/libexec/PlistBuddy -c "Set :CFBundleShortVersionString $VERSION" "$PLIST" || true
/usr/libexec/PlistBuddy -c "Add :NSHumanReadableCopyright string 'Viking Creations'" "$PLIST" || true

# Ad-hoc signature so Apple Silicon will run it (not notarized: see README for first launch)
codesign --force --deep --sign - "dist/Library Studio.app"

# Smoke test the bundled binary without opening a window
"dist/Library Studio.app/Contents/MacOS/Library Studio" --selftest --db "$(mktemp -d)/t.db"

ARCH="$(uname -m)"
ditto -c -k --sequesterRsrc --keepParent "dist/Library Studio.app" "dist/Library-Studio-mac-${ARCH}.zip"
echo "Built dist/Library-Studio-mac-${ARCH}.zip"
