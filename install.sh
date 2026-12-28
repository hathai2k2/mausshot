#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="$HOME/.local/bin"
APPS_DIR="$HOME/.local/share/applications"

PYTHON_BIN="python3"
if python3 -c "import PyQt5.QtWidgets, PyQt5.QtX11Extras, PyQt5.QtSvg" >/dev/null 2>&1; then
  PYTHON_BIN="$(command -v python3)"
elif command -v uv >/dev/null 2>&1; then
  uv venv "$APP_DIR/.venv" --python 3
  uv pip install --python "$APP_DIR/.venv/bin/python" -r "$APP_DIR/requirements.txt"
  PYTHON_BIN="$APP_DIR/.venv/bin/python"
elif python3 -m venv "$APP_DIR/.venv" >/dev/null 2>&1; then
  "$APP_DIR/.venv/bin/pip" install --upgrade pip
  "$APP_DIR/.venv/bin/pip" install -r "$APP_DIR/requirements.txt"
  PYTHON_BIN="$APP_DIR/.venv/bin/python"
elif command -v pip3 >/dev/null 2>&1; then
  rm -rf "$APP_DIR/.venv"
  pip3 install --user --break-system-packages -r "$APP_DIR/requirements.txt"
  PYTHON_BIN="$(command -v python3)"
else
  rm -rf "$APP_DIR/.venv"
  echo "Missing PyQt5 and python3-venv. Install via: sudo apt install -y python3-pyqt5 python3-pyqt5.qtx11extras python3-pyqt5.qtsvg" >&2
  exit 1
fi

mkdir -p "$BIN_DIR" "$APPS_DIR"

cat > "$BIN_DIR/mausshot" <<EOF
#!/usr/bin/env bash
RUNTIME_DIR="\${MAUSSHOT_RUNTIME_DIR:-\${XDG_DATA_HOME:-\$HOME/.local/share}/mausshot-runtime}"
BASE_DIR="$APP_DIR"
BASE_PY="\$BASE_DIR/mausshot.py"
if [ -f "\$RUNTIME_DIR/mausshot.py" ] && [ -f "\$RUNTIME_DIR/VERSION" ]; then
  R_VER="\$(tr -d '[:space:]' < "\$RUNTIME_DIR/VERSION" 2>/dev/null || true)"
  B_VER="\$(sed -n 's/^APP_VERSION[[:space:]]*=[[:space:]]*"\([^"]*\)".*/\1/p' "\$BASE_PY" | head -n1)"
  [ -z "\$B_VER" ] && B_VER="0.0.0"
  if [ -n "\$R_VER" ] && [ "\$R_VER" != "\$B_VER" ] && [ "\$(printf '%s\n%s\n' "\$B_VER" "\$R_VER" | sort -V | tail -n1)" = "\$R_VER" ]; then
    exec "$PYTHON_BIN" "\$RUNTIME_DIR/mausshot.py" "\$@"
  fi
fi
exec "$PYTHON_BIN" "\$BASE_PY" "\$@"
EOF
chmod +x "$BIN_DIR/mausshot" "$APP_DIR/mausshot.py"

cat > "$APPS_DIR/mausshot.desktop" <<EOF
[Desktop Entry]
Name=MausShot
Comment=Chụp ảnh và chú thích nhanh kiểu Lightshot
Exec=$BIN_DIR/mausshot
Icon=$APP_DIR/mausshot.svg
Terminal=false
Type=Application
Categories=Utility;Graphics;
Keywords=screenshot;capture;lightshot;mausshot;
StartupNotify=false
EOF

cat > "$APPS_DIR/mausshot-mirror.desktop" <<EOF
[Desktop Entry]
Name=MausMirror (Android QR)
Comment=Phản chiếu và điều khiển màn hình Android qua mã QR (scrcpy + MausShot)
Exec=$BIN_DIR/mausshot --mirror
Icon=$APP_DIR/mausshot.svg
Terminal=false
Type=Application
Categories=Utility;Development;
Keywords=android;scrcpy;mirror;qr;adb;mausshot;
StartupNotify=false
EOF
update-desktop-database "$APPS_DIR" 2>/dev/null || true

# Bind PrtSc and Ctrl+Alt+S on Ubuntu GNOME only for the real user desktop session
REAL_HOME="$(getent passwd "$(id -un)" 2>/dev/null | cut -d: -f6 || echo "$HOME")"
if [ "${MAUSSHOT_SKIP_KEYBIND:-0}" != "1" ] && [ "$HOME" = "$REAL_HOME" ] && command -v gsettings >/dev/null 2>&1 && [ -n "${DBUS_SESSION_BUS_ADDRESS:-}" ]; then
  "$BIN_DIR/mausshot" --setup-hotkey || true
fi

echo "MausShot installed! Press PrtSc or Ctrl+Alt+S to capture (Ctrl+R for video)."
if ! command -v ffmpeg >/dev/null 2>&1; then
  echo "Note: install ffmpeg for video recording: sudo apt install -y ffmpeg"
fi
