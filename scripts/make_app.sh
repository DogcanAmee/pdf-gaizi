#!/bin/bash
# Build dist/PDF改字.app and dist/PDF改字-<version>-arm64.zip (Apple Silicon only).
#
#   pip install -r requirements.txt -r requirements-build.txt
#   scripts/make_app.sh            # PYTHON=... to use another interpreter
#
# APP_NAME and BUNDLE_ID separate a test bundle from the real one.
#
# Ad-hoc signed (no Apple developer ID): the first launch on another Mac needs
# right-click → 打开. No Microsoft fonts are bundled; the app uses the Mac's own.
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$PWD"
PY="${PYTHON:-.venv/bin/python}"
NAME="${APP_NAME:-PDF改字}"
BUNDLE_ID="${BUNDLE_ID:-local.pdf-rewrite}"

[ "$(uname -m)" = "arm64" ] || { echo "Apple Silicon only" >&2; exit 1; }
VERSION="$("$PY" -c 'import pdf_rewrite; print(pdf_rewrite.__version__)')"
APP="dist/$NAME.app"
ZIP="dist/$NAME-$VERSION-arm64.zip"
ICON="$ROOT/scripts/icon.icns"

[ -f "$ICON" ] || { echo "missing $ICON (run $PY scripts/make_icon.py)" >&2; exit 1; }

echo "== clean"
rm -rf dist build/pyinstaller

echo "== pyinstaller ($VERSION)"
"$PY" -m PyInstaller --noconfirm --clean --windowed --name "$NAME" \
    --target-arch arm64 \
    --osx-bundle-identifier "$BUNDLE_ID" \
    --icon "$ICON" \
    --workpath build/pyinstaller --specpath build/pyinstaller --distpath dist \
    --add-data "$ROOT/pdf_rewrite/web:pdf_rewrite/web" \
    --collect-all pymupdf --collect-all fontTools \
    --collect-submodules uvicorn \
    "$ROOT/scripts/app_entry.py"

echo "== Info.plist"
PLIST="$APP/Contents/Info.plist"
plutil -remove LSUIElement "$PLIST" 2>/dev/null || true            # normal Dock app now
plutil -replace CFBundleShortVersionString -string "$VERSION" "$PLIST"
plutil -replace CFBundleVersion -string "$VERSION" "$PLIST"
plutil -replace CFBundleDocumentTypes -xml '<array>
  <dict>
    <key>CFBundleTypeName</key><string>PDF</string>
    <key>CFBundleTypeRole</key><string>Editor</string>
    <key>LSHandlerRank</key><string>Alternate</string>
    <key>LSItemContentTypes</key>
    <array><string>com.adobe.pdf</string></array>
  </dict>
</array>' "$PLIST" 2>/dev/null || \
    plutil -insert CFBundleDocumentTypes -xml '<array>
  <dict>
    <key>CFBundleTypeName</key><string>PDF</string>
    <key>CFBundleTypeRole</key><string>Editor</string>
    <key>LSHandlerRank</key><string>Alternate</string>
    <key>LSItemContentTypes</key>
    <array><string>com.adobe.pdf</string></array>
  </dict>
</array>' "$PLIST"

echo "== codesign (ad-hoc)"
codesign --force --deep -s - "$APP"
codesign --verify --deep --strict "$APP"

echo "== zip"
ditto -c -k --keepParent "$APP" "$ZIP"
du -sh "$APP"
ls -lh "$ZIP"