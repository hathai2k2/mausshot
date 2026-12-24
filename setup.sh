#!/usr/bin/env bash
set -euo pipefail

REPO="hathai2k2/mausshot"
API_URL="https://api.github.com/repos/${REPO}/releases/latest"
TMP_DIR="$(mktemp -d /tmp/mausshot-setup.XXXXXX)"
cleanup() {
  rm -rf "$TMP_DIR"
}
trap cleanup EXIT

echo "==> Đang kiểm tra phiên bản MausShot mới nhất..."
RELEASE_JSON="$(curl -fsSL "$API_URL" 2>/dev/null || true)"
DEB_URL=""
TAR_URL=""

if [ -n "$RELEASE_JSON" ]; then
  DEB_URL="$(printf '%s' "$RELEASE_JSON" | python3 -c 'import json,sys
d=json.load(sys.stdin)
for a in d.get("assets",[]):
    if a.get("name","").endswith("_all.deb"):
        print(a["browser_download_url"]); break' 2>/dev/null || true)"
  TAR_URL="$(printf '%s' "$RELEASE_JSON" | python3 -c 'import json,sys
d=json.load(sys.stdin)
for a in d.get("assets",[]):
    if a.get("name","").endswith("-linux.tar.gz"):
        print(a["browser_download_url"]); break' 2>/dev/null || true)"
fi

if command -v apt-get >/dev/null 2>&1 && [ -n "$DEB_URL" ] && [ "${MAUSSHOT_USER_INSTALL:-0}" != "1" ]; then
  echo "==> Tải gói .deb: $DEB_URL"
  DEB_FILE="$TMP_DIR/mausshot.deb"
  curl -fsSL "$DEB_URL" -o "$DEB_FILE"
  # Ensure apt's sandbox user (_apt) can read the local .deb without permission warnings
  chmod 0755 "$TMP_DIR"
  chmod 0644 "$DEB_FILE"
  echo "==> Dọn launcher bản cài user cũ (nếu có) để tránh trùng PATH..."
  rm -f "$HOME/.local/bin/mausshot" "$HOME/.local/share/applications/mausshot.desktop"
  echo "==> Cài đặt MausShot bằng apt (có thể cần nhập mật khẩu sudo)..."
  run_apt() {
    sudo apt-get update -qq || true
    if ! sudo apt-get install -y "$DEB_FILE"; then
      echo "==> Gợi ý: nếu thiếu ffmpeg/pyqt5 trên Ubuntu minimal, bật kho universe: sudo add-apt-repository universe && sudo apt-get update && sudo apt-get install -y $DEB_FILE" >&2
      return 1
    fi
    if [ "${XDG_SESSION_TYPE:-}" = "wayland" ] || [ -n "${WAYLAND_DISPLAY:-}" ]; then
      sudo apt-get install -y wl-clipboard python3-gi gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0 gstreamer1.0-pipewire gstreamer1.0-plugins-good || true
    fi
  }
  if [ -r /dev/tty ]; then
    run_apt < /dev/tty
  else
    run_apt
  fi
  echo "==> Đang tự động gán phím PrtSc và Ctrl+Alt+S..."
  /usr/bin/mausshot --setup-hotkey || true
  /usr/bin/mausshot --version || true
  echo "==> Xong! Bấm PrtSc (hoặc Ctrl+Alt+S) để chụp ảnh / Ctrl+R để quay video vùng chọn."
  exit 0
fi

APP_DIR="$HOME/.local/share/mausshot"
mkdir -p "$APP_DIR"
if [ -n "$TAR_URL" ]; then
  echo "==> Tải bản portable Linux: $TAR_URL"
  TAR_FILE="$TMP_DIR/mausshot-linux.tar.gz"
  curl -fsSL "$TAR_URL" -o "$TAR_FILE"
  tar -xzf "$TAR_FILE" -C "$TMP_DIR"
  EXTRACTED_DIR="$(find "$TMP_DIR" -maxdepth 1 -type d -name 'mausshot-*' | head -n 1)"
  cp -a "$EXTRACTED_DIR"/. "$APP_DIR"/
else
  echo "==> Clone trực tiếp từ GitHub..."
  if [ -d "$APP_DIR/.git" ]; then
    git -C "$APP_DIR" pull --ff-only
  else
    rm -rf "$APP_DIR"
    git clone "https://github.com/${REPO}.git" "$APP_DIR"
  fi
fi

chmod +x "$APP_DIR/install.sh"
"$APP_DIR/install.sh"
