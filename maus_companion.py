#!/usr/bin/env python3
"""MausMirror Companion — External QR Camera Pairing (LAN HTTP/APK Host), H.264 Viewer & Unified MausShot Capture."""

from __future__ import annotations

import datetime
import html
import http.server
import json
import os
import re
import secrets
import shutil
import socket
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from typing import Callable

from PyQt5.QtCore import QPoint, QRect, QRectF, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QGuiApplication, QImage, QPainter, QPen, QPixmap
from PyQt5.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

PKT_HELLO = 0x01
PKT_META = 0x02
PKT_H264 = 0x03
PKT_STATUS = 0x04
PKT_CMD = 0x10

DISCOVERY_PORT = 18925
DEFAULT_HTTP_PORT = 18923
DEFAULT_TCP_PORT = 18924


def _subproc_kwargs() -> dict:
    kw: dict = {}
    if sys.platform == "win32":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return kw


def _find_apk_by_name(filename: str) -> str | None:
    candidates: list[str] = []
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        candidates.append(os.path.join(sys._MEIPASS, filename))
    here = os.path.dirname(os.path.abspath(__file__))
    candidates.append(os.path.join(here, filename))
    candidates.append(f"/opt/mausshot/{filename}")
    xdg = os.environ.get("XDG_DATA_HOME", "").strip() or os.path.expanduser("~/.local/share")
    candidates.append(os.path.join(xdg, "mausshot-runtime", filename))
    candidates.append(os.path.join(xdg, "mausshot", filename))
    for p in candidates:
        if p and os.path.isfile(p) and os.path.getsize(p) > 4096:
            return p
    return None


def find_lite_apk() -> str | None:
    """Locate Play-Protect-clean Lite APK (MediaProjection only, zero AccessibilityService)."""
    return _find_apk_by_name("mausmirror-lite.apk") or _find_apk_by_name("mausmirror-companion.apk")


def find_companion_apk() -> str | None:
    """Locate Full Companion APK (includes AccessibilityService for USB/ADB install or non-PlayProtect devices)."""
    return _find_apk_by_name("mausmirror-companion.apk") or _find_apk_by_name("mausmirror-lite.apk")


def copy_phone_pixmap_fast(phone_pm: QPixmap, mausshot_mod) -> None:
    """Copy full native-resolution phone frame straight to clipboard without opening an overlay."""
    if phone_pm.isNull():
        return
    if sys.platform.startswith("linux") and hasattr(mausshot_mod, "copy_pixmap_linux"):
        mausshot_mod.copy_pixmap_linux(phone_pm)
    else:
        QApplication.clipboard().setPixmap(phone_pm)
    mausshot_mod.notify("MausMirror", f"Đã copy ảnh gốc điện thoại ({phone_pm.width()}×{phone_pm.height()}) vào clipboard!")


def open_phone_in_mausshot_overlay(
    phone_pm: QPixmap,
    anchor_widget: QWidget | None,
    mausshot_mod,
    on_done: Callable[[], None] | None = None,
    hide_widgets: list[QWidget] | None = None,
):
    """Open phone frame cleanly inside MausShotOverlay across single/multi-monitor X11/Wayland desktops.

    Uses the real virtual desktop geometry (DPR=1.0) so `apply_x11_fullscreen_all_monitors`
    and `render_cropped_pixmap()` never misalign or clip on multi-monitor setups.
    """
    app = QApplication.instance()
    if app is None or phone_pm.isNull():
        return None

    hidden_list: list[QWidget] = []
    for w in (hide_widgets or []):
        if w is not None and w.isVisible():
            w.hide()
            hidden_list.append(w)
    if hidden_list:
        app.processEvents()

    # Determine which physical screen the user is looking at
    target_scr = None
    if anchor_widget is not None:
        target_scr = QGuiApplication.screenAt(anchor_widget.frameGeometry().center())
    if target_scr is None:
        target_scr = QGuiApplication.primaryScreen()

    # Capture full virtual desktop geometry so multi-monitor X11/Wayland overlay matches 1:1
    full_pm, vgeom, monitors = mausshot_mod.capture_virtual_desktop(app)
    if full_pm.isNull() or vgeom.isEmpty():
        scr_g = target_scr.geometry() if target_scr else QRect(0, 0, 1920, 1080)
        vgeom = scr_g
        monitors = [QRect(0, 0, scr_g.width(), scr_g.height())]
        full_pm = QPixmap(scr_g.size())
        full_pm.fill(QColor("#111118"))

    # Locate the active monitor rectangle in local overlay coordinates
    if target_scr is not None:
        sg = target_scr.geometry()
        mon_rect = QRect(sg.x() - vgeom.x(), sg.y() - vgeom.y(), sg.width(), sg.height())
    else:
        mon_rect = monitors[0] if monitors else QRect(0, 0, vgeom.width(), vgeom.height())

    # Fit phone frame nicely inside 80% of the active monitor so MausShot toolbars always have room
    avail_w = max(240, int(mon_rect.width() * 0.78))
    avail_h = max(320, int(mon_rect.height() * 0.80))
    disp_pm = phone_pm
    if disp_pm.width() > avail_w or disp_pm.height() > avail_h:
        disp_pm = disp_pm.scaled(avail_w, avail_h, Qt.KeepAspectRatio, Qt.SmoothTransformation)

    px = mon_rect.x() + (mon_rect.width() - disp_pm.width()) // 2
    py = mon_rect.y() + (mon_rect.height() - disp_pm.height()) // 2

    # Dim the real desktop gently and draw the crisp phone frame centered on the active monitor
    canvas = QPixmap(full_pm)
    canvas.setDevicePixelRatio(1.0)
    painter = QPainter(canvas)
    painter.fillRect(0, 0, canvas.width(), canvas.height(), QColor(10, 10, 16, 175))
    # Subtle drop border outside selection so phone edge stands out cleanly
    painter.setPen(QPen(QColor(168, 85, 247, 150), 2))
    painter.drawRect(px - 2, py - 2, disp_pm.width() + 3, disp_pm.height() + 3)
    painter.drawPixmap(px, py, disp_pm)
    painter.end()

    def _wrapped_done() -> None:
        for w in hidden_list:
            try:
                w.show()
            except Exception:
                pass
        if on_done is not None:
            on_done()

    ov = mausshot_mod.MausShotOverlay(
        canvas,
        vgeom,
        monitors,
        on_done=_wrapped_done,
        record_mode=False,
    )
    ov.sel = QRectF(float(px), float(py), float(disp_pm.width()), float(disp_pm.height()))
    ov.has_selection = True
    ov.setCursor(Qt.ArrowCursor)
    mausshot_mod.show_overlay_for_platform(ov)
    return ov


