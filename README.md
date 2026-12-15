# MausShot

Lightweight Lightshot-style screenshot & annotation tool for Ubuntu (X11, multi-monitor) built with Python & PyQt5.

## Features
- Multi-monitor frozen fullscreen overlay with crisp region selection, resize handles, and pixel dimensions badge
- Floating Lightshot-style toolbars:
  - **Annotations:** Pen (`1`), Line (`2`), Arrow (`3`), Rectangle (`4`), Highlighter (`5`), Vietnamese-friendly Text (`6`), Blur / Pixelate (`7`), Color & Stroke palette, Undo (`Ctrl+Z`)
  - **Actions:** Upload & copy link (`Ctrl+U`), Pin floating preview (`Ctrl+P`), Save As (`Ctrl+Shift+S`), Quick Save (`Ctrl+S`), Copy to clipboard (`Ctrl+C` / `Enter` / double-click), Cancel (`Esc` / right-click)
- Persistent X11 clipboard holder (no `xclip` required)

## Install on Ubuntu / Debian

### Option 1: `.deb` package (Recommended)
Download `mausshot_1.0.0_all.deb` from [Releases](https://github.com/hathai2k2/mausshot/releases) and install:
```bash
sudo apt install ./mausshot_1.0.0_all.deb
```
Then bind `PrtSc` (`Print`) in **Settings → Keyboard → Custom Shortcuts** to `/usr/bin/mausshot` (or run `mausshot`).

### Option 2: Portable script install
```bash
git clone https://github.com/hathai2k2/mausshot.git ~/.local/share/mausshot
cd ~/.local/share/mausshot
chmod +x install.sh
./install.sh
```
`install.sh` sets up a local `.venv`, creates `~/.local/bin/mausshot`, registers the desktop entry, and binds `PrtSc` on GNOME.

## Build release packages locally
```bash
./packaging/build-release.sh 1.0.0
```
Outputs `dist/mausshot_1.0.0_all.deb`, `dist/mausshot-v1.0.0-linux.tar.gz`, and `dist/SHA256SUMS.txt`.
