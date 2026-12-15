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
exec "$PYTHON_BIN" "$APP_DIR/mausshot.py" "\$@"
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
update-desktop-database "$APPS_DIR" 2>/dev/null || true

# Bind PrtSc on Ubuntu GNOME (X11) only for the real user desktop session
REAL_HOME="$(getent passwd "$(id -un)" 2>/dev/null | cut -d: -f6 || echo "$HOME")"
if [ "${MAUSSHOT_SKIP_KEYBIND:-0}" != "1" ] && [ "$HOME" = "$REAL_HOME" ] && command -v gsettings >/dev/null 2>&1 && [ -n "${DBUS_SESSION_BUS_ADDRESS:-}" ]; then
  gsettings set org.gnome.shell.keybindings show-screenshot-ui "['<Super>Print']" || true
  BASE="/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/mausshot/"
  UPDATED_LIST="$(python3 - "$BASE" <<'PY'
import ast, subprocess, sys
base = sys.argv[1]
raw = subprocess.check_output(
    ["gsettings", "get", "org.gnome.settings-daemon.plugins.media-keys", "custom-keybindings"],
    text=True,
).strip()
if raw.startswith("@as "):
    items = []
else:
    items = list(ast.literal_eval(raw))
if base not in items:
    items.append(base)
print(items)
PY
)"
  gsettings set org.gnome.settings-daemon.plugins.media-keys custom-keybindings "$UPDATED_LIST" || true
  gsettings set "org.gnome.settings-daemon.plugins.media-keys.custom-keybinding:$BASE" name "MausShot" || true
  gsettings set "org.gnome.settings-daemon.plugins.media-keys.custom-keybinding:$BASE" command "$BIN_DIR/mausshot" || true
  gsettings set "org.gnome.settings-daemon.plugins.media-keys.custom-keybinding:$BASE" binding "Print" || true
fi

echo "MausShot installed! Press PrtSc (Print) to capture."