def detect_local_ipv4_addresses() -> list[tuple[str, str]]:
    """Return prioritized list of (ip, human_label) on this PC, preferring LAN/Wi-Fi over Tailscale."""
    found: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add_ip(ip: str, iface: str = "") -> None:
        if not ip or ip in seen or ip.startswith("127.") or ip.startswith("169.254."):
            return
        if not re.match(r"^\d+\.\d+\.\d+\.\d+$", ip):
            return
        seen.add(ip)
        tag = iface
        if ip.startswith("100."):
            tag = f"{iface or 'Tailscale'} (VPN)"
        elif ip.startswith("192.168.") or ip.startswith("10.") or re.match(r"^172\.(1[6-9]|2\d|3[01])\.", ip):
            tag = f"{iface or 'LAN/Wi-Fi'} (Nội bộ)"
        elif not tag:
            tag = "Mạng"
        found.append((ip, f"{ip} • {tag}"))

    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        add_ip(s.getsockname()[0], "LAN chính")
        s.close()
    except Exception:
        pass

    if sys.platform.startswith("linux") and shutil.which("ip"):
        try:
            r = subprocess.run(["ip", "-4", "-o", "addr", "show"], capture_output=True, text=True, timeout=2.0)
            if r.returncode == 0:
                for line in r.stdout.splitlines():
                    parts = line.split()
                    if len(parts) >= 4:
                        iface = parts[1]
                        ip = parts[3].split("/")[0]
                        if iface.startswith(("docker", "br-", "veth", "virbr")):
                            continue
                        add_ip(ip, iface)
        except Exception:
            pass

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            add_ip(info[4][0], "LAN")
    except Exception:
        pass

    def sort_key(item: tuple[str, str]) -> tuple[int, str]:
        ip = item[0]
        if ip.startswith("192.168."):
            return (0, ip)
        if ip.startswith("10.") or re.match(r"^172\.(1[6-9]|2\d|3[01])\.", ip):
            return (1, ip)
        if ip.startswith("100."):
            return (3, ip)
        return (2, ip)

    found.sort(key=sort_key)
    if not found:
        found.append(("127.0.0.1", "127.0.0.1 • Localhost"))
    return found


