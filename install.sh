#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="$HOME/.local/bin"
APPS_DIR="$HOME/.local/share/applications"

python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install --upgrade pip
"$APP_DIR/.venv/bin/pip" install -r "$APP_DIR/requirements.txt"

mkdir -p "$BIN_DIR" "$APPS_DIR"
cat > "$BIN_DIR/mausshot" <<EOF
#!/usr/bin/env bash
exec "$APP_DIR/.venv/bin/python" "$APP_DIR/mausshot.py" "\$@"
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

# Bind PrtSc on Ubuntu GNOME (X11)
if command -v gsettings >/dev/null 2>&1; then
  gsettings set org.gnome.shell.keybindings show-screenshot-ui "['<Super>Print']" || true
  BASE="/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/mausshot/"
  gsettings set org.gnome.settings-daemon.plugins.media-keys custom-keybindings "['$BASE']" || true
  gsettings set org.gnome.settings-daemon.plugins.media-keys.custom-keybinding:"$BASE" name "MausShot" || true
  gsettings set org.gnome.settings-daemon.plugins.media-keys.custom-keybinding:"$BASE" command "$BIN_DIR/mausshot" || true
  gsettings set org.gnome.settings-daemon.plugins.media-keys.custom-keybinding:"$BASE" binding "Print" || true
fi

echo "MausShot installed! Press PrtSc (Print) to capture."
