# MausShot

Lightweight Lightshot-style screenshot & annotation tool for **Linux, Windows, and macOS** built with Python & PyQt5.

## Features
- Multi-monitor frozen fullscreen overlay with crisp region selection, resize handles, and pixel dimensions badge
- Background **System Tray / Menu Bar** mode (`--tray`, default on Windows & macOS) with global hotkeys, IPC trigger, and login autostart toggle
- Floating Lightshot-style toolbars:
  - **Annotations:** Pen (`1`), Line (`2`), Arrow (`3`), Rectangle (`4`), Highlighter (`5`), Text (`6`), Blur / Pixelate (`7`), Color & Stroke palette, Undo (`Ctrl+Z` / `Cmd+Z`)
  - **Actions:** Upload & copy link (`Ctrl+U`), Pin floating preview (`Ctrl+P`), Save As (`Ctrl+Shift+S`), Quick Save (`Ctrl+S`), Copy to clipboard (`Ctrl+C` / `Enter` / double-click), Cancel (`Esc` / right-click)

## 1-Command Auto-Setup (New Machine)

### Linux (Ubuntu / Debian)
```bash
curl -fsSL https://raw.githubusercontent.com/hathai2k2/mausshot/main/setup.sh | bash
```
Automatically downloads the latest `.deb` (or portable bundle), installs dependencies, and binds `PrtSc` + `Ctrl+Alt+S` on GNOME (`mausshot --setup-hotkey`).

### Windows (PowerShell)
```powershell
irm https://raw.githubusercontent.com/hathai2k2/mausshot/main/setup.ps1 | iex
```
Downloads `MausShot.exe`, creates Start Menu & Desktop shortcuts, enables startup autostart, and runs in System Tray (`PrtSc` or `Ctrl+Alt+S`).

### macOS (Apple Silicon)
```bash
curl -fsSL https://raw.githubusercontent.com/hathai2k2/mausshot/main/setup-macos.sh | bash
```
Downloads `MausShot.app` to `/Applications`, clears quarantine, enables login autostart, and opens in the Menu Bar (`Cmd+Shift+2` / `Ctrl+Alt+S`, grant **Screen Recording** permission on first run).

## Manual Install from Releases
Download from [Releases](https://github.com/hathai2k2/mausshot/releases):
- **Ubuntu/Debian:** `sudo apt install ./mausshot_<version>_all.deb && mausshot --setup-hotkey`
- **Windows:** Extract `mausshot-v<version>-windows-x64.zip` and run `MausShot.exe` (runs in Tray; press `PrtSc` or `Ctrl+Alt+S`).
- **macOS:** Extract `mausshot-v<version>-macos-arm64.zip`, move `MausShot.app` to `/Applications`, right-click → **Open** once, and allow **Screen Recording** in **System Settings → Privacy & Security**.

## CLI Flags
- `mausshot` — Immediate capture on Linux; System Tray on Windows/macOS (or triggers capture if Tray is already running)
- `mausshot --tray` — Run in System Tray with global hotkeys
- `mausshot --capture` — Capture immediately (or trigger running Tray instance)
- `mausshot --setup-hotkey` — Bind `PrtSc` on GNOME desktop (Linux)
- `mausshot --autostart on|off` — Enable/disable login autostart
