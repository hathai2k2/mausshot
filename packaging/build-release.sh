#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VERSION="${1:-1.0.0}"
VERSION="${VERSION#v}"
DIST_DIR="$ROOT_DIR/dist"

rm -rf "$DIST_DIR"
mkdir -p "$DIST_DIR"

# 1. Build Debian/Ubuntu .deb package
DEB_STAGE="$DIST_DIR/deb-stage"
mkdir -p \
  "$DEB_STAGE/DEBIAN" \
  "$DEB_STAGE/opt/mausshot" \
  "$DEB_STAGE/usr/bin" \
  "$DEB_STAGE/usr/share/applications" \
  "$DEB_STAGE/usr/share/icons/hicolor/scalable/apps"

install -m 0755 "$ROOT_DIR/mausshot.py" "$DEB_STAGE/opt/mausshot/mausshot.py"
install -m 0644 "$ROOT_DIR/maus_mirror.py" "$DEB_STAGE/opt/mausshot/maus_mirror.py"
install -m 0644 "$ROOT_DIR/maus_companion.py" "$DEB_STAGE/opt/mausshot/maus_companion.py"
install -m 0644 "$ROOT_DIR/mausmirror-companion.apk" "$DEB_STAGE/opt/mausshot/mausmirror-companion.apk"
install -m 0644 "$ROOT_DIR/mausmirror-lite.apk" "$DEB_STAGE/opt/mausshot/mausmirror-lite.apk"
install -m 0644 "$ROOT_DIR/mausshot.svg" "$DEB_STAGE/opt/mausshot/mausshot.svg"
printf '%s\n' "${VERSION}" > "$DEB_STAGE/opt/mausshot/VERSION"
chmod 0644 "$DEB_STAGE/opt/mausshot/VERSION"
install -m 0644 "$ROOT_DIR/mausshot.svg" "$DEB_STAGE/usr/share/icons/hicolor/scalable/apps/mausshot.svg"

cat > "$DEB_STAGE/usr/bin/mausshot" <<'EOF'
#!/usr/bin/env bash
RUNTIME_DIR="${MAUSSHOT_RUNTIME_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/mausshot-runtime}"
BASE_PY="/opt/mausshot/mausshot.py"
if [ -f "$RUNTIME_DIR/mausshot.py" ] && [ -f "$RUNTIME_DIR/VERSION" ]; then
  R_VER="$(tr -d '[:space:]' < "$RUNTIME_DIR/VERSION" 2>/dev/null || true)"
  B_VER="$(tr -d '[:space:]' < "/opt/mausshot/VERSION" 2>/dev/null || echo "0.0.0")"
  if [ -n "$R_VER" ] && [ "$R_VER" != "$B_VER" ] && [ "$(printf '%s\n%s\n' "$B_VER" "$R_VER" | sort -V | tail -n1)" = "$R_VER" ]; then
    exec python3 "$RUNTIME_DIR/mausshot.py" "$@"
  fi
fi
exec python3 "$BASE_PY" "$@"
EOF
chmod 0755 "$DEB_STAGE/usr/bin/mausshot"

cat > "$DEB_STAGE/usr/share/applications/mausshot.desktop" <<'EOF'
[Desktop Entry]
Name=MausShot
Comment=Lightweight Lightshot-style screenshot and annotation tool
Exec=/usr/bin/mausshot
Icon=mausshot
Terminal=false
Type=Application
Categories=Utility;Graphics;
Keywords=screenshot;capture;lightshot;mausshot;
StartupNotify=false
EOF
chmod 0644 "$DEB_STAGE/usr/share/applications/mausshot.desktop"

cat > "$DEB_STAGE/usr/share/applications/mausshot-mirror.desktop" <<'EOF'
[Desktop Entry]
Name=MausMirror (Android QR)
Comment=Android Wireless QR Screen Mirroring with Scrcpy & MausShot Dock
Exec=/usr/bin/mausshot --mirror
Icon=mausshot
Terminal=false
Type=Application
Categories=Utility;Development;
Keywords=android;scrcpy;mirror;qr;adb;mausshot;
StartupNotify=false
EOF
chmod 0644 "$DEB_STAGE/usr/share/applications/mausshot-mirror.desktop"

