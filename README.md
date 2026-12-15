# MausShot

Lightweight Lightshot-style screenshot & annotation tool for **Linux, Windows, and macOS** built with Python & PyQt5.

## Features
- Multi-monitor frozen fullscreen overlay with crisp region selection, resize handles, and pixel dimensions badge
- Floating Lightshot-style toolbars:
  - **Annotations:** Pen (`1`), Line (`2`), Arrow (`3`), Rectangle (`4`), Highlighter (`5`), Text (`6`), Blur / Pixelate (`7`), Color & Stroke palette, Undo (`Ctrl+Z` / `Cmd+Z`)
  - **Actions:** Upload & copy link (`Ctrl+U`), Pin floating preview (`Ctrl+P`), Save As (`Ctrl+Shift+S`), Quick Save (`Ctrl+S`), Copy to clipboard (`Ctrl+C` / `Enter` / double-click), Cancel (`Esc` / right-click)

## Install

Download the package for your OS from [Releases](https://github.com/hathai2k2/mausshot/releases):

### Ubuntu / Debian (`.deb`)
```bash
sudo apt install ./mausshot_<version>_all.deb
```
Bind `PrtSc` (`Print`) in **Settings → Keyboard → Custom Shortcuts** to `/usr/bin/mausshot`.

### Portable Linux (`.tar.gz` or source)
```bash
git clone https://github.com/hathai2k2/mausshot.git ~/.local/share/mausshot
cd ~/.local/share/mausshot
chmod +x install.sh
./install.sh
```

### Windows (`windows-x64.zip`)
1. Extract `mausshot-v<version>-windows-x64.zip` and run `MausShot.exe`.
2. Optional hotkey: pin `MausShot.exe` to your Start Menu / Desktop shortcut and assign a shortcut key in Properties (e.g. `Ctrl+Alt+S`).

### macOS (`macos-arm64.zip`)
1. Unzip `mausshot-v<version>-macos-arm64.zip` and move `MausShot.app` to `/Applications`.
2. On first launch, allow **Screen Recording** in **System Settings → Privacy & Security → Screen Recording** (if Gatekeeper warns on unsigned app: right-click `MausShot.app` → **Open**).
