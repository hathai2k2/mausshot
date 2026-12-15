# MausShot

Lightweight Lightshot-style screenshot & annotation tool for Ubuntu (X11, multi-monitor) built with Python & PyQt5.

## Features
- Multi-monitor frozen fullscreen overlay with crisp region selection, resize handles, and pixel dimensions badge
- Floating Lightshot-style toolbars:
  - **Annotations:** Pen (`1`), Line (`2`), Arrow (`3`), Rectangle (`4`), Highlighter (`5`), Vietnamese-friendly Text (`6`), Blur / Pixelate (`7`), Color & Stroke palette, Undo (`Ctrl+Z`)
  - **Actions:** Upload & copy link (`Ctrl+U`), Pin floating preview (`Ctrl+P`), Save As (`Ctrl+Shift+S`), Quick Save (`Ctrl+S`), Copy to clipboard (`Ctrl+C` / `Enter` / double-click), Cancel (`Esc` / right-click)
- Persistent X11 clipboard holder (no `xclip` required)

## Install (Ubuntu)
```bash
git clone git@github.com:hathai2k2/mausshot.git ~/.local/share/mausshot
cd ~/.local/share/mausshot
chmod +x install.sh
./install.sh
```