INSTALLED_KB="$(du -sk "$DEB_STAGE/opt" "$DEB_STAGE/usr" | awk '{s+=$1} END{print s}')"

cat > "$DEB_STAGE/DEBIAN/control" <<EOF
Package: mausshot
Version: ${VERSION}
Section: utils
Priority: optional
Architecture: all
Installed-Size: ${INSTALLED_KB}
Maintainer: hathai2k2 <hathai0217@gmail.com>
Depends: python3 (>= 3.8), python3-pyqt5, python3-pyqt5.qtx11extras, python3-pyqt5.qtsvg, libnotify-bin, curl, ffmpeg
Recommends: wl-clipboard, x11-utils, python3-gi, gir1.2-gstreamer-1.0, gir1.2-gst-plugins-base-1.0, gstreamer1.0-pipewire, gstreamer1.0-plugins-good
Homepage: https://github.com/hathai2k2/mausshot
Description: Lightweight Lightshot-style screenshot, screen recording & Android QR mirroring tool
 Multi-monitor X11/Wayland screenshot overlay with floating annotation tools,
 quick copy/save/pin/upload actions, region video recording (MP4/GIF, audio,
 pause/resume), and zero-APK Android Wireless QR screen mirroring (scrcpy +
 MausMirror Dock with 1-click phone capture, GIF bug reports, Clear App Data & Logcat Crash).
EOF

cat > "$DEB_STAGE/DEBIAN/postinst" <<'EOF'
#!/usr/bin/env bash
set -e
if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database /usr/share/applications >/dev/null 2>&1 || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
  gtk-update-icon-cache -f -t /usr/share/icons/hicolor >/dev/null 2>&1 || true
fi
EOF
chmod 0755 "$DEB_STAGE/DEBIAN/postinst"

DEB_FILE="$DIST_DIR/mausshot_${VERSION}_all.deb"
dpkg-deb --root-owner-group --build "$DEB_STAGE" "$DEB_FILE"
rm -rf "$DEB_STAGE"

# 2. Build portable Linux tarball
TAR_STAGE="$DIST_DIR/mausshot-v${VERSION}-linux"
mkdir -p "$TAR_STAGE"
install -m 0755 "$ROOT_DIR/mausshot.py" "$TAR_STAGE/mausshot.py"
install -m 0644 "$ROOT_DIR/maus_mirror.py" "$TAR_STAGE/maus_mirror.py"
install -m 0644 "$ROOT_DIR/maus_companion.py" "$TAR_STAGE/maus_companion.py"
install -m 0644 "$ROOT_DIR/mausmirror-companion.apk" "$TAR_STAGE/mausmirror-companion.apk"
install -m 0644 "$ROOT_DIR/mausmirror-lite.apk" "$TAR_STAGE/mausmirror-lite.apk"
install -m 0644 "$ROOT_DIR/mausshot.svg" "$TAR_STAGE/mausshot.svg"
printf '%s\n' "${VERSION}" > "$TAR_STAGE/VERSION"
chmod 0644 "$TAR_STAGE/VERSION"
install -m 0755 "$ROOT_DIR/install.sh" "$TAR_STAGE/install.sh"
install -m 0644 "$ROOT_DIR/requirements.txt" "$TAR_STAGE/requirements.txt"
install -m 0644 "$ROOT_DIR/README.md" "$TAR_STAGE/README.md"
install -m 0644 "$ROOT_DIR/LICENSE" "$TAR_STAGE/LICENSE"

TAR_FILE="$DIST_DIR/mausshot-v${VERSION}-linux.tar.gz"
tar -C "$DIST_DIR" -czf "$TAR_FILE" "mausshot-v${VERSION}-linux"
rm -rf "$TAR_STAGE"

# 3. Checksums
(
  cd "$DIST_DIR"
  sha256sum "mausshot_${VERSION}_all.deb" "mausshot-v${VERSION}-linux.tar.gz" > SHA256SUMS.txt
)

echo "Built release artifacts in $DIST_DIR:"
ls -lh "$DIST_DIR"
cat "$DIST_DIR/SHA256SUMS.txt"
