# MausShot

Lightweight Lightshot-style screenshot & annotation tool for **Linux, Windows, and macOS** built with Python & PyQt5.

## Features
- Multi-monitor frozen fullscreen overlay with crisp region selection, resize handles, and pixel dimensions badge
- Background **System Tray / Menu Bar** mode (`--tray`, default on Windows & macOS) with global hotkeys, IPC trigger, and login autostart toggle
- Floating Lightshot-style toolbars:
  - **Annotations:** Pen (`1`), Line (`2`), Arrow (`3`), Rectangle (`4`), Highlighter (`5`), Text (`6`), Blur / Pixelate (`7`), Color & Stroke palette, Undo (`Ctrl+Z` / `Cmd+Z`)
  - **Actions:** Record Video (`Ctrl+R`), Upload & copy link (`Ctrl+U`), Pin floating preview (`Ctrl+P`), Save As (`Ctrl+Shift+S`), Quick Save (`Ctrl+S`), Copy to clipboard (`Ctrl+C` / `Enter` / double-click), Cancel (`Esc` / right-click)
- **Region Video Recording** (saved to `~/Videos/MausShot`):
  - Click the red Record button or press `Ctrl+R` (or run `mausshot --record`)
  - **X11:** `ffmpeg` (`x11grab` + `libx264` + PulseAudio/PipeWire)
  - **Wayland (Ubuntu 22.04 / 24.04 GNOME & KDE):** Native `org.freedesktop.portal.ScreenCast` + **PipeWire** + **GStreamer** (`pipewiresrc` + `videocrop` + `vp8enc`/`opusenc`, saves a `restore_token` after first approval so future recordings don't re-prompt), then exported via `ffmpeg` to MP4/GIF
  - Click-through border outside the capture rectangle so UI chrome stays out of the video
  - Floating draggable control bar: **MP4 / GIF** toggle, **15 / 30 / 60 fps**, audio source (**Off / System / Mic** on Linux PulseAudio/PipeWire), **Pause / Resume** (clean segment concat), elapsed timer, and quick post-record actions (**Open / Folder / Copy path / Upload**)
- **1-Click Update Notification (MausBot-style):**
  - Automatically checks GitHub Releases in the background every 6 hours (zero delay on `PrtSc`), verifies package integrity against `SHA256SUMS.txt`, and shows a non-intrusive **⬆ Cập nhật ngay** banner on the overlay, recorder bar, and System Tray menu (updates in user-space on Linux/Windows/macOS without requiring `sudo`).
- **MausMirror — Android Wireless QR Mirroring (`scrcpy` + `MausShot` Dock):**
  - Open via `mausshot --mirror`, press `Ctrl+M` (or click **📱 Phản chiếu Android**) on the capture screen, or from the System Tray / **MausMirror (Android QR)** desktop app launcher.
  - **Zero-APK Wireless QR Pairing:** Scan the generated QR code in Android 11+ *Developer options → Wireless debugging → Pair device with QR code* to auto-pair via mDNS and launch 60fps interactive mirroring + audio; also includes **1-click USB → Wi-Fi** unplugging.
  - **Auto-Provisioned `scrcpy v5.x`:** Automatically downloads and SHA-256-verifies the official `Genymobile/scrcpy` portable runtime into user-space (supports Android 12–16 + audio without `sudo`).
  - **Floating `MausMirror Dock`:** Snaps beside the phone window with **📸 Clean Phone Capture → MausShot Annotate/Upload**, **📌 Quick Pin**, **⏺ Native Phone MP4/GIF Recording + 1-click Catbox Link**, hardware navigation keys, drag-and-drop `.apk` install, **🧹 Clear App Data**, and **🐞 Logcat Crash Inspector**.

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
- `mausshot --record` — Open selection overlay in video recording mode
- `mausshot --mirror` — Open Android Wireless QR Mirroring & Device Hub (`--mirror-device SERIAL` to launch a device directly)
- `mausshot --record-region X Y W H` — Open floating recorder bar directly for a region (optional `--auto-start`)
- `mausshot --setup-hotkey` — Bind `PrtSc` on GNOME desktop and enable background update check timer (Linux)
- `mausshot --autostart on|off` — Enable/disable login autostart
- `mausshot --check-update` — Check GitHub Releases for a newer version
- `mausshot --update` / `mausshot --update-gui` — Verify SHA-256 and update to the latest release (CLI or floating 1-click card)
