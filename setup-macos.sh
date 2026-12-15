#!/usr/bin/env bash
set -euo pipefail

REPO="hathai2k2/mausshot"
API_URL="https://api.github.com/repos/${REPO}/releases/latest"
TMP_DIR="$(mktemp -d /tmp/mausshot-macos-setup.XXXXXX)"
cleanup() {
  rm -rf "$TMP_DIR"
}
trap cleanup EXIT

echo "==> Đang kiểm tra phiên bản MausShot cho macOS..."
RELEASE_JSON="$(curl -fsSL "$API_URL")"
MAC_URL="$(printf '%s' "$RELEASE_JSON" | python3 -c 'import json,sys
d=json.load(sys.stdin)
for a in d.get("assets",[]):
    if a.get("name","").endswith("-macos-arm64.zip"):
        print(a["browser_download_url"]); break')"

if [ -z "$MAC_URL" ]; then
  echo "Không tìm thấy gói macOS trong bản release mới nhất." >&2
  exit 1
fi

ZIP_FILE="$TMP_DIR/mausshot-macos.zip"
echo "==> Đang tải: $MAC_URL"
curl -fsSL "$MAC_URL" -o "$ZIP_FILE"
ditto -x -k "$ZIP_FILE" "$TMP_DIR/extracted"

if [ ! -d "$TMP_DIR/extracted/MausShot.app" ]; then
  echo "Không tìm thấy MausShot.app sau khi giải nén." >&2
  exit 1
fi

pkill -x MausShot 2>/dev/null || true
rm -rf /Applications/MausShot.app
cp -R "$TMP_DIR/extracted/MausShot.app" /Applications/MausShot.app
xattr -dr com.apple.quarantine /Applications/MausShot.app 2>/dev/null || true

/Applications/MausShot.app/Contents/MacOS/MausShot --autostart on || true
open /Applications/MausShot.app

echo "==> Xong! MausShot đã nằm trên thanh menu (cấp quyền Screen Recording nếu macOS hỏi)."