def _recv_exact(sock: socket.socket, n: int) -> bytes | None:
    buf = bytearray()
    while len(buf) < n:
        try:
            chunk = sock.recv(n - len(buf))
        except socket.timeout:
            continue
        except OSError:
            return None
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def _send_packet(sock: socket.socket, lock: threading.Lock, pkt_type: int, payload: bytes) -> bool:
    hdr = struct.pack("!BI", pkt_type & 0xFF, len(payload))
    with lock:
        try:
            sock.sendall(hdr + payload)
            return True
        except OSError:
            return False


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class CompanionServer:
    """Hosts the auto-redirect LAN QR landing page + Lite/Full APK, TCP H.264 receiver, and UDP discovery."""

    def __init__(
        self,
        on_client_connected: Callable[[socket.socket, tuple[str, int], dict], None],
        max_size_getter: Callable[[], int] | None = None,
    ) -> None:
        self.on_client_connected = on_client_connected
        self.max_size_getter = max_size_getter or (lambda: 1280)

        self.token = secrets.token_hex(4).upper()
        self.host_ip = detect_local_ipv4_addresses()[0][0]
        self.hostname = socket.gethostname() or "PC"
        self.http_port = DEFAULT_HTTP_PORT
        self.tcp_port = DEFAULT_TCP_PORT

        self._stop_evt = threading.Event()
        self._http_srv: _ThreadedHTTPServer | None = None
        self._tcp_sock: socket.socket | None = None
        self._udp_sock: socket.socket | None = None
        self._started = False

    def qr_url(self) -> str:
        return f"http://{self.host_ip}:{self.http_port}/c?t={self.token}"

    def regenerate_token(self) -> str:
        self.token = secrets.token_hex(4).upper()
        return self.token

    def set_host_ip(self, ip: str) -> None:
        if ip:
            self.host_ip = ip

    def start(self) -> tuple[bool, str]:
        if self._started:
            return True, "running"
        self._stop_evt.clear()

        tcp_sock: socket.socket | None = None
        for port in (DEFAULT_TCP_PORT, DEFAULT_TCP_PORT + 10, 0):
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind(("0.0.0.0", port))
                s.listen(8)
                s.settimeout(1.0)
                self.tcp_port = s.getsockname()[1]
                tcp_sock = s
                break
            except OSError:
                try:
                    s.close()
                except Exception:
                    pass
        if tcp_sock is None:
            return False, "Không mở được cổng TCP nhận video trên PC."
        self._tcp_sock = tcp_sock

        server_ref = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, _fmt, *_args):
                return

            def do_GET(self):
                parsed = urllib.parse.urlparse(self.path)
                path = parsed.path
                if path == "/health":
                    lite_apk = find_lite_apk()
                    full_apk = find_companion_apk()
                    payload = json.dumps(
                        {
                            "ok": True,
                            "host": server_ref.host_ip,
                            "http_port": server_ref.http_port,
                            "tcp_port": server_ref.tcp_port,
                            "apk_ready": bool(lite_apk),
                            "apk_bytes": os.path.getsize(lite_apk) if lite_apk else 0,
                            "full_apk_bytes": os.path.getsize(full_apk) if full_apk else 0,
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return

                if path in ("/MausMirror-Lite.apk", "/MausMirror.apk", "/mausmirror.apk", "/apk", "/MausMirror-Full.apk"):
                    is_full = path == "/MausMirror-Full.apk"
                    apk = find_companion_apk() if is_full else find_lite_apk()
                    dl_name = "MausMirror-Full.apk" if is_full else "MausMirror-Lite.apk"
                    if not apk or not os.path.isfile(apk):
                        msg = "Không tìm thấy file APK trên PC.".encode("utf-8")
                        self.send_response(404)
                        self.send_header("Content-Type", "text/plain; charset=utf-8")
                        self.send_header("Content-Length", str(len(msg)))
                        self.end_headers()
                        self.wfile.write(msg)
                        return
                    with open(apk, "rb") as f:
                        data = f.read()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/vnd.android.package-archive")
                    self.send_header("Content-Disposition", f'attachment; filename="{dl_name}"')
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(data)
                    return

                # Ultra-clean landing page with instant auto-open Deep Link
                qs = urllib.parse.parse_qs(parsed.query)
                req_token = (qs.get("t") or [server_ref.token])[0]
                host_hdr = self.headers.get("Host", "")
                connect_host = host_hdr.split(":")[0] if ":" in host_hdr else (host_hdr or server_ref.host_ip)
                if not connect_host or connect_host == "0.0.0.0":
                    connect_host = server_ref.host_ip

                max_sz = int(server_ref.max_size_getter() or 1280)
                q_params = urllib.parse.urlencode(
                    {
                        "h": connect_host,
                        "p": str(server_ref.tcp_port),
                        "t": req_token,
                        "r": str(max_sz),
                    }
                )
                deep_scheme = f"mausmirror://connect?{q_params}"
                intent_url = (
                    f"intent://connect?{q_params}"
                    "#Intent;scheme=mausmirror;package=com.mausshot.mirror;end"
                )
                lite_apk = find_lite_apk()
                full_apk = find_companion_apk()
                apk_kb = max(1, int(round(os.path.getsize(lite_apk) / 1024.0))) if lite_apk else 0
                full_kb = max(1, int(round(os.path.getsize(full_apk) / 1024.0))) if full_apk else 0
                pc_name = html.escape(server_ref.hostname)
                safe_host = html.escape(connect_host)

                page = f"""<!doctype html>
<html lang="vi">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1" />
<title>MausMirror → {pc_name}</title>
<style>
  :root {{ color-scheme: dark; }}
  body {{
    margin: 0; padding: 28px 16px;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: #101017; color: #f4f4f7;
    display: flex; justify-content: center;
  }}
  .wrap {{ width: 100%; max-width: 400px; text-align: center; }}
  .card {{
    background: #191924; border: 1px solid #2e2e42; border-radius: 18px;
    padding: 22px 18px; box-shadow: 0 12px 32px rgba(0,0,0,.4);
  }}
  h1 {{ margin: 0 0 6px; font-size: 22px; }}
  .meta {{ font-size: 12px; color: #9ca3af; margin: 0 0 18px; }}
  .btn {{
    display: block; width: 100%; box-sizing: border-box; text-align: center;
    text-decoration: none; font-weight: 700; font-size: 15px;
    padding: 14px 16px; border-radius: 12px; margin-top: 10px;
  }}
  .btn-primary {{ background: #9333ea; color: #fff; }}
  .btn-green {{ background: #16a34a; color: #fff; }}
  .sub-link {{
    display: inline-block; margin-top: 14px; font-size: 12px;
    color: #9ca3af; text-decoration: underline;
  }}
  .tip {{ font-size: 11px; color: #717186; margin-top: 14px; line-height: 1.45; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="card">
    <h1>📱 MausMirror</h1>
    <p class="meta">Đang kết nối tới <b>{pc_name}</b> ({safe_host})</p>
    <a class="btn btn-primary" id="openBtn" href="{html.escape(deep_scheme)}">⚡ Mở MausMirror &amp; Chiếu ngay</a>
    <a class="btn btn-green" href="/MausMirror-Lite.apk">⬇ Chưa có app? Tải bản Lite ({apk_kb} KB)</a>
    <a class="sub-link" href="/MausMirror-Full.apk">Tải bản Full có điều khiển chuột ({full_kb} KB)</a>
    <p class="tip">Cài xong mở app là tự nhận PC • Nếu đang mở trong Zalo, chạm ⋮ → Mở bằng trình duyệt để tải APK.</p>
  </div>
</div>
<script>
  (function() {{
    var ua = navigator.userAgent || "";
    var isChrome = /Chrome\\//.test(ua) && !/Zalo|FBAN|FBAV|Line/i.test(ua);
    var openBtn = document.getElementById("openBtn");
    if (isChrome && openBtn) {{
      openBtn.href = {json.dumps(intent_url)};
    }}
    // Auto-launch companion app immediately if already installed
    setTimeout(function() {{
      try {{
        window.location.href = {json.dumps(deep_scheme)};
      }} catch (e) {{}}
    }}, 120);
  }})();
</script>
</body>
</html>"""
                body = page.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

        http_srv: _ThreadedHTTPServer | None = None
        for port in (DEFAULT_HTTP_PORT, DEFAULT_HTTP_PORT + 10, 0):
            try:
                srv = _ThreadedHTTPServer(("0.0.0.0", port), Handler)
                self.http_port = srv.server_address[1]
                http_srv = srv
                break
            except OSError:
                continue
        if http_srv is None:
            tcp_sock.close()
            self._tcp_sock = None
            return False, "Không mở được cổng HTTP chia sẻ QR trên PC."
        self._http_srv = http_srv

        self._started = True
        threading.Thread(target=self._http_srv.serve_forever, daemon=True, name="MausCompanion-HTTP").start()
        threading.Thread(target=self._tcp_accept_loop, daemon=True, name="MausCompanion-TCP").start()
        threading.Thread(target=self._udp_discovery_loop, daemon=True, name="MausCompanion-UDP").start()
        return True, "ok"

    def _tcp_accept_loop(self) -> None:
        while not self._stop_evt.is_set() and self._tcp_sock is not None:
            try:
                conn, addr = self._tcp_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(
                target=self._handle_handshake,
                args=(conn, addr),
                daemon=True,
                name=f"MausCompanion-HS-{addr[0]}",
            ).start()

    def _handle_handshake(self, conn: socket.socket, addr: tuple[str, int]) -> None:
        try:
            conn.settimeout(8.0)
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            hdr = _recv_exact(conn, 5)
            if not hdr:
                conn.close()
                return
            pkt_type, pkt_len = struct.unpack("!BI", hdr)
            if pkt_type != PKT_HELLO or pkt_len <= 0 or pkt_len > 65536:
                conn.close()
                return
            raw = _recv_exact(conn, pkt_len)
            if not raw:
                conn.close()
                return
            hello = json.loads(raw.decode("utf-8", errors="replace"))
            req_token = str(hello.get("token", "")).strip()
            if self.token and req_token.upper() != self.token.upper():
                conn.close()
                return
            conn.settimeout(2.0)
            self.on_client_connected(conn, addr, hello)
        except Exception:
            try:
                conn.close()
            except Exception:
                pass

    def _udp_discovery_loop(self) -> None:
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                except OSError:
                    pass
            sock.bind(("0.0.0.0", DISCOVERY_PORT))
            sock.settimeout(1.0)
            self._udp_sock = sock
        except OSError:
            return

        while not self._stop_evt.is_set():
            try:
                data, addr = sock.recvfrom(512)
            except socket.timeout:
                continue
            except OSError:
                break
            if b"MAUSMIRROR_DISCOVER" in data:
                reply = json.dumps(
                    {
                        "host": self.host_ip,
                        "port": self.tcp_port,
                        "http_port": self.http_port,
                        "token": self.token,
                        "name": self.hostname,
                        "max_size": int(self.max_size_getter() or 1280),
                    }
                ).encode("utf-8")
                try:
                    sock.sendto(reply, addr)
                except OSError:
                    pass

    def stop(self) -> None:
        self._stop_evt.set()
        self._started = False
        if self._http_srv is not None:
            try:
                self._http_srv.shutdown()
                self._http_srv.server_close()
            except Exception:
                pass
            self._http_srv = None
        if self._tcp_sock is not None:
            try:
                self._tcp_sock.close()
            except Exception:
                pass
            self._tcp_sock = None
        if self._udp_sock is not None:
            try:
                self._udp_sock.close()
            except Exception:
                pass
            self._udp_sock = None


class H264DecoderPipe:
    """Real-time low-latency H.264 -> RGB24 frame decoder using system ffmpeg."""

    def __init__(self, width: int, height: int, on_frame: Callable[[QImage], None]) -> None:
        self.width = max(16, int(width))
        self.height = max(16, int(height))
        self.on_frame = on_frame
        self._stop = threading.Event()
        self._write_lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._reader: threading.Thread | None = None

    def start(self) -> bool:
        ff = shutil.which("ffmpeg")
        if not ff:
            return False
        cmd = [
            ff,
            "-hide_banner",
            "-loglevel",
            "error",
            "-flags",
            "low_delay",
            "-probesize",
            "32768",
            "-analyzeduration",
            "100000",
            "-f",
            "h264",
            "-i",
            "pipe:0",
            "-fps_mode",
            "passthrough",
            "-vf",
            f"scale={self.width}:{self.height}",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "pipe:1",
        ]
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
                **_subproc_kwargs(),
            )
        except Exception:
            self._proc = None
            return False

        self._reader = threading.Thread(target=self._read_loop, daemon=True, name="MausCompanion-Dec")
        self._reader.start()
        return True

    def feed(self, h264_bytes: bytes) -> None:
        if self._stop.is_set() or self._proc is None or self._proc.stdin is None:
            return
        with self._write_lock:
            try:
                self._proc.stdin.write(h264_bytes)
                self._proc.stdin.flush()
            except Exception:
                pass

    def _read_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        frame_bytes = self.width * self.height * 3
        stream = proc.stdout
        while not self._stop.is_set():
            buf = bytearray()
            while len(buf) < frame_bytes and not self._stop.is_set():
                try:
                    chunk = stream.read(frame_bytes - len(buf))
                except Exception:
                    chunk = b""
                if not chunk:
                    return
                buf.extend(chunk)
            if len(buf) == frame_bytes:
                img = QImage(bytes(buf), self.width, self.height, self.width * 3, QImage.Format_RGB888).copy()
                try:
                    self.on_frame(img)
                except Exception:
                    pass

    def stop(self) -> None:
        self._stop.set()
        proc = self._proc
        self._proc = None
        if proc is not None:
            with self._write_lock:
                try:
                    if proc.stdin:
                        proc.stdin.close()
                except Exception:
                    pass
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


class PhoneVideoCanvas(QWidget):
    """Aspect-fitted phone display widget with optional touch/swipe/scroll forwarding."""

    def __init__(
        self,
        send_cmd_cb: Callable[[dict], None],
        interactive: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.send_cmd = send_cmd_cb
        self.interactive = interactive
        self._frame: QImage | None = None
        self._draw_rect = QRect()
        self._pressing = False
        self._press_pos = QPoint()
        self._press_time = 0.0
        self._trail: list[tuple[float, float]] = []

        self.setFocusPolicy(Qt.StrongFocus)
        self.setMouseTracking(False)
        self.setMinimumSize(220, 320)
        self.setStyleSheet("background-color: #0b0b10;")

    def set_frame(self, img: QImage) -> None:
        self._frame = img
        self.update()

    def current_frame(self) -> QImage | None:
        return self._frame

    def _compute_draw_rect(self) -> QRect:
        if self._frame is None or self._frame.isNull():
            return self.rect()
        fw, fh = self._frame.width(), self._frame.height()
        ww, wh = max(1, self.width()), max(1, self.height())
        scale = min(ww / float(fw), wh / float(fh))
        dw, dh = max(1, int(fw * scale)), max(1, int(fh * scale))
        dx = (ww - dw) // 2
        dy = (wh - dh) // 2
        return QRect(dx, dy, dw, dh)

    def _map_norm(self, pos: QPoint) -> tuple[float, float] | None:
        r = self._draw_rect
        if r.width() <= 0 or r.height() <= 0:
            return None
        nx = (pos.x() - r.left()) / float(r.width())
        ny = (pos.y() - r.top()) / float(r.height())
        return (max(0.0, min(1.0, nx)), max(0.0, min(1.0, ny)))

    def paintEvent(self, _ev) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#0b0b10"))
        if self._frame is None or self._frame.isNull():
            p.setPen(QColor("#8b8ba3"))
            p.drawText(self.rect(), Qt.AlignCenter, "Đang tải hình ảnh từ điện thoại...")
            p.end()
            return
        self._draw_rect = self._compute_draw_rect()
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        p.drawImage(self._draw_rect, self._frame)
        p.end()

    def mousePressEvent(self, ev) -> None:
        if not self.interactive:
            return
        self.setFocus()
        if ev.button() == Qt.RightButton:
            self.send_cmd({"op": "key", "name": "back"})
            return
        if ev.button() == Qt.MiddleButton:
            self.send_cmd({"op": "key", "name": "home"})
            return
        if ev.button() == Qt.LeftButton and self._frame is not None:
            norm = self._map_norm(ev.pos())
            if norm is not None:
                self._pressing = True
                self._press_pos = ev.pos()
                self._press_time = time.monotonic()
                self._trail = [norm]

    def mouseMoveEvent(self, ev) -> None:
        if not self.interactive or not self._pressing:
            return
        norm = self._map_norm(ev.pos())
        if norm is not None and len(self._trail) < 40:
            lx, ly = self._trail[-1]
            if abs(norm[0] - lx) + abs(norm[1] - ly) >= 0.012:
                self._trail.append(norm)

    def mouseReleaseEvent(self, ev) -> None:
        if not self.interactive or ev.button() != Qt.LeftButton or not self._pressing:
            return
        self._pressing = False
        end_norm = self._map_norm(ev.pos())
        if end_norm is None or not self._trail:
            return
        elapsed_ms = int(max(35.0, min(2200.0, (time.monotonic() - self._press_time) * 1000.0)))
        dist = (ev.pos() - self._press_pos).manhattanLength()
        if dist < 12:
            self.send_cmd({"op": "tap", "x": round(end_norm[0], 4), "y": round(end_norm[1], 4), "ms": elapsed_ms})
        else:
            self._trail.append(end_norm)
            pts = [[round(x, 4), round(y, 4)] for x, y in self._trail]
            sx, sy = self._trail[0]
            ex, ey = end_norm
            self.send_cmd(
                {
                    "op": "swipe",
                    "x1": round(sx, 4),
                    "y1": round(sy, 4),
                    "x2": round(ex, 4),
                    "y2": round(ey, 4),
                    "ms": max(70, elapsed_ms),
                    "pts": pts,
                }
            )
        self._trail = []

    def wheelEvent(self, ev) -> None:
        if not self.interactive or self._frame is None:
            return
        norm = self._map_norm(ev.pos()) or (0.5, 0.5)
        dy = ev.angleDelta().y()
        if dy == 0:
            return
        step = 0.24 if dy > 0 else -0.24
        y1 = max(0.12, min(0.88, norm[1]))
        y2 = max(0.05, min(0.95, y1 + step))
        self.send_cmd(
            {
                "op": "swipe",
                "x1": round(norm[0], 4),
                "y1": round(y1, 4),
                "x2": round(norm[0], 4),
                "y2": round(y2, 4),
                "ms": 155,
            }
        )

    def keyPressEvent(self, ev) -> None:
        if not self.interactive:
            return
        key = ev.key()
        mods = ev.modifiers()
        if key == Qt.Key_Escape:
            self.send_cmd({"op": "key", "name": "back"})
            return
        if key == Qt.Key_Backspace:
            self.send_cmd({"op": "backspace"})
            return
        if (mods & Qt.ControlModifier) and key == Qt.Key_V:
            cb = QApplication.clipboard()
            txt = cb.text() if cb else ""
            if txt:
                self.send_cmd({"op": "text", "text": txt, "paste": True})
            return
        txt = ev.text()
        if txt and not (mods & (Qt.ControlModifier | Qt.AltModifier)):
            if key in (Qt.Key_Return, Qt.Key_Enter):
                self.send_cmd({"op": "text", "text": "\n", "paste": False})
            elif ord(txt[0]) >= 32:
                self.send_cmd({"op": "text", "text": txt, "paste": False})


class CompanionMirrorWindow(QWidget):
    """Minimal, aspect-fitted Phone Viewer + adaptive MausShot Dock (hides unused controls on Lite build)."""

    frame_arrived = pyqtSignal(QImage)
    meta_updated = pyqtSignal(dict)
    disconnected = pyqtSignal(str)
    session_closed = pyqtSignal(str)

    TOP_BAR_H = 30
    DOCK_W = 52

    def __init__(
        self,
        session_id: str,
        sock: socket.socket,
        addr: tuple[str, int],
        hello: dict,
        mausshot_mod,
        record_card_cls,
        on_open_hub: Callable[[], None] | None = None,
        hub_widget: QWidget | None = None,
    ) -> None:
        super().__init__()
        self.session_id = session_id
        self.sock = sock
        self.addr = addr
        self.hello = hello
        self.mausshot_mod = mausshot_mod
        self.record_card_cls = record_card_cls
        self.on_open_hub = on_open_hub
        self.hub_widget = hub_widget

        self.model = str(hello.get("model") or addr[0])
        self.android_ver = str(hello.get("android") or "")
        self.enc_w = int(hello.get("w") or 720)
        self.enc_h = int(hello.get("h") or 1280)
        self.acc_cap = bool(hello.get("acc_cap", hello.get("acc", False)))
        self.acc_enabled = bool(hello.get("acc", False))
        self._always_on_top = False
        self._resizing_aspect = False

        self._send_lock = threading.Lock()
        self._stop_evt = threading.Event()
        self._decoder: H264DecoderPipe | None = None
        self._last_csd: bytes = b""
        self._rec_lock = threading.Lock()
        self._rec_proc: subprocess.Popen | None = None
        self._rec_stop_evt = threading.Event()
        self._rec_thread: threading.Thread | None = None
        self._rec_out_path = ""
        self._rec_w = 0
        self._rec_h = 0
        self._rec_started_at = 0.0
        self._latest_frame_lock = threading.Lock()
        self._latest_frame: QImage | None = None
        self._child_windows: list[QWidget] = []
        self._active_overlay = None

        self.setWindowTitle(f"MausMirror • {self.model}")
        self.setStyleSheet(
            """
            QWidget { background-color: #0b0b10; color: #f4f4f7; font-family: 'Segoe UI', 'Ubuntu', sans-serif; }
            QFrame#DockBar { background-color: #161620; border-left: 1px solid #282838; }
            QFrame#TopBar { background-color: #161620; border-bottom: 1px solid #282838; }
            QPushButton {
                background-color: #222230; color: #f4f4f7; border: 1px solid #323246;
                border-radius: 8px; font-size: 13px; font-weight: 600; padding: 3px;
            }
            QPushButton:hover { background-color: #9333ea; border-color: #a855f7; color: #ffffff; }
            QPushButton#TopToolBtn {
                background: transparent; border: 1px solid transparent; border-radius: 6px;
                font-size: 12px; padding: 0px 6px; color: #b4b4c8;
            }
            QPushButton#TopToolBtn:hover { background: #282838; color: #ffffff; }
            QPushButton#TopToolBtnActive {
                background: #3b1d5e; border: 1px solid #9333ea; border-radius: 6px;
                font-size: 12px; padding: 0px 6px; color: #e9d5ff;
            }
            QPushButton#RecIdleBtn { color: #f87171; border-color: #5c2831; font-size: 15px; }
            QPushButton#RecIdleBtn:hover { background-color: #dc2626; color: #ffffff; }
            QPushButton#RecActiveBtn { background-color: #dc2626; border-color: #f87171; color: #ffffff; font-size: 10px; padding: 1px 2px; }
            QPushButton#CloseBtn:hover { background-color: #dc2626; border-color: #ef4444; }
            """
        )

        self._build_ui()
        self._fit_window_to_aspect(self.enc_w, self.enc_h)

        self.frame_arrived.connect(self._on_frame)
        self.meta_updated.connect(self._on_meta)
        self.disconnected.connect(self._on_disconnected)

        self._rec_timer = QTimer(self)
        self._rec_timer.timeout.connect(self._tick_record_label)
        self._rec_timer.start(300)

        self._restart_decoder(self.enc_w, self.enc_h)
        threading.Thread(target=self._recv_loop, daemon=True, name=f"MausCompanion-Rx-{self.model}").start()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Slim Top Bar
        top = QFrame()
        top.setObjectName("TopBar")
        top.setFixedHeight(self.TOP_BAR_H)
        tl = QHBoxLayout(top)
        tl.setContentsMargins(10, 2, 6, 2)
        tl.setSpacing(4)

        self.lbl_info = QLabel(f"📱 {self.model} • {self.enc_w}×{self.enc_h}")
        self.lbl_info.setStyleSheet("font-size: 11px; font-weight: 700; color: #e4e4ef; background: transparent;")
        tl.addWidget(self.lbl_info)
        tl.addStretch(1)

        if self.acc_cap:
            self.lbl_acc_dot = QLabel("🖱" if self.acc_enabled else "")
            self.lbl_acc_dot.setToolTip("Điều khiển chuột/phím đang BẬT" if self.acc_enabled else "")
            self.lbl_acc_dot.setStyleSheet("font-size: 12px; background: transparent;")
            tl.addWidget(self.lbl_acc_dot)
        else:
            self.lbl_acc_dot = None

        self.btn_ontop = QPushButton("📌")
        self.btn_ontop.setObjectName("TopToolBtn")
        self.btn_ontop.setFixedHeight(22)
        self.btn_ontop.setToolTip("Bật/Tắt luôn nổi cửa sổ điện thoại trên cùng")
        self.btn_ontop.clicked.connect(self._toggle_always_on_top)
        tl.addWidget(self.btn_ontop)

        if self.on_open_hub is not None:
            btn_hub = QPushButton("+")
            btn_hub.setObjectName("TopToolBtn")
            btn_hub.setFixedSize(24, 22)
            btn_hub.setToolTip("Mở lại Hub MausMirror để nối thêm thiết bị")
            btn_hub.clicked.connect(self.on_open_hub)
            tl.addWidget(btn_hub)

        root.addWidget(top)

        # Body: Left = Aspect-fitted Video Canvas | Right = Slim Adaptive Dock
        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)

        self.canvas = PhoneVideoCanvas(self.send_cmd, interactive=self.acc_enabled, parent=self)
        body.addWidget(self.canvas, 1)

        dock = QFrame()
        dock.setObjectName("DockBar")
        dock.setFixedWidth(self.DOCK_W)
        dl = QVBoxLayout(dock)
        dl.setContentsMargins(5, 8, 5, 8)
        dl.setSpacing(6)

        def add_btn(lbl: str, tip: str, cb, obj_name: str = "", h: int = 34) -> QPushButton:
            b = QPushButton(lbl)
            b.setFixedSize(40, h)
            b.setToolTip(tip)
            if obj_name:
                b.setObjectName(obj_name)
            b.clicked.connect(cb)
            dl.addWidget(b)
            return b

        def add_sep() -> None:
            ln = QFrame()
            ln.setFrameShape(QFrame.HLine)
            ln.setStyleSheet("background-color: #282838; max-height: 1px; border: none;")
            dl.addWidget(ln)

        # Core MausShot capture & record weapons (always shown)
        add_btn("📋", "Copy nhanh ảnh gốc điện thoại vào clipboard (1 bấm, giữ 100% độ nét)", lambda: self._capture_frame("copy"))
        add_btn("✏️", "Chụp & mở công cụ Vẽ / Khoanh lỗi / Che mờ / Up link (MausShot)", lambda: self._capture_frame("annotate"))
        add_btn("📌", "Chụp & Ghim nổi ảnh điện thoại cạnh Android Studio", lambda: self._capture_frame("pin"))
        self.btn_rec = add_btn("●", "Quay MP4 nét gốc / xuất GIF báo bug + Up link catbox", self._toggle_recording, obj_name="RecIdleBtn", h=40)

        # Optional remote-control buttons: ONLY shown when phone runs Full APK with Accessibility enabled!
        self._ctrl_widgets: list[QWidget] = []
        if self.acc_cap:
            sep_ctrl = QFrame()
            sep_ctrl.setFrameShape(QFrame.HLine)
            sep_ctrl.setStyleSheet("background-color: #282838; max-height: 1px; border: none;")
            dl.addWidget(sep_ctrl)
            self._ctrl_widgets.append(sep_ctrl)
            for lbl, tip, cb in (
                ("◀", "Back (Quay lại)", lambda: self.send_cmd({"op": "key", "name": "back"})),
                ("●", "Home (Màn hình chính)", lambda: self.send_cmd({"op": "key", "name": "home"})),
                ("■", "Recents (Đa nhiệm)", lambda: self.send_cmd({"op": "key", "name": "recents"})),
                ("🔔", "Thanh thông báo", lambda: self.send_cmd({"op": "key", "name": "notifications"})),
                ("⌨", "Gõ / Dán tiếng Việt sang điện thoại", self._prompt_send_text),
            ):
                b = add_btn(lbl, tip, cb)
                self._ctrl_widgets.append(b)
            self._sync_ctrl_visibility()

        add_sep()
        add_btn("🔄", "Làm tươi khung hình (Keyframe H.264)", lambda: self.send_cmd({"op": "keyframe"}))

        dl.addStretch(1)
        add_btn("✕", "Ngắt kết nối & đóng cửa sổ", self.close, obj_name="CloseBtn")
        body.addWidget(dock)

        root.addLayout(body, 1)

    def _sync_ctrl_visibility(self) -> None:
        self.canvas.interactive = self.acc_enabled
        for w in self._ctrl_widgets:
            w.setVisible(self.acc_enabled)
        if self.lbl_acc_dot is not None:
            self.lbl_acc_dot.setText("🖱" if self.acc_enabled else "")

    def _toggle_always_on_top(self) -> None:
        self._always_on_top = not self._always_on_top
        pos = self.pos()
        self.setWindowFlag(Qt.WindowStaysOnTopHint, self._always_on_top)
        self.btn_ontop.setObjectName("TopToolBtnActive" if self._always_on_top else "TopToolBtn")
        self.btn_ontop.style().unpolish(self.btn_ontop)
        self.btn_ontop.style().polish(self.btn_ontop)
        self.show()
        self.move(pos)

    def _fit_window_to_aspect(self, w: int, h: int) -> None:
        """Resize window to tightly hug phone aspect ratio with zero black sidebars."""
        scr = QGuiApplication.screenAt(self.frameGeometry().center()) or QGuiApplication.primaryScreen()
        ag = scr.availableGeometry() if scr else QRect(0, 0, 1920, 1080)
        max_vid_h = int(ag.height() * 0.80) - self.TOP_BAR_H
        max_vid_w = int(ag.width() * 0.78) - self.DOCK_W

        ratio = float(max(1, w)) / float(max(1, h))
        vid_h = min(max_vid_h, max(540, min(h, 800)))
        vid_w = int(round(vid_h * ratio))
        if vid_w > max_vid_w:
            vid_w = max_vid_w
            vid_h = int(round(vid_w / max(0.15, ratio)))

        self._resizing_aspect = True
        self.resize(max(240, vid_w) + self.DOCK_W, max(320, vid_h) + self.TOP_BAR_H)
        self._resizing_aspect = False

    def resizeEvent(self, ev) -> None:
        super().resizeEvent(ev)
        # Keep tight phone aspect ratio whenever user drags window height/width
        if self._resizing_aspect or self.enc_w <= 0 or self.enc_h <= 0:
            return
        old_sz = ev.oldSize()
        new_sz = ev.size()
        if not old_sz.isValid():
            return
        ratio = float(self.enc_w) / float(self.enc_h)
        vid_w = max(160, new_sz.width() - self.DOCK_W)
        vid_h = max(200, new_sz.height() - self.TOP_BAR_H)
        dw = abs(new_sz.width() - old_sz.width())
        dh = abs(new_sz.height() - old_sz.height())
        if dh >= dw:
            target_w = int(round(vid_h * ratio)) + self.DOCK_W
            if abs(target_w - new_sz.width()) > 4:
                self._resizing_aspect = True
                QTimer.singleShot(0, lambda tw=target_w, th=new_sz.height(): self._apply_aspect_resize(tw, th))
        else:
            target_h = int(round(vid_w / max(0.15, ratio))) + self.TOP_BAR_H
            if abs(target_h - new_sz.height()) > 4:
                self._resizing_aspect = True
                QTimer.singleShot(0, lambda tw=new_sz.width(), th=target_h: self._apply_aspect_resize(tw, th))

    def _apply_aspect_resize(self, tw: int, th: int) -> None:
        try:
            self.resize(tw, th)
        finally:
            self._resizing_aspect = False

    def send_cmd(self, payload: dict) -> None:
        if self._stop_evt.is_set():
            return
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        _send_packet(self.sock, self._send_lock, PKT_CMD, raw)

    def _restart_decoder(self, w: int, h: int) -> None:
        if self._decoder is not None:
            self._decoder.stop()
            self._decoder = None
        dec = H264DecoderPipe(w, h, lambda img: self.frame_arrived.emit(img))
        if dec.start():
            self._decoder = dec
        else:
            self.mausshot_mod.notify("MausMirror", "Thiếu ffmpeg trên PC nên không giải mã được luồng H.264.")

    def _recv_loop(self) -> None:
        try:
            while not self._stop_evt.is_set():
                hdr = _recv_exact(self.sock, 5)
                if not hdr:
                    break
                pkt_type, pkt_len = struct.unpack("!BI", hdr)
                if pkt_len < 0 or pkt_len > 16 * 1024 * 1024:
                    break
                payload = _recv_exact(self.sock, pkt_len) if pkt_len > 0 else b""
                if payload is None:
                    break

                if pkt_type == PKT_H264:
                    if len(payload) >= 5 and payload[:4] == b"\x00\x00\x00\x01" and (payload[4] & 0x1F) in (7, 8):
                        self._last_csd = payload
                    dec = self._decoder
                    if dec is not None:
                        dec.feed(payload)
                elif pkt_type in (PKT_META, PKT_STATUS):
                    try:
                        obj = json.loads(payload.decode("utf-8", errors="replace"))
                        self.meta_updated.emit(obj)
                    except Exception:
                        pass
        finally:
            if not self._stop_evt.is_set():
                self.disconnected.emit("Điện thoại đã dừng chia sẻ màn hình.")

    def _on_frame(self, img: QImage) -> None:
        with self._latest_frame_lock:
            self._latest_frame = img
        self.canvas.set_frame(img)

    def _on_meta(self, obj: dict) -> None:
        if "acc" in obj:
            self.acc_enabled = bool(obj["acc"])
            self._sync_ctrl_visibility()
        nw = int(obj.get("w") or 0)
        nh = int(obj.get("h") or 0)
        if nw >= 64 and nh >= 64 and (nw != self.enc_w or nh != self.enc_h):
            self.enc_w, self.enc_h = nw, nh
            self.lbl_info.setText(f"📱 {self.model} • {nw}×{nh}")
            self._restart_decoder(nw, nh)
            self._fit_window_to_aspect(nw, nh)

    def _on_disconnected(self, msg: str) -> None:
        if self._rec_proc is not None:
            self._stop_recording(show_card=True)
        self.mausshot_mod.notify("MausMirror", f"{self.model}: {msg}")
        self.close()

    def _prompt_send_text(self) -> None:
        txt, ok = QInputDialog.getText(
            self,
            f"Gửi chữ sang {self.model}",
            "Nhập hoặc dán văn bản (hỗ trợ tiếng Việt có dấu):",
        )
        if ok and txt:
            self.send_cmd({"op": "text", "text": txt, "paste": True})

    def _capture_frame(self, mode: str) -> None:
        img = self.canvas.current_frame()
        if img is None or img.isNull():
            self.mausshot_mod.notify("MausMirror", "Chưa có khung hình từ điện thoại để chụp.")
            return
        phone_pm = QPixmap.fromImage(img)

        if mode == "copy":
            copy_phone_pixmap_fast(phone_pm, self.mausshot_mod)
            return

        if mode == "pin":
            scr = QGuiApplication.screenAt(self.frameGeometry().center()) or QGuiApplication.primaryScreen()
            max_h = int(scr.availableGeometry().height() * 0.72) if scr else 720
            if phone_pm.height() > max_h:
                phone_pm = phone_pm.scaledToHeight(max_h, Qt.SmoothTransformation)
            pin_win = self.mausshot_mod.PinWindow(phone_pm)
            pin_win.mousePressEvent = lambda ev, w=pin_win: (
                setattr(w, "drag_offset", ev.globalPos() - w.frameGeometry().topLeft())
                if ev.button() == Qt.LeftButton
                else (w.close() if ev.button() == Qt.RightButton else None)
            )
            pin_win.mouseDoubleClickEvent = lambda _ev, w=pin_win: w.close()
            pin_win.show()
            self._child_windows.append(pin_win)
            self.mausshot_mod.notify("MausMirror", "Đã ghim màn điện thoại (chuột phải / nhấp đúp để đóng).")
            return

        # mode == "annotate": clean multi-monitor MausShotOverlay
        hide_list = [w for w in (self.hub_widget,) if w is not None]
        self._active_overlay = open_phone_in_mausshot_overlay(
            phone_pm=phone_pm,
            anchor_widget=self,
            mausshot_mod=self.mausshot_mod,
            on_done=lambda: setattr(self, "_active_overlay", None),
            hide_widgets=hide_list,
        )

    def _toggle_recording(self) -> None:
        if self._rec_proc is not None:
            self._stop_recording(show_card=True)
        else:
            self._start_recording()

    def _start_recording(self) -> None:
        ff = shutil.which("ffmpeg")
        if not ff:
            self.mausshot_mod.notify("MausMirror", "Chưa cài ffmpeg để quay video MP4.")
            return
        with self._latest_frame_lock:
            cur_img = self._latest_frame
        if cur_img is None or cur_img.isNull():
            self.mausshot_mod.notify("MausMirror", "Chưa nhận được khung hình từ điện thoại để bắt đầu quay.")
            return

        # Ensure even dimensions for yuv420p H.264 compatibility across Chrome, Zalo, iOS, Catbox
        rec_w = max(16, (cur_img.width() // 2) * 2)
        rec_h = max(16, (cur_img.height() // 2) * 2)

        save_dir = getattr(self.mausshot_mod, "SAVE_VIDEO_DIR", os.path.expanduser("~/Videos/MausShot"))
        os.makedirs(save_dir, exist_ok=True)
        ts = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        safe_model = re.sub(r"[^a-zA-Z0-9_-]", "_", self.model)[:24] or "Android"
        out_mp4 = os.path.join(save_dir, f"Phone_{safe_model}_{ts}.mp4")

        cmd = [
            ff,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-s",
            f"{rec_w}x{rec_h}",
            "-r",
            "30",
            "-i",
            "pipe:0",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-crf",
            "21",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            out_mp4,
        ]
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                bufsize=0,
                **_subproc_kwargs(),
            )
        except Exception as e:
            self.mausshot_mod.notify("MausMirror", f"Không khởi chạy được bộ quay ffmpeg: {e}")
            return

        self._rec_proc = proc
        self._rec_out_path = out_mp4
        self._rec_w = rec_w
        self._rec_h = rec_h
        self._rec_stop_evt.clear()
        self._rec_started_at = time.monotonic()

        self._rec_thread = threading.Thread(
            target=self._record_pump_loop,
            args=(proc, rec_w, rec_h),
            daemon=True,
            name="MausCompanion-RecPump",
        )
        self._rec_thread.start()

        self.btn_rec.setObjectName("RecActiveBtn")
        self.btn_rec.style().unpolish(self.btn_rec)
        self.btn_rec.style().polish(self.btn_rec)
        self.btn_rec.setText("⏹\n0:00")
        self.mausshot_mod.notify("MausMirror", "Đang quay video màn hình điện thoại (30fps chuẩn thời gian thực)...")

    def _record_pump_loop(self, proc: subprocess.Popen, rec_w: int, rec_h: int) -> None:
        """Feed constant 30fps wall-clock frames so recorded MP4 duration always matches real time 1:1."""
        fps = 30.0
        frame_interval = 1.0 / fps
        t_start = time.monotonic()
        frame_idx = 0
        last_bytes: bytes | None = None

        while not self._rec_stop_evt.is_set() and proc.poll() is None:
            with self._latest_frame_lock:
                img = self._latest_frame
            if img is not None and not img.isNull():
                if img.width() != rec_w or img.height() != rec_h:
                    canvas = QImage(rec_w, rec_h, QImage.Format_RGB888)
                    canvas.fill(QColor(0, 0, 0))
                    scaled = img.scaled(rec_w, rec_h, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                    p = QPainter(canvas)
                    p.drawImage((rec_w - scaled.width()) // 2, (rec_h - scaled.height()) // 2, scaled)
                    p.end()
                    use_img = canvas
                else:
                    use_img = img if img.format() == QImage.Format_RGB888 else img.convertToFormat(QImage.Format_RGB888)
                bpl = use_img.bytesPerLine()
                row_bytes = rec_w * 3
                ptr = use_img.bits()
                ptr.setsize(bpl * rec_h)
                raw = bytes(ptr)
                if bpl == row_bytes:
                    last_bytes = raw
                else:
                    last_bytes = b"".join(raw[y * bpl : y * bpl + row_bytes] for y in range(rec_h))

            if last_bytes is not None and proc.stdin is not None:
                try:
                    proc.stdin.write(last_bytes)
                except Exception:
                    break

            frame_idx += 1
            next_t = t_start + frame_idx * frame_interval
            sleep_s = next_t - time.monotonic()
            if sleep_s > 0.0:
                self._rec_stop_evt.wait(sleep_s)

        try:
            if proc.stdin is not None:
                proc.stdin.flush()
                proc.stdin.close()
        except Exception:
            pass

    def _tick_record_label(self) -> None:
        if self._rec_proc is not None:
            secs = int(max(0.0, time.monotonic() - self._rec_started_at))
            mm, ss = divmod(secs, 60)
            self.btn_rec.setText(f"⏹\n{mm:01d}:{ss:02d}")

    def _stop_recording(self, show_card: bool = True) -> None:
        proc = self._rec_proc
        self._rec_proc = None
        out_mp4 = self._rec_out_path
        self._rec_out_path = ""
        thr = self._rec_thread
        self._rec_thread = None

        self._rec_stop_evt.set()
        dur = max(0.5, time.monotonic() - self._rec_started_at)

        self.btn_rec.setObjectName("RecIdleBtn")
        self.btn_rec.style().unpolish(self.btn_rec)
        self.btn_rec.style().polish(self.btn_rec)
        self.btn_rec.setText("●")

        if thr is not None and thr.is_alive():
            thr.join(timeout=3.0)
        if proc is not None:
            try:
                proc.wait(timeout=8.0)
            except Exception:
                try:
                    proc.terminate()
                    proc.wait(timeout=2.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass

        ok_mp4 = bool(out_mp4 and os.path.exists(out_mp4) and os.path.getsize(out_mp4) > 1024)
        if show_card and ok_mp4 and self.record_card_cls is not None:
            card = self.record_card_cls(out_mp4, dur, self.model, self.mausshot_mod)
            card.move(max(40, self.x() + 40), max(40, self.y() + 40))
            card.show()
            card.raise_()
            self._child_windows.append(card)
        elif show_card:
            self.mausshot_mod.notify("MausMirror", "Không đóng gói được file MP4 (kiểm tra ffmpeg).")

    def closeEvent(self, ev) -> None:
        self._rec_timer.stop()
        if self._rec_proc is not None:
            self._stop_recording(show_card=False)
        if not self._stop_evt.is_set():
            self.send_cmd({"op": "stop"})
            self._stop_evt.set()
        try:
            self.sock.close()
        except Exception:
            pass
        if self._decoder is not None:
            self._decoder.stop()
            self._decoder = None
        self.session_closed.emit(self.session_id)
        super().closeEvent(ev)
