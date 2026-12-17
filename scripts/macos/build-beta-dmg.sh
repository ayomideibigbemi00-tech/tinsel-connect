#!/usr/bin/env bash
# Build a slim, native macOS Apple Silicon (arm64) Menu Bar app (.app + .dmg) for Tinsel Connect.
# Usage:
#   bash scripts/macos/build-beta-dmg.sh "https://tinsel-connect-relay.tinsel-connect-relay.workers.dev"
set -euo pipefail

RELAY_URL="${1:-https://tinsel-connect-relay.tinsel-connect-relay.workers.dev}"
REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$REPO_ROOT"

PYTHON="${PYTHON:-python3}"
ARCH="$(uname -m)"
APP_NAME="TinselConnectBeta"
DMG_NAME="TinselConnectBeta-macOS-${ARCH}.dmg"

echo "==> Building ${APP_NAME}.app and ${DMG_NAME} (arch=${ARCH})"

"$PYTHON" -m pip install --upgrade pip --quiet
"$PYTHON" -m pip install -e ".[agent,beta]" pyinstaller pyobjc-framework-Cocoa --quiet

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

# 1. Generate a crisp monochrome .icns app icon using Pillow + macOS iconutil
ICONSET="$TMP_DIR/TinselConnect.iconset"
mkdir -p "$ICONSET"
"$PYTHON" - "$ICONSET" <<'PYEOF'
import sys
from pathlib import Path
from PIL import Image, ImageDraw

out = Path(sys.argv[1])
base = Image.new("RGBA", (1024, 1024), (0, 0, 0, 0))
d = ImageDraw.Draw(base)
d.rounded_rectangle([48, 48, 976, 976], radius=210, fill=(9, 9, 11, 255), outline=(63, 63, 70, 255), width=20)
d.rounded_rectangle([230, 260, 794, 390], radius=38, fill=(250, 250, 250, 255))
d.rounded_rectangle([442, 376, 582, 774], radius=38, fill=(250, 250, 250, 255))

for sz in (16, 32, 128, 256, 512):
    base.resize((sz, sz), Image.Resampling.LANCZOS).save(out / f"icon_{sz}x{sz}.png")
    base.resize((sz * 2, sz * 2), Image.Resampling.LANCZOS).save(out / f"icon_{sz}x{sz}@2x.png")
PYEOF

ICNS_PATH="$TMP_DIR/TinselConnect.icns"
iconutil -c icns "$ICONSET" -o "$ICNS_PATH"

# 2. Create frozen entrypoint with default Relay URL baked in
ENTRY="$TMP_DIR/tinsel_beta_entry.py"
cat > "$ENTRY" <<PYEOF
import os
from tinsel_connect.beta_app import main
if "${RELAY_URL}" and not os.environ.get("TINSEL_RELAY_URL"):
    os.environ["TINSEL_RELAY_URL"] = "${RELAY_URL}"
main()
PYEOF

# 3. Build macOS .app bundle via PyInstaller (exclude heavy dev/ML packages)
"$PYTHON" -m PyInstaller \
    --noconfirm \
    --windowed \
    --name "$APP_NAME" \
    --icon "$ICNS_PATH" \
    --osx-bundle-identifier "com.tinselconnect.beta" \
    --exclude-module pytest \
    --exclude-module _pytest \
    --exclude-module ruff \
    --exclude-module numpy \
    --exclude-module ctranslate2 \
    --exclude-module av \
    --exclude-module faster_whisper \
    --exclude-module onnxruntime \
    --exclude-module tokenizers \
    --exclude-module huggingface_hub \
    --exclude-module sounddevice \
    --collect-data certifi \
    --add-data "src/tinsel_connect/hub/static:tinsel_connect/hub/static" \
    --add-data "src/tinsel_connect/hub/static_beta:tinsel_connect/hub/static_beta" \
    "$ENTRY"

APP_BUNDLE="$REPO_ROOT/dist/${APP_NAME}.app"
PLIST="$APP_BUNDLE/Contents/Info.plist"

# 4. Mark as Menu Bar-only app (LSUIElement = true -> no Dock icon clutter!)
/usr/libexec/PlistBuddy -c "Delete :LSUIElement" "$PLIST" 2>/dev/null || true
/usr/libexec/PlistBuddy -c "Add :LSUIElement bool true" "$PLIST"
/usr/libexec/PlistBuddy -c "Delete :NSHighResolutionCapable" "$PLIST" 2>/dev/null || true
/usr/libexec/PlistBuddy -c "Add :NSHighResolutionCapable bool true" "$PLIST"
/usr/libexec/PlistBuddy -c "Delete :NSScreenCaptureUsageDescription" "$PLIST" 2>/dev/null || true
/usr/libexec/PlistBuddy -c "Add :NSScreenCaptureUsageDescription string 'Tinsel Connect captures your screen when you ask for a screenshot or screen inspection.'" "$PLIST"

# Ad-hoc sign so Apple Silicon Gatekeeper allows local launch cleanly
codesign --force --deep --sign - "$APP_BUNDLE"

# 5. Package into a clean drag-to-Applications .dmg
STAGE="$TMP_DIR/dmg_stage"
mkdir -p "$STAGE"
cp -R "$APP_BUNDLE" "$STAGE/"
ln -s /Applications "$STAGE/Applications"

DMG_OUT="$REPO_ROOT/dist/${DMG_NAME}"
rm -f "$DMG_OUT"
hdiutil create \
    -volname "Tinsel Connect" \
    -srcfolder "$STAGE" \
    -ov \
    -format UDZO \
    "$DMG_OUT"

echo ""
echo "Built: $DMG_OUT ($(du -h "$DMG_OUT" | cut -f1))"
echo "Open the .dmg, drag TinselConnectBeta to Applications, and launch — it lives in your macOS Menu Bar!"
