#!/usr/bin/env bash
# Build Photo Checker — self-contained macOS .app
# Usage: ./build.sh [--install]
#   --install  quit the running app and replace /Applications/Photo Checker.app
#
# Signing: macOS keeps Full Disk Access / Photos grants only while the app's
# designated requirement stays the same. Ad-hoc signing ties it to the binary's
# hash, so every rebuild loses the grants. A real identity ties it to the
# certificate instead. Identity: $PHOTO_CHECKER_SIGN_ID (name or SHA-1), else the
# first valid "Apple Development" identity in the keychain, else ad-hoc (warned).
set -euo pipefail

INSTALL=0
[ "${1:-}" = "--install" ] && INSTALL=1

ROOT="$(cd "$(dirname "$0")" && pwd)"
WEB="$ROOT/web"
OUT="$WEB/out"
DIST="$ROOT/dist"

echo "==> 1/5  Building Next.js frontend (static export)…"
cd "$WEB"
npm install --silent
NEXT_PUBLIC_API_URL="" npm run build
echo "    Static files in: $OUT"

echo ""
echo "==> 2/5  Installing Python build deps…"
cd "$ROOT"
venv/bin/pip install --quiet pyinstaller

echo ""
echo "==> 3/5  Bundling with PyInstaller…"
venv/bin/pyinstaller photo_checker.spec --clean --noconfirm

APP="$DIST/Photo Checker.app"
[ -d "$APP" ] || { echo "ERROR: .app bundle not found — check PyInstaller output above." >&2; exit 1; }

echo ""
echo "==> 4/5  Signing…"
SIGN_ID="${PHOTO_CHECKER_SIGN_ID:-}"
if [ -z "$SIGN_ID" ]; then
    SIGN_ID="$(security find-identity -v -p codesigning 2>/dev/null \
        | awk '/"Apple Development: /{print $2; exit}')"
fi
if [ -n "$SIGN_ID" ]; then
    codesign --force --deep --sign "$SIGN_ID" "$APP"
else
    echo "    WARNING: no signing identity found — ad-hoc signature. macOS will ask for"
    echo "    Full Disk Access and Photos again after every rebuild."
    codesign --force --deep --sign - "$APP"
fi
codesign --verify --deep --strict "$APP"
echo "    Designated requirement:"
codesign -d -r - "$APP" 2>&1 | sed -n 's/^designated => /      /p'

echo ""
echo "==> 5/5  Done!"
if [ -d "$APP" ]; then
    echo "    App bundle : $APP"
    echo "    Size       : $(du -sh "$APP" | cut -f1)"
    echo ""
    echo "    IMPORTANT: Before first run, grant Full Disk Access in"
    echo "    System Settings → Privacy & Security → Full Disk Access"
    echo "    and add 'Photo Checker' to the list."
    echo ""
    echo "    To run: open \"$APP\""
fi

if [ "$INSTALL" = 1 ]; then
    DEST="/Applications/Photo Checker.app"
    echo ""
    echo "==> Installing to ${DEST}…"
    osascript -e 'tell application id "com.vcruvellier.photo-checker" to quit' 2>/dev/null || true
    for _ in $(seq 1 20); do
        pgrep -f "$DEST/Contents/MacOS/photo-checker" >/dev/null || break
        sleep 0.5
    done
    if pgrep -f "$DEST/Contents/MacOS/photo-checker" >/dev/null; then
        echo "ERROR: Photo Checker is still running; quit it and re-run." >&2
        exit 1
    fi
    rm -rf "$DEST"
    ditto "$APP" "$DEST"
    codesign --verify --deep --strict "$DEST"
    echo "    Installed. Launch: open \"$DEST\""
fi
