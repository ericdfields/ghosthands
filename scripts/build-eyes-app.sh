#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
SRC_DIR="$REPO_ROOT/macos/GhosthandsEyes"
BUILD_ROOT="$REPO_ROOT/macos/build"
APP_DIR="$BUILD_ROOT/GhosthandsEyes.app"
BUNDLE_ID="com.brkd.ghosthands-eyes"
INSTALL_APP=0

for arg in "$@"; do
  case "$arg" in
    --install)
      INSTALL_APP=1
      ;;
    -h|--help)
      echo "Usage: $0 [--install]"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 2
      ;;
  esac
done

echo "==> Building $APP_DIR"
rm -rf "$APP_DIR"
mkdir -p "$APP_DIR/Contents/MacOS" "$APP_DIR/Contents/Resources"

swiftc -O \
  -target arm64-apple-macos14.0 \
  -framework Foundation \
  -framework AppKit \
  -framework CoreGraphics \
  -framework CoreVideo \
  -framework ImageIO \
  -framework UniformTypeIdentifiers \
  -framework ScreenCaptureKit \
  -o "$APP_DIR/Contents/MacOS/GhosthandsEyes" \
  "$SRC_DIR/main.swift"

cp "$SRC_DIR/Info.plist" "$APP_DIR/Contents/Info.plist"
chmod 0755 "$APP_DIR/Contents/MacOS/GhosthandsEyes"
chmod 0644 "$APP_DIR/Contents/Info.plist"

echo "==> Ad-hoc signing ($BUNDLE_ID)"
codesign --force --sign - --identifier "$BUNDLE_ID" --options runtime "$APP_DIR"

echo "==> Verifying signature"
codesign --verify --deep --strict --verbose=2 "$APP_DIR"

if [[ "$INSTALL_APP" -eq 1 ]]; then
  DEST_DIR="$HOME/Applications"
  DEST_APP="$DEST_DIR/GhosthandsEyes.app"
  mkdir -p "$DEST_DIR"
  echo "==> Installing to $DEST_APP"
  rm -rf "$DEST_APP"
  ditto "$APP_DIR" "$DEST_APP"
  codesign --verify --deep --strict --verbose=2 "$DEST_APP"
  echo "Installed: $DEST_APP"
else
  echo "Built: $APP_DIR"
fi
