#!/usr/bin/env python3
"""MausShot - Lightweight Lightshot-style screenshot & annotation tool (Linux / Windows / macOS)."""

import argparse
import ctypes
import datetime
import getpass
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import urllib.request
import uuid

# On Linux Wayland sessions with XWayland available, prefer xcb so fullscreen
# multi-monitor geometry, global cursor coords, and window activation work reliably.
if (
    sys.platform.startswith("linux")
    and not os.environ.get("QT_QPA_PLATFORM")
    and os.environ.get("DISPLAY")
    and (
        os.environ.get("XDG_SESSION_TYPE", "").strip().lower() == "wayland"
        or bool(os.environ.get("WAYLAND_DISPLAY"))
    )
):
    os.environ["QT_QPA_PLATFORM"] = "xcb"

from PyQt5.QtCore import (
    QAbstractNativeEventFilter,
    QBuffer,
    QByteArray,
    QEvent,
    QEventLoop,
    QIODevice,
    QLockFile,
    QObject,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    Qt,
    QTimer,
    QUrl,
    pyqtSlot,
    pyqtSignal,
)
from PyQt5.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QIcon,
    QKeySequence,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
)
from PyQt5.QtNetwork import QLocalServer, QLocalSocket
from PyQt5.QtWidgets import (
    QAction,
    QApplication,
    QFileDialog,
    QLabel,
    QMenu,
    QPlainTextEdit,
    QSystemTrayIcon,
    QWidget,
)

APP_NAME = "MausShot"
APP_VERSION = "1.2.4"
_USER_TAG = re.sub(r"[^A-Za-z0-9_]", "_", getpass.getuser() or "user")
LOCK_PATH = os.path.join(tempfile.gettempdir(), f"mausshot_instance_{_USER_TAG}.lock")
TRAY_LOCK_PATH = os.path.join(tempfile.gettempdir(), f"mausshot_tray_{_USER_TAG}.lock")
IPC_SERVER_NAME = f"mausshot_ipc_{_USER_TAG}"
SAVE_DIR = os.path.expanduser("~/Pictures/Screenshots")
RESOURCE_DIR = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
ICON_PATH = os.path.join(RESOURCE_DIR, "mausshot.svg")

COLORS = [
    ("Đỏ", QColor(244, 67, 54)),
    ("Cam", QColor(255, 152, 0)),
    ("Vàng", QColor(255, 235, 59)),
    ("Xanh lá", QColor(76, 175, 80)),
    ("Cyan", QColor(0, 188, 212)),
    ("Xanh dương", QColor(33, 150, 243)),
    ("Tím", QColor(156, 39, 176)),
    ("Trắng", QColor(255, 255, 255)),
    ("Đen", QColor(20, 20, 24)),
]

STROKE_SIZES = [2.5, 4.5, 8.0]

BTN_SIZE = 32
TB_PAD = 5
TB_GAP = 3


def is_wayland() -> bool:
    if not sys.platform.startswith("linux"):
        return False
    return (
        os.environ.get("XDG_SESSION_TYPE", "").strip().lower() == "wayland"
        or bool(os.environ.get("WAYLAND_DISPLAY"))
    )


def is_xcb_platform() -> bool:
    app = QApplication.instance()
    return bool(app is not None and app.platformName().startswith("xcb"))


def show_overlay_for_platform(overlay: "MausShotOverlay") -> None:
    if sys.platform.startswith("linux"):
        overlay.showFullScreen()
    else:
        overlay.show()


def copy_pixmap_linux(pm: QPixmap) -> None:
    if is_wayland() and shutil.which("wl-copy"):
        try:
            ba = QByteArray()
            buf = QBuffer(ba)
            buf.open(QIODevice.WriteOnly)
            pm.save(buf, "PNG")
            buf.close()
            proc = subprocess.Popen(
                ["wl-copy", "-t", "image/png"],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            if proc.stdin is not None:
                proc.stdin.write(bytes(ba))
                proc.stdin.close()
            proc.wait(timeout=2)
            return
        except Exception:
            pass

    fd, tmp_path = tempfile.mkstemp(prefix="mausshot_clip_", suffix=".png")
    os.close(fd)
    pm.save(tmp_path, "PNG")
    kwargs: dict = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
        "start_new_session": True,
    }
    if is_wayland() and os.environ.get("DISPLAY"):
        env = dict(os.environ)
        env["QT_QPA_PLATFORM"] = "xcb"
        kwargs["env"] = env
    subprocess.Popen(self_command("--serve-clipboard", tmp_path), **kwargs)


def build_app_icon() -> QIcon:
    if os.path.exists(ICON_PATH):
        icon = QIcon(ICON_PATH)
        if not icon.isNull() and not icon.pixmap(32, 32).isNull():
            return icon
    pm = QPixmap(64, 64)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(147, 51, 234))
    p.drawRoundedRect(4, 4, 56, 56, 14, 14)
    p.setPen(QPen(QColor(255, 255, 255), 4, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    p.setBrush(Qt.NoBrush)
    p.drawRect(18, 18, 28, 28)
    p.drawLine(12, 24, 18, 24)
    p.drawLine(24, 12, 24, 18)
    p.drawLine(46, 40, 52, 40)
    p.drawLine(40, 46, 40, 52)
    p.end()
    return QIcon(pm)


def self_command(*extra_args: str) -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, *extra_args]
    return [sys.executable, os.path.abspath(__file__), *extra_args]


def notify(title: str, body: str) -> None:
    try:
        if sys.platform.startswith("linux"):
            icon = ICON_PATH if os.path.exists(ICON_PATH) else "camera-photo"
            subprocess.Popen(
                ["notify-send", "-a", APP_NAME, "-i", icon, title, body],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        elif sys.platform == "darwin":
            safe_title = title.replace('"', '\\"')
            safe_body = body.replace('"', '\\"')
            subprocess.Popen(
                ["osascript", "-e", f'display notification "{safe_body}" with title "{safe_title}"'],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        elif sys.platform == "win32":
            from PyQt5.QtWidgets import QSystemTrayIcon

            app = QApplication.instance()
            if app is not None and QSystemTrayIcon.isSystemTrayAvailable():
                tray = QSystemTrayIcon(app.windowIcon(), app)
                tray.show()
                tray.showMessage(title, body, QSystemTrayIcon.Information, 3500)
    except Exception:
        pass


def spawn_detached(args: list[str]) -> None:
    kwargs: dict = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if sys.platform == "win32":
        flags = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        kwargs["creationflags"] = flags
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(args, **kwargs)


def apply_x11_fullscreen_all_monitors(widget: QWidget) -> None:
    """Ask the X11 window manager to fullscreen across all monitors without grabbing input."""
    if not sys.platform.startswith("linux"):
        return
    dpy_ptr = None
    xlib = None
    try:
        xlib = ctypes.cdll.LoadLibrary("libX11.so.6")
        xlib.XOpenDisplay.restype = ctypes.c_void_p
        xlib.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        xlib.XDefaultRootWindow.restype = ctypes.c_ulong
        xlib.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
        xlib.XInternAtom.restype = ctypes.c_ulong
        xlib.XSendEvent.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.c_long,
            ctypes.c_void_p,
        ]
        xlib.XSendEvent.restype = ctypes.c_int
        xlib.XFlush.argtypes = [ctypes.c_void_p]
        xlib.XCloseDisplay.argtypes = [ctypes.c_void_p]

        dpy_ptr = xlib.XOpenDisplay(None)
        if not dpy_ptr:
            return
        win_id = ctypes.c_ulong(int(widget.winId()))
        root_id = ctypes.c_ulong(xlib.XDefaultRootWindow(dpy_ptr))

        class XClientMessageData(ctypes.Union):
            _fields_ = [("l", ctypes.c_long * 5)]

        class XClientMessageEvent(ctypes.Structure):
            _fields_ = [
                ("type", ctypes.c_int),
                ("serial", ctypes.c_ulong),
                ("send_event", ctypes.c_int),
                ("display", ctypes.c_void_p),
                ("window", ctypes.c_ulong),
                ("message_type", ctypes.c_ulong),
                ("format", ctypes.c_int),
                ("data", XClientMessageData),
            ]

        def send_root_msg(atom_name: bytes, data_vals: list[int]) -> None:
            atom = xlib.XInternAtom(dpy_ptr, atom_name, 0)
            if not atom:
                return
            ev = XClientMessageEvent()
            ev.type = 33  # ClientMessage
            ev.display = dpy_ptr
            ev.window = win_id
            ev.message_type = atom
            ev.format = 32
            for idx in range(5):
                ev.data.l[idx] = data_vals[idx] if idx < len(data_vals) else 0
            # SubstructureRedirectMask | SubstructureNotifyMask = 0x180000
            xlib.XSendEvent(dpy_ptr, root_id, 0, 0x180000, ctypes.byref(ev))

        # Span _NET_WM_FULLSCREEN_MONITORS across all Xinerama monitors
        try:
            xin = ctypes.cdll.LoadLibrary("libXinerama.so.1")

            class XineramaScreenInfo(ctypes.Structure):
                _fields_ = [
                    ("screen_number", ctypes.c_int),
                    ("x_org", ctypes.c_short),
                    ("y_org", ctypes.c_short),
                    ("width", ctypes.c_short),
                    ("height", ctypes.c_short),
                ]

            xin.XineramaQueryScreens.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
            xin.XineramaQueryScreens.restype = ctypes.POINTER(XineramaScreenInfo)
            xin.XFree.argtypes = [ctypes.c_void_p]
            cnt = ctypes.c_int(0)
            screens = xin.XineramaQueryScreens(dpy_ptr, ctypes.byref(cnt))
            if screens and cnt.value > 1:
                infos = [screens[i] for i in range(cnt.value)]
                top_idx = min(range(len(infos)), key=lambda i: infos[i].y_org)
                bot_idx = max(range(len(infos)), key=lambda i: infos[i].y_org + infos[i].height)
                left_idx = min(range(len(infos)), key=lambda i: infos[i].x_org)
                right_idx = max(range(len(infos)), key=lambda i: infos[i].x_org + infos[i].width)
                send_root_msg(
                    b"_NET_WM_FULLSCREEN_MONITORS",
                    [top_idx, bot_idx, left_idx, right_idx, 1],
                )
            if screens:
                xin.XFree(screens)
        except Exception:
            pass

        fs_atom = xlib.XInternAtom(dpy_ptr, b"_NET_WM_STATE_FULLSCREEN", 0)
        above_atom = xlib.XInternAtom(dpy_ptr, b"_NET_WM_STATE_ABOVE", 0)
        skip_tb = xlib.XInternAtom(dpy_ptr, b"_NET_WM_STATE_SKIP_TASKBAR", 0)
        skip_pg = xlib.XInternAtom(dpy_ptr, b"_NET_WM_STATE_SKIP_PAGER", 0)
        send_root_msg(b"_NET_WM_STATE", [1, fs_atom, above_atom, 1, 0])
        send_root_msg(b"_NET_WM_STATE", [1, skip_tb, skip_pg, 1, 0])
        xlib.XFlush(dpy_ptr)
    except Exception:
        pass
    finally:
        if xlib is not None and dpy_ptr:
            try:
                xlib.XCloseDisplay(dpy_ptr)
            except Exception:
                pass


def clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def make_pixelated_pixmap(full_pm: QPixmap, rect: QRect, block: int = 10) -> QPixmap | None:
    bounded = rect.intersected(full_pm.rect())
    if bounded.width() <= 1 or bounded.height() <= 1:
        return None
    sub = full_pm.copy(bounded)
    dw = max(1, bounded.width() // block)
    dh = max(1, bounded.height() // block)
    small = sub.scaled(dw, dh, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    return small.scaled(bounded.width(), bounded.height(), Qt.IgnoreAspectRatio, Qt.FastTransformation)


class Annotation:
    def __init__(self, kind: str, color: QColor, width: float):
        self.kind = kind
        self.color = QColor(color)
        self.width = width
        self.points: list[QPointF] = []
        self.start = QPointF()
        self.end = QPointF()
        self.text = ""
        self.pixel_pixmap: QPixmap | None = None
        self.pixel_rect = QRect()

    def draw(self, painter: QPainter, offset: QPointF = QPointF(0, 0), show_blur_guide: bool = False) -> None:
        painter.save()
        painter.translate(-offset)
        painter.setRenderHint(QPainter.Antialiasing, True)

        if self.kind == "pen":
            if len(self.points) >= 2:
                pen = QPen(self.color, self.width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
                painter.setPen(pen)
                painter.setBrush(Qt.NoBrush)
                path = QPainterPath(self.points[0])
                for pt in self.points[1:]:
                    path.lineTo(pt)
                painter.drawPath(path)
            elif len(self.points) == 1:
                painter.setPen(Qt.NoPen)
                painter.setBrush(self.color)
                r = self.width / 2.0
                painter.drawEllipse(self.points[0], r, r)

        elif self.kind == "highlight":
            if len(self.points) >= 2:
                c = QColor(self.color)
                c.setAlpha(95)
                pen = QPen(c, self.width * 4.5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
                painter.setPen(pen)
                painter.setBrush(Qt.NoBrush)
                path = QPainterPath(self.points[0])
                for pt in self.points[1:]:
                    path.lineTo(pt)
                painter.drawPath(path)

        elif self.kind == "line":
            pen = QPen(self.color, self.width, Qt.SolidLine, Qt.RoundCap)
            painter.setPen(pen)
            painter.drawLine(self.start, self.end)

        elif self.kind == "arrow":
            dx = self.end.x() - self.start.x()
            dy = self.end.y() - self.start.y()
            length = math.hypot(dx, dy)
            if length > 1.0:
                ux, uy = dx / length, dy / length
                head_len = min(length * 0.65, max(13.0, self.width * 3.8))
                head_w = head_len * 0.48
                bx = self.end.x() - ux * head_len * 0.72
                by = self.end.y() - uy * head_len * 0.72

                pen = QPen(self.color, self.width, Qt.SolidLine, Qt.RoundCap)
                painter.setPen(pen)
                painter.drawLine(self.start, QPointF(bx, by))

                px, py = -uy, ux
                p1 = QPointF(self.end.x() - ux * head_len + px * head_w, self.end.y() - uy * head_len + py * head_w)
                p2 = QPointF(self.end.x() - ux * head_len - px * head_w, self.end.y() - uy * head_len - py * head_w)
                notch = QPointF(self.end.x() - ux * head_len * 0.78, self.end.y() - uy * head_len * 0.78)

                painter.setPen(Qt.NoPen)
                painter.setBrush(self.color)
                painter.drawPolygon(QPolygonF([self.end, p1, notch, p2]))

        elif self.kind == "rect":
            r = QRectF(self.start, self.end).normalized()
            pen = QPen(self.color, self.width, Qt.SolidLine, Qt.SquareCap, Qt.MiterJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.NoBrush)
            painter.drawRect(r)

        elif self.kind == "blur":
            if self.pixel_pixmap is not None and not self.pixel_rect.isEmpty():
                painter.drawPixmap(self.pixel_rect.topLeft(), self.pixel_pixmap)
                if show_blur_guide:
                    pen = QPen(QColor(255, 255, 255, 190), 1.0, Qt.DashLine)
                    painter.setPen(pen)
                    painter.setBrush(Qt.NoBrush)
                    painter.drawRect(QRectF(self.pixel_rect).adjusted(0.5, 0.5, -0.5, -0.5))

        elif self.kind == "text":
            if self.text:
                font_px = int(14 + self.width * 2.2)
                font = QFont("Sans Serif")
                font.setPixelSize(font_px)
                font.setBold(True)
                painter.setFont(font)
                fm = QFontMetrics(font)
                lines = self.text.split("\n")
                y = self.start.y() + fm.ascent()
                x = self.start.x()
                for line in lines:
                    painter.setPen(QColor(0, 0, 0, 150))
                    for ddx, ddy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                        painter.drawText(QPointF(x + ddx, y + ddy), line)
                    painter.setPen(self.color)
                    painter.drawText(QPointF(x, y), line)
                    y += fm.lineSpacing()

        painter.restore()


def draw_vector_icon(painter: QPainter, icon_id: str, cx: float, cy: float, color: QColor) -> None:
    painter.save()
    painter.setRenderHint(QPainter.Antialiasing, True)
    pen = QPen(color, 1.8, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.NoBrush)

    if icon_id == "pen":
        poly = QPolygonF([
            QPointF(cx - 6, cy + 6),
            QPointF(cx - 2, cy + 5),
            QPointF(cx + 6, cy - 3),
            QPointF(cx + 3, cy - 6),
            QPointF(cx - 5, cy + 2),
        ])
        painter.drawPolygon(poly)
    elif icon_id == "line":
        painter.drawLine(QPointF(cx - 6, cy + 6), QPointF(cx + 6, cy - 6))
    elif icon_id == "arrow":
        painter.drawLine(QPointF(cx - 6, cy + 6), QPointF(cx + 5, cy - 5))
        painter.drawLine(QPointF(cx + 5, cy - 5), QPointF(cx - 1, cy - 5))
        painter.drawLine(QPointF(cx + 5, cy - 5), QPointF(cx + 5, cy + 1))
    elif icon_id == "rect":
        painter.drawRect(QRectF(cx - 6, cy - 5, 12, 10))
    elif icon_id == "highlight":
        hc = QColor(color)
        hc.setAlpha(180)
        painter.setPen(QPen(hc, 4.2, Qt.SolidLine, Qt.RoundCap))
        painter.drawLine(QPointF(cx - 6, cy + 4), QPointF(cx + 6, cy - 4))
        painter.setPen(QPen(color, 1.6, Qt.SolidLine, Qt.RoundCap))
        painter.drawLine(QPointF(cx - 6, cy + 7), QPointF(cx + 6, cy + 7))
    elif icon_id == "text":
        painter.drawLine(QPointF(cx - 6, cy - 5), QPointF(cx + 6, cy - 5))
        painter.drawLine(QPointF(cx, cy - 5), QPointF(cx, cy + 6))
        painter.drawLine(QPointF(cx - 3, cy + 6), QPointF(cx + 3, cy + 6))
    elif icon_id == "blur":
        sq = 3.5
        painter.setPen(Qt.NoPen)
        for r in range(3):
            for c in range(3):
                col = QColor(color)
                if (r + c) % 2 != 0:
                    col.setAlpha(90)
                painter.setBrush(col)
                painter.drawRect(QRectF(cx - 5.5 + c * sq, cy - 5.5 + r * sq, sq, sq))
    elif icon_id == "undo":
        path = QPainterPath()
        rect = QRectF(cx - 4.5, cy - 4.5, 11, 11)
        path.arcMoveTo(rect, 155)
        path.arcTo(rect, 155, -245)
        painter.drawPath(path)
        painter.drawLine(QPointF(cx - 5, cy - 1), QPointF(cx - 5, cy - 5))
        painter.drawLine(QPointF(cx - 5, cy - 1), QPointF(cx - 1, cy - 1))
    elif icon_id == "upload":
        painter.drawLine(QPointF(cx, cy + 3), QPointF(cx, cy - 6))
        painter.drawLine(QPointF(cx - 4, cy - 2), QPointF(cx, cy - 6))
        painter.drawLine(QPointF(cx, cy - 6), QPointF(cx + 4, cy - 2))
        painter.drawLine(QPointF(cx - 6, cy + 3), QPointF(cx - 6, cy + 6))
        painter.drawLine(QPointF(cx - 6, cy + 6), QPointF(cx + 6, cy + 6))
        painter.drawLine(QPointF(cx + 6, cy + 6), QPointF(cx + 6, cy + 3))
    elif icon_id == "pin":
        poly = QPolygonF([
            QPointF(cx - 4, cy - 5),
            QPointF(cx + 4, cy - 5),
            QPointF(cx + 3, cy + 1),
            QPointF(cx + 6, cy + 2),
            QPointF(cx - 6, cy + 2),
            QPointF(cx - 3, cy + 1),
        ])
        painter.drawPolygon(poly)
        painter.drawLine(QPointF(cx, cy + 2), QPointF(cx, cy + 7))
    elif icon_id == "save":
        painter.drawRect(QRectF(cx - 6, cy - 6, 12, 12))
        painter.drawRect(QRectF(cx - 3, cy - 6, 6, 4))
        painter.drawRect(QRectF(cx - 3.5, cy + 1, 7, 5))
    elif icon_id == "save_as":
        painter.drawRect(QRectF(cx - 6, cy - 5, 10, 11))
        painter.drawLine(QPointF(cx + 2, cy - 7), QPointF(cx + 6, cy - 3))
        painter.drawLine(QPointF(cx + 6, cy - 3), QPointF(cx + 2, cy + 1))
    elif icon_id == "copy":
        painter.drawRect(QRectF(cx - 5, cy - 3, 8, 9))
        painter.drawLine(QPointF(cx - 2, cy - 3), QPointF(cx - 2, cy - 6))
        painter.drawLine(QPointF(cx - 2, cy - 6), QPointF(cx + 6, cy - 6))
        painter.drawLine(QPointF(cx + 6, cy - 6), QPointF(cx + 6, cy + 3))
        painter.drawLine(QPointF(cx + 6, cy + 3), QPointF(cx + 3, cy + 3))
    elif icon_id == "close":
        painter.setPen(QPen(QColor(244, 88, 88), 2.0, Qt.SolidLine, Qt.RoundCap))
        painter.drawLine(QPointF(cx - 5, cy - 5), QPointF(cx + 5, cy + 5))
        painter.drawLine(QPointF(cx + 5, cy - 5), QPointF(cx - 5, cy + 5))

    painter.restore()


class InlineTextEditor(QPlainTextEdit):
    def __init__(self, parent: "MausShotOverlay", pos: QPointF, color: QColor, width: float):
        super().__init__(parent)
        self.overlay = parent
        self.origin_pos = QPointF(pos)
        self.font_px = int(14 + width * 2.2)
        font = QFont("Sans Serif")
        font.setPixelSize(self.font_px)
        font.setBold(True)
        self.setFont(font)
        self.setStyleSheet(
            f"QPlainTextEdit {{ background: rgba(18, 18, 26, 175); color: {color.name()}; "
            f"border: 1.5px solid #a855f7; border-radius: 4px; padding: 3px; }}"
        )
        self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.move(int(pos.x() - 4), int(pos.y() - 4))
        self.resize(180, self.font_px + 18)
        self.textChanged.connect(self.adjust_size)

    def adjust_size(self) -> None:
        fm = QFontMetrics(self.font())
        lines = self.toPlainText().split("\n")
        max_w = max([fm.horizontalAdvance(l) for l in lines] + [120]) + 28
        h = max(1, len(lines)) * fm.lineSpacing() + 18
        self.resize(min(600, max_w), min(400, h))

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key_Escape:
            self.overlay.cancel_inline_text()
            return
        if event.key() in (Qt.Key_Return, Qt.Key_Enter) and not (event.modifiers() & Qt.ShiftModifier):
            self.overlay.commit_inline_text()
            return
        super().keyPressEvent(event)


class MausShotOverlay(QWidget):
    def __init__(self, full_pixmap: QPixmap, vgeom: QRect, monitors: list[QRect], on_done=None):
        super().__init__()
        self.full_pixmap = full_pixmap
        self.vgeom = vgeom
        self.monitors = monitors  # Relative to overlay (0, 0)
        self.on_done = on_done
        self._finished = False
        self.total_w = vgeom.width()
        self.total_h = vgeom.height()

        self.sel: QRectF | None = None
        self.has_selection = False
        self.drag_mode: str | None = None
        self.drag_anchor = QPointF()
        self.drag_orig_sel = QRectF()

        self.active_tool: str | None = None
        self.current_color = QColor(COLORS[0][1])
        self.current_size_idx = 1
        self.show_palette = False

        self.annotations: list[Annotation] = []
        self.active_annotation: Annotation | None = None
        self.text_editor: InlineTextEditor | None = None

        primary_scr = QGuiApplication.primaryScreen()
        if primary_scr is not None:
            self.mouse_pos = QPointF(self.mapFromGlobal(primary_scr.availableGeometry().center()))
        else:
            self.mouse_pos = QPointF(self.total_w / 2.0, self.total_h / 2.0)
        from PyQt5.QtGui import QCursor
        gp = QCursor.pos()
        self.mouse_pos = QPointF(gp.x() - vgeom.x(), gp.y() - vgeom.y())

        self.hover_btn: dict | None = None
        self.toolbar_buttons: list[dict] = []
        self.palette_items: list[dict] = []
        self.palette_rect: QRectF | None = None

        self.setWindowFlags(
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WA_DeleteOnClose, False)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMouseTracking(True)
        self.setGeometry(vgeom)
        self.setCursor(Qt.CrossCursor)

    def _ensure_focus(self) -> None:
        if self.isVisible():
            if is_xcb_platform():
                apply_x11_fullscreen_all_monitors(self)
            app_inst = QApplication.instance()
            if app_inst is None or not app_inst.platformName().startswith("wayland"):
                self.activateWindow()
            self.raise_()
            if self.text_editor is None:
                self.setFocus()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._ensure_focus()
        QTimer.singleShot(50, self._ensure_focus)

    def _finish_session(self) -> None:
        if self._finished:
            return
        self._finished = True
        self.hide()
        if self.on_done is not None:
            cb = self.on_done
            self.deleteLater()
            QTimer.singleShot(0, cb)
        else:
            QApplication.quit()

    def closeEvent(self, event) -> None:
        super().closeEvent(event)
        if not self._finished:
            self._finish_session()

    def close_app(self) -> None:
        self._finish_session()

    def monitor_for_point(self, pt: QPointF) -> QRect:
        for m in self.monitors:
            if m.contains(int(pt.x()), int(pt.y())):
                return m
        return self.monitors[0] if self.monitors else QRect(0, 0, self.total_w, self.total_h)

    def normalized_sel_rect(self) -> QRect | None:
        if not self.sel:
            return None
        r = self.sel.normalized().toRect().intersected(QRect(0, 0, self.total_w, self.total_h))
        if r.width() < 2 or r.height() < 2:
            return None
        return r

    def handle_points(self, r: QRectF) -> dict[str, QPointF]:
        cx, cy = r.center().x(), r.center().y()
        return {
            "nw": r.topLeft(),
            "n": QPointF(cx, r.top()),
            "ne": r.topRight(),
            "e": QPointF(r.right(), cy),
            "se": r.bottomRight(),
            "s": QPointF(cx, r.bottom()),
            "sw": r.bottomLeft(),
            "w": QPointF(r.left(), cy),
        }

    def hit_handle(self, pt: QPointF) -> str | None:
        if not self.sel or not self.has_selection:
            return None
        for name, hp in self.handle_points(self.sel).items():
            if abs(pt.x() - hp.x()) <= 7 and abs(pt.y() - hp.y()) <= 7:
                return name
        return None

    def compute_toolbars(self) -> tuple[QRectF | None, QRectF | None]:
        self.toolbar_buttons = []
        self.palette_items = []
        if not self.sel or not self.has_selection:
            return None, None
        sx, sy, sw, sh = self.sel.x(), self.sel.y(), self.sel.width(), self.sel.height()
        if sw < 6 or sh < 6:
            return None, None

        mon = self.monitor_for_point(QPointF(sx + sw, sy + sh))
        mx, my, mw, mh = mon.x(), mon.y(), mon.width(), mon.height()

        v_tools = [
            ("pen", "pen", "Bút vẽ tự do (1)"),
            ("line", "line", "Đường thẳng (2)"),
            ("arrow", "arrow", "Mũi tên (3)"),
            ("rect", "rect", "Khung chữ nhật (4)"),
            ("highlight", "highlight", "Bút dạ quang (5)"),
            ("text", "text", "Chèn chữ (6)"),
            ("blur", "blur", "Làm mờ / Che thông tin (7)"),
            ("color", "color", "Chọn màu & nét"),
            ("undo", "undo", "Hoàn tác (Ctrl+Z)"),
        ]
        h_actions = [
            ("upload", "upload", "Upload & copy link (Ctrl+U)"),
            ("pin", "pin", "Ghim ảnh lên màn hình (Ctrl+P)"),
            ("save_as", "save_as", "Lưu thành... (Ctrl+Shift+S)"),
            ("save", "save", "Lưu nhanh (Ctrl+S)"),
            ("copy", "copy", "Copy vào Clipboard (Ctrl+C / Enter)"),
            ("close", "close", "Hủy (Esc)"),
        ]

        vw = BTN_SIZE + TB_PAD * 2
        vh = len(v_tools) * BTN_SIZE + (len(v_tools) - 1) * TB_GAP + TB_PAD * 2
        hw = len(h_actions) * BTN_SIZE + (len(h_actions) - 1) * TB_GAP + TB_PAD * 2
        hh = BTN_SIZE + TB_PAD * 2

        vx = sx + sw + 8
        if vx + vw > mx + mw - 6:
            vx = sx - vw - 8
        if vx < mx + 6:
            vx = clamp(sx + sw - vw - 6, mx + 6, mx + mw - vw - 6)
        vy = clamp(sy + sh - vh, my + 6, my + mh - vh - hh - 16)

        hx = clamp(sx + sw - hw, mx + 6, mx + mw - hw - 6)
        hy = sy + sh + 8
        if hy + hh > my + mh - 6:
            hy = sy - hh - 8
        if hy < my + 6:
            hy = clamp(sy + sh - hh - 6, my + 6, my + mh - hh - 6)

        for i, (tid, icon, tip) in enumerate(v_tools):
            self.toolbar_buttons.append({
                "id": tid,
                "icon": icon,
                "tip": tip,
                "rect": QRectF(vx + TB_PAD, vy + TB_PAD + i * (BTN_SIZE + TB_GAP), BTN_SIZE, BTN_SIZE),
            })

        for i, (tid, icon, tip) in enumerate(h_actions):
            self.toolbar_buttons.append({
                "id": tid,
                "icon": icon,
                "tip": tip,
                "rect": QRectF(hx + TB_PAD + i * (BTN_SIZE + TB_GAP), hy + TB_PAD, BTN_SIZE, BTN_SIZE),
            })

        if self.show_palette:
            cbtn = next(b for b in self.toolbar_buttons if b["id"] == "color")
            cols, rows, cell, gap = 3, 3, 24, 5
            pw = cols * cell + (cols - 1) * gap + 16
            ph = rows * cell + (rows - 1) * gap + 44
            px = vx - pw - 8 if vx - pw - 8 >= mx + 6 else vx + vw + 8
            py = clamp(cbtn["rect"].y() - 20, my + 6, my + mh - ph - 6)
            self.palette_rect = QRectF(px, py, pw, ph)
            for idx, (cname, col) in enumerate(COLORS):
                r_i, c_i = divmod(idx, cols)
                self.palette_items.append({
                    "kind": "color",
                    "value": col,
                    "name": cname,
                    "rect": QRectF(px + 8 + c_i * (cell + gap), py + 8 + r_i * (cell + gap), cell, cell),
                })
            size_y = py + 8 + rows * (cell + gap) + 6
            for idx, sw_val in enumerate(STROKE_SIZES):
                self.palette_items.append({
                    "kind": "size",
                    "value": idx,
                    "stroke": sw_val,
                    "rect": QRectF(px + 8 + idx * (cell + gap), size_y, cell, cell),
                })
        else:
            self.palette_rect = None

        return QRectF(vx, vy, vw, vh), QRectF(hx, hy, hw, hh)

    def hit_button(self, pt: QPointF) -> dict | None:
        for b in self.toolbar_buttons:
            if b["rect"].contains(pt):
                return b
        return None

    def hit_palette(self, pt: QPointF) -> dict | None:
        if not self.show_palette:
            return None
        for item in self.palette_items:
            if item["rect"].contains(pt):
                return item
        return None

    def update_cursor(self) -> None:
        pt = self.mouse_pos
        if self.hover_btn or self.hit_palette(pt):
            self.setCursor(Qt.PointingHandCursor)
        elif self.has_selection and self.sel:
            h = self.hit_handle(pt)
            if h in ("nw", "se"):
                self.setCursor(Qt.SizeFDiagCursor)
            elif h in ("ne", "sw"):
                self.setCursor(Qt.SizeBDiagCursor)
            elif h in ("n", "s"):
                self.setCursor(Qt.SizeVerCursor)
            elif h in ("e", "w"):
                self.setCursor(Qt.SizeHorCursor)
            elif self.sel.contains(pt):
                if self.active_tool is None:
                    self.setCursor(Qt.SizeAllCursor)
                elif self.active_tool == "text":
                    self.setCursor(Qt.IBeamCursor)
                else:
                    self.setCursor(Qt.CrossCursor)
            else:
                self.setCursor(Qt.CrossCursor)
        else:
            self.setCursor(Qt.CrossCursor)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.drawPixmap(0, 0, self.full_pixmap)

        if self.sel:
            s = self.sel
            # Dim outside selection using even-odd path
            dim_path = QPainterPath()
            dim_path.setFillRule(Qt.OddEvenFill)
            dim_path.addRect(0, 0, self.total_w, self.total_h)
            dim_path.addRect(s)
            painter.fillPath(dim_path, QColor(0, 0, 0, 125))

            # Draw annotations clipped inside selection
            painter.save()
            painter.setClipRect(s)
            for ann in self.annotations:
                ann.draw(painter)
            if self.active_annotation is not None:
                self.active_annotation.draw(painter, show_blur_guide=True)
            painter.restore()

            # Selection border
            painter.setPen(QPen(QColor(255, 255, 255, 240), 1.2))
            painter.setBrush(Qt.NoBrush)
            painter.drawRect(s.adjusted(0.5, 0.5, -0.5, -0.5))

            dash_pen = QPen(QColor(168, 85, 247, 245), 1.2, Qt.DashLine)
            painter.setPen(dash_pen)
            painter.drawRect(s.adjusted(0.5, 0.5, -0.5, -0.5))

            # Dimension badge
            if s.width() > 4 and s.height() > 4:
                dim_text = f"{int(round(s.width()))} × {int(round(s.height()))}"
                font = QFont("Sans Serif", 9, QFont.Bold)
                painter.setFont(font)
                fm = QFontMetrics(font)
                bw = fm.horizontalAdvance(dim_text) + 14
                bh = fm.height() + 8
                mon = self.monitor_for_point(s.topLeft())
                bx = clamp(s.x(), mon.x() + 4, mon.x() + mon.width() - bw - 4)
                by = s.y() - bh - 6
                if by < mon.y() + 4:
                    by = s.y() + 6
                painter.setRenderHint(QPainter.Antialiasing, True)
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor(22, 22, 28, 225))
                painter.drawRoundedRect(QRectF(bx, by, bw, bh), 5, 5)
                painter.setPen(QColor(246, 246, 250))
                painter.drawText(QRectF(bx, by, bw, bh), Qt.AlignCenter, dim_text)

            # Resize handles
            if self.has_selection and s.width() >= 10 and s.height() >= 10:
                painter.setRenderHint(QPainter.Antialiasing, False)
                for hp in self.handle_points(s).values():
                    hr = QRectF(hp.x() - 4, hp.y() - 4, 8, 8)
                    painter.fillRect(hr, QColor(255, 255, 255))
                    painter.setPen(QPen(QColor(147, 51, 234), 1.4))
                    painter.drawRect(hr)

            # Toolbars
            if self.has_selection:
                v_rect, h_rect = self.compute_toolbars()
                painter.setRenderHint(QPainter.Antialiasing, True)
                for tr in (v_rect, h_rect):
                    if tr:
                        painter.setPen(QPen(QColor(255, 255, 255, 36), 1.0))
                        painter.setBrush(QColor(28, 28, 36, 240))
                        painter.drawRoundedRect(tr, 8, 8)

                for b in self.toolbar_buttons:
                    br = b["rect"]
                    is_active = b["id"] == self.active_tool or (b["id"] == "color" and self.show_palette)
                    is_hover = self.hover_btn and self.hover_btn["id"] == b["id"]
                    if is_active:
                        painter.setPen(Qt.NoPen)
                        painter.setBrush(QColor(147, 51, 234, 242))
                        painter.drawRoundedRect(br, 6, 6)
                    elif is_hover:
                        painter.setPen(Qt.NoPen)
                        painter.setBrush(QColor(255, 255, 255, 35))
                        painter.drawRoundedRect(br, 6, 6)

                    if b["id"] == "color":
                        painter.setPen(QPen(QColor(255, 255, 255), 1.6))
                        painter.setBrush(self.current_color)
                        painter.drawEllipse(br.center(), 8.5, 8.5)
                    else:
                        ic = QColor(248, 248, 252)
                        if b["id"] == "undo" and not self.annotations:
                            ic = QColor(115, 115, 130)
                        draw_vector_icon(painter, b["icon"], br.center().x(), br.center().y(), ic)

                # Palette popup
                if self.show_palette and self.palette_rect:
                    painter.setPen(QPen(QColor(255, 255, 255, 42), 1.0))
                    painter.setBrush(QColor(28, 28, 36, 246))
                    painter.drawRoundedRect(self.palette_rect, 8, 8)
                    for item in self.palette_items:
                        ir = item["rect"]
                        if item["kind"] == "color":
                            painter.setPen(Qt.NoPen)
                            painter.setBrush(item["value"])
                            painter.drawEllipse(ir.center(), 9.0, 9.0)
                            if item["value"] == self.current_color:
                                painter.setPen(QPen(QColor(255, 255, 255), 2.2))
                                painter.setBrush(Qt.NoBrush)
                                painter.drawEllipse(ir.center(), 11.2, 11.2)
                        else:
                            if item["value"] == self.current_size_idx:
                                painter.setPen(Qt.NoPen)
                                painter.setBrush(QColor(147, 51, 234, 220))
                                painter.drawRoundedRect(ir, 5, 5)
                            painter.setPen(Qt.NoPen)
                            painter.setBrush(QColor(244, 244, 250))
                            rad = item["stroke"] * 0.9 + 1.0
                            painter.drawEllipse(ir.center(), rad, rad)

                # Tooltip
                if self.hover_btn:
                    br = self.hover_btn["rect"]
                    tip = self.hover_btn["tip"]
                    font = QFont("Sans Serif", 9)
                    painter.setFont(font)
                    fm = QFontMetrics(font)
                    tw = fm.horizontalAdvance(tip) + 14
                    th = fm.height() + 8
                    tmon = self.monitor_for_point(br.center())
                    tx = clamp(br.center().x() - tw / 2.0, tmon.x() + 4, tmon.x() + tmon.width() - tw - 4)
                    ty = br.y() - th - 8
                    if ty < tmon.y() + 4:
                        ty = br.bottom() + 8
                    painter.setPen(Qt.NoPen)
                    painter.setBrush(QColor(15, 15, 20, 242))
                    painter.drawRoundedRect(QRectF(tx, ty, tw, th), 5, 5)
                    painter.setPen(QColor(246, 246, 250))
                    painter.drawText(QRectF(tx, ty, tw, th), Qt.AlignCenter, tip)
        else:
            painter.fillRect(self.rect(), QColor(0, 0, 0, 115))
            mon = self.monitor_for_point(self.mouse_pos)
            hint = "Kéo để chọn vùng  ·  Ctrl+A chọn màn hình  ·  Esc hủy"
            font = QFont("Sans Serif", 10)
            painter.setFont(font)
            fm = QFontMetrics(font)
            bw = fm.horizontalAdvance(hint) + 20
            bh = fm.height() + 12
            bx = clamp(self.mouse_pos.x() + 16, mon.x() + 8, mon.x() + mon.width() - bw - 8)
            by = clamp(self.mouse_pos.y() + 20, mon.y() + 8, mon.y() + mon.height() - bh - 8)
            painter.setRenderHint(QPainter.Antialiasing, True)
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(24, 24, 32, 228))
            painter.drawRoundedRect(QRectF(bx, by, bw, bh), 6, 6)
            painter.setPen(QColor(245, 245, 250))
            painter.drawText(QRectF(bx, by, bw, bh), Qt.AlignCenter, hint)

    def start_inline_text(self, pos: QPointF) -> None:
        self.commit_inline_text()
        ed = InlineTextEditor(self, pos, self.current_color, STROKE_SIZES[self.current_size_idx])
        ed.show()
        ed.setFocus()
        self.text_editor = ed

    def commit_inline_text(self) -> None:
        if self.text_editor is not None:
            txt = self.text_editor.toPlainText().rstrip("\n")
            if txt.strip():
                ann = Annotation("text", self.current_color, STROKE_SIZES[self.current_size_idx])
                ann.start = self.text_editor.origin_pos
                ann.text = txt
                self.annotations.append(ann)
            self.text_editor.deleteLater()
            self.text_editor = None
            self.setFocus()
            self.update()

    def cancel_inline_text(self) -> None:
        if self.text_editor is not None:
            self.text_editor.deleteLater()
            self.text_editor = None
            self.setFocus()
            self.update()

    def mouseDoubleClickEvent(self, event) -> None:
        if event.button() == Qt.LeftButton and self.has_selection and self.sel:
            pt = QPointF(event.pos())
            if self.active_tool is None and self.sel.contains(pt) and not self.hit_button(pt):
                self.action_copy()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.RightButton:
            if self.text_editor is not None:
                self.cancel_inline_text()
            else:
                self.close_app()
            return

        if event.button() != Qt.LeftButton:
            return

        pt = QPointF(event.pos())

        if self.show_palette:
            pitem = self.hit_palette(pt)
            if pitem:
                if pitem["kind"] == "color":
                    self.current_color = QColor(pitem["value"])
                    if self.text_editor is not None:
                        self.text_editor.setStyleSheet(
                            f"QPlainTextEdit {{ background: rgba(18, 18, 26, 175); color: {self.current_color.name()}; "
                            f"border: 1.5px solid #a855f7; border-radius: 4px; padding: 3px; }}"
                        )
                else:
                    self.current_size_idx = pitem["value"]
                self.update()
                return

        btn = self.hit_button(pt)
        if btn:
            self.handle_toolbar_click(btn["id"])
            return

        if self.show_palette:
            self.show_palette = False
            self.update()

        if not self.has_selection:
            self.drag_mode = "creating"
            self.drag_anchor = pt
            self.sel = QRectF(pt, pt)
            self.update()
            return

        handle = self.hit_handle(pt)
        if handle and self.sel:
            self.commit_inline_text()
            self.drag_mode = f"resize_{handle}"
            self.drag_anchor = pt
            self.drag_orig_sel = QRectF(self.sel)
            return

        if self.sel and self.sel.contains(pt):
            if self.active_tool == "text":
                self.start_inline_text(pt)
                return
            if self.active_tool is not None:
                self.commit_inline_text()
                self.drag_mode = "draw"
                ann = Annotation(self.active_tool, self.current_color, STROKE_SIZES[self.current_size_idx])
                ann.start = pt
                ann.end = pt
                ann.points = [pt]
                self.active_annotation = ann
                self.update()
                return
            self.drag_mode = "moving"
            self.drag_anchor = pt
            self.drag_orig_sel = QRectF(self.sel)
            return

        if not self.annotations and self.active_tool is None:
            self.has_selection = False
            self.drag_mode = "creating"
            self.drag_anchor = pt
            self.sel = QRectF(pt, pt)
            self.update()
        else:
            self.commit_inline_text()

    def mouseMoveEvent(self, event) -> None:
        pt = QPointF(event.pos())
        self.mouse_pos = pt

        if self.drag_mode == "creating":
            self.sel = QRectF(self.drag_anchor, pt).normalized()
            self.update()
            return

        if self.drag_mode == "moving":
            dx = pt.x() - self.drag_anchor.x()
            dy = pt.y() - self.drag_anchor.y()
            ow, oh = self.drag_orig_sel.width(), self.drag_orig_sel.height()
            nx = clamp(self.drag_orig_sel.x() + dx, 0, self.total_w - ow)
            ny = clamp(self.drag_orig_sel.y() + dy, 0, self.total_h - oh)
            self.sel = QRectF(nx, ny, ow, oh)
            self.update()
            return

        if self.drag_mode and self.drag_mode.startswith("resize_"):
            h = self.drag_mode.split("_", 1)[1]
            r = QRectF(self.drag_orig_sel)
            x1, y1, x2, y2 = r.left(), r.top(), r.right(), r.bottom()
            if "w" in h:
                x1 = clamp(pt.x(), 0, x2 - 6)
            if "e" in h:
                x2 = clamp(pt.x(), x1 + 6, self.total_w)
            if "n" in h:
                y1 = clamp(pt.y(), 0, y2 - 6)
            if "s" in h:
                y2 = clamp(pt.y(), y1 + 6, self.total_h)
            self.sel = QRectF(QPointF(x1, y1), QPointF(x2, y2))
            self.update()
            return

        if self.drag_mode == "draw" and self.active_annotation is not None:
            ann = self.active_annotation
            if ann.kind in ("pen", "highlight"):
                last = ann.points[-1]
                if math.hypot(pt.x() - last.x(), pt.y() - last.y()) >= 2.0:
                    ann.points.append(pt)
            elif ann.kind == "blur":
                ann.end = pt
                brect = QRectF(ann.start, pt).normalized().toRect()
                ann.pixel_rect = brect
                ann.pixel_pixmap = make_pixelated_pixmap(self.full_pixmap, brect)
            else:
                ann.end = pt
            self.update()
            return

        old_hover = self.hover_btn
        self.hover_btn = self.hit_button(pt) if self.has_selection else None
        self.update_cursor()
        if (old_hover is None) != (self.hover_btn is None) or (
            old_hover and self.hover_btn and old_hover["id"] != self.hover_btn["id"]
        ) or not self.has_selection:
            self.update()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() != Qt.LeftButton:
            return
        if self.drag_mode == "creating":
            if self.sel and self.sel.width() >= 6 and self.sel.height() >= 6:
                self.has_selection = True
            else:
                self.sel = None
                self.has_selection = False
        elif self.drag_mode == "draw" and self.active_annotation is not None:
            ann = self.active_annotation
            valid = True
            if ann.kind in ("line", "arrow", "rect", "blur"):
                if math.hypot(ann.end.x() - ann.start.x(), ann.end.y() - ann.start.y()) < 3:
                    valid = False
            if valid:
                self.annotations.append(ann)
            self.active_annotation = None
        self.drag_mode = None
        self.update_cursor()
        self.update()

    def handle_toolbar_click(self, tid: str) -> None:
        if tid in ("pen", "line", "arrow", "rect", "highlight", "text", "blur"):
            self.commit_inline_text()
            self.active_tool = None if self.active_tool == tid else tid
            self.show_palette = False
            self.update_cursor()
            self.update()
        elif tid == "color":
            self.show_palette = not self.show_palette
            self.update()
        elif tid == "undo":
            self.action_undo()
        elif tid == "upload":
            self.action_upload()
        elif tid == "pin":
            self.action_pin()
        elif tid == "save_as":
            self.action_save_as()
        elif tid == "save":
            self.action_save()
        elif tid == "copy":
            self.action_copy()
        elif tid == "close":
            self.close_app()

    def action_undo(self) -> None:
        if self.text_editor is not None:
            self.cancel_inline_text()
        elif self.annotations:
            self.annotations.pop()
            self.update()

    def keyPressEvent(self, event) -> None:
        mods = event.modifiers()
        ctrl = bool(mods & Qt.ControlModifier)
        shift = bool(mods & Qt.ShiftModifier)
        key = event.key()

        if key == Qt.Key_Escape:
            if self.text_editor is not None:
                self.cancel_inline_text()
            elif self.show_palette:
                self.show_palette = False
                self.update()
            else:
                self.close_app()
            return

        if ctrl and key == Qt.Key_A:
            mon = self.monitor_for_point(self.mouse_pos)
            self.sel = QRectF(mon)
            self.has_selection = True
            self.update()
            return

        if ctrl and key == Qt.Key_Z:
            self.action_undo()
            return

        if ctrl and key == Qt.Key_C:
            self.action_copy()
            return

        if ctrl and key == Qt.Key_S:
            if shift:
                self.action_save_as()
            else:
                self.action_save()
            return

        if ctrl and key == Qt.Key_P:
            self.action_pin()
            return

        if ctrl and key == Qt.Key_U:
            self.action_upload()
            return

        if key in (Qt.Key_Return, Qt.Key_Enter) and self.has_selection and self.text_editor is None:
            self.action_copy()
            return

        if not ctrl and self.has_selection and self.text_editor is None:
            num_map = {
                Qt.Key_1: "pen",
                Qt.Key_2: "line",
                Qt.Key_3: "arrow",
                Qt.Key_4: "rect",
                Qt.Key_5: "highlight",
                Qt.Key_6: "text",
                Qt.Key_7: "blur",
            }
            if key in num_map:
                self.handle_toolbar_click(num_map[key])

    def render_cropped_pixmap(self) -> QPixmap | None:
        self.commit_inline_text()
        rect = self.normalized_sel_rect()
        if not rect:
            return None
        cropped = self.full_pixmap.copy(rect)
        painter = QPainter(cropped)
        offset = QPointF(rect.topLeft())
        for ann in self.annotations:
            ann.draw(painter, offset=offset)
        painter.end()
        return cropped

    def hide_overlay(self) -> None:
        self.hide()
        QApplication.processEvents()

    def action_copy(self) -> None:
        try:
            pm = self.render_cropped_pixmap()
            if not pm:
                return
            if sys.platform.startswith("linux"):
                self.hide_overlay()
                copy_pixmap_linux(pm)
                notify(APP_NAME, f"Đã copy ảnh ({pm.width()}×{pm.height()}) vào clipboard")
                self._finish_session()
            else:
                QApplication.clipboard().setPixmap(pm)
                self.hide_overlay()
                notify(APP_NAME, f"Đã copy ảnh ({pm.width()}×{pm.height()}) vào clipboard")
                if self.on_done is not None:
                    self._finish_session()
                else:
                    QTimer.singleShot(250, self._finish_session)
                return
        except Exception as e:
            self.hide_overlay()
            notify(APP_NAME, f"Lỗi copy ảnh: {e}")
        self._finish_session()

    def action_save(self) -> None:
        try:
            pm = self.render_cropped_pixmap()
            if not pm:
                return
            os.makedirs(SAVE_DIR, exist_ok=True)
            ts = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            out_path = os.path.join(SAVE_DIR, f"Screenshot_{ts}.png")
            pm.save(out_path, "PNG")
            self.hide_overlay()
            notify(APP_NAME, f"Đã lưu ảnh: {out_path}")
        except Exception as e:
            self.hide_overlay()
            notify(APP_NAME, f"Lỗi lưu ảnh: {e}")
        self._finish_session()

    def action_save_as(self) -> None:
        try:
            pm = self.render_cropped_pixmap()
            if not pm:
                return
            self.hide_overlay()
            os.makedirs(SAVE_DIR, exist_ok=True)
            ts = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            default_path = os.path.join(SAVE_DIR, f"Screenshot_{ts}.png")
            chosen, _ = QFileDialog.getSaveFileName(
                None,
                "Lưu ảnh chụp màn hình",
                default_path,
                "PNG Image (*.png);;JPEG Image (*.jpg *.jpeg)",
            )
            if chosen:
                fmt = "JPEG" if chosen.lower().endswith((".jpg", ".jpeg")) else "PNG"
                pm.save(chosen, fmt)
                notify(APP_NAME, f"Đã lưu ảnh: {chosen}")
        except Exception as e:
            self.hide_overlay()
            notify(APP_NAME, f"Lỗi lưu ảnh: {e}")
        self._finish_session()

    def action_pin(self) -> None:
        try:
            pm = self.render_cropped_pixmap()
            if not pm:
                return
            fd, tmp_path = tempfile.mkstemp(prefix="mausshot_pin_", suffix=".png")
            os.close(fd)
            pm.save(tmp_path, "PNG")
            self.hide_overlay()
            spawn_detached(self_command("--pin", tmp_path))
        except Exception as e:
            self.hide_overlay()
            notify(APP_NAME, f"Lỗi ghim ảnh: {e}")
        self._finish_session()

    def action_upload(self) -> None:
        try:
            pm = self.render_cropped_pixmap()
            if not pm:
                return
            fd, tmp_path = tempfile.mkstemp(prefix="mausshot_up_", suffix=".png")
            os.close(fd)
            pm.save(tmp_path, "PNG")
            self.hide_overlay()
            spawn_detached(self_command("--upload", tmp_path))
        except Exception as e:
            self.hide_overlay()
            notify(APP_NAME, f"Lỗi upload ảnh: {e}")
        self._finish_session()


def run_clipboard_server(png_path: str) -> None:
    if not os.path.exists(png_path):
        return
    app = QApplication(sys.argv)
    pm = QPixmap(png_path)
    cb = app.clipboard()
    cb.setPixmap(pm)

    state = {"seen_first": False}

    def on_data_changed() -> None:
        if not state["seen_first"]:
            state["seen_first"] = True
            return
        try:
            os.remove(png_path)
        except OSError:
            pass
        app.quit()

    cb.dataChanged.connect(on_data_changed)
    QTimer.singleShot(1800 * 1000, app.quit)
    app.exec_()


def run_text_clipboard_server(text: str) -> None:
    app = QApplication(sys.argv)
    cb = app.clipboard()
    cb.setText(text)
    state = {"seen_first": False}

    def on_data_changed() -> None:
        if not state["seen_first"]:
            state["seen_first"] = True
            return
        app.quit()

    cb.dataChanged.connect(on_data_changed)
    QTimer.singleShot(1800 * 1000, app.quit)
    app.exec_()


def run_upload(png_path: str) -> None:
    app = QApplication(sys.argv)
    if os.path.exists(ICON_PATH):
        app.setWindowIcon(QIcon(ICON_PATH))
    notify(APP_NAME, "Đang upload ảnh...")
    url = ""
    try:
        boundary = f"----MausShotBoundary{uuid.uuid4().hex}"
        with open(png_path, "rb") as f:
            img_bytes = f.read()
        parts = [
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="reqtype"\r\n\r\n'
            f"fileupload\r\n".encode("utf-8"),
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="fileToUpload"; filename="screenshot.png"\r\n'
            f"Content-Type: image/png\r\n\r\n".encode("utf-8"),
            img_bytes,
            f"\r\n--{boundary}--\r\n".encode("utf-8"),
        ]
        body = b"".join(parts)
        req = urllib.request.Request(
            "https://catbox.moe/user/api.php",
            data=body,
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "User-Agent": "MausShot/1.1",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            url = resp.read().decode("utf-8", errors="replace").strip()
    except Exception as e:
        os.makedirs(SAVE_DIR, exist_ok=True)
        ts = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        fallback = os.path.join(SAVE_DIR, f"Screenshot_{ts}.png")
        try:
            os.replace(png_path, fallback)
        except OSError:
            pass
        notify(APP_NAME, f"Upload thất bại ({e}). Đã lưu local: {fallback}")
        return

    try:
        os.remove(png_path)
    except OSError:
        pass

    if url.startswith("http"):
        notify(APP_NAME, f"Upload xong & đã copy link: {url}")
        cb = app.clipboard()
        cb.setText(url)
        if sys.platform.startswith("linux"):
            state = {"seen_first": False}

            def on_data_changed() -> None:
                if not state["seen_first"]:
                    state["seen_first"] = True
                    return
                app.quit()

            cb.dataChanged.connect(on_data_changed)
            QTimer.singleShot(1800 * 1000, app.quit)
            app.exec_()
        else:
            QTimer.singleShot(300, app.quit)
            app.exec_()
    else:
        notify(APP_NAME, f"Upload lỗi phản hồi: {url[:80]}")


class PinWindow(QLabel):
    def __init__(self, pm: QPixmap):
        super().__init__()
        self.pm = pm
        self.drag_offset = QPoint()
        self.setPixmap(pm)
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setStyleSheet("QLabel { border: 2px solid #9333ea; }")
        self.resize(pm.size())

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self.drag_offset = event.globalPos() - self.frameGeometry().topLeft()
        elif event.button() == Qt.RightButton:
            QApplication.quit()

    def mouseMoveEvent(self, event) -> None:
        if event.buttons() & Qt.LeftButton:
            self.move(event.globalPos() - self.drag_offset)

    def mouseDoubleClickEvent(self, event) -> None:
        QApplication.quit()

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key_Escape:
            QApplication.quit()
        elif (event.modifiers() & Qt.ControlModifier) and event.key() == Qt.Key_C:
            if sys.platform.startswith("linux"):
                copy_pixmap_linux(self.pm)
            else:
                QApplication.clipboard().setPixmap(self.pm)
            notify(APP_NAME, "Đã copy ảnh ghim vào clipboard")


def run_pin_window(png_path: str) -> None:
    if not os.path.exists(png_path):
        return
    app = QApplication(sys.argv)
    pm = QPixmap(png_path)
    try:
        os.remove(png_path)
    except OSError:
        pass
    win = PinWindow(pm)
    win.show()
    app.exec_()


def _capture_wayland_portal(vgeom: QRect) -> QPixmap:
    try:
        from PyQt5.QtDBus import QDBusConnection, QDBusMessage, QDBusObjectPath
    except Exception:
        return QPixmap()

    bus = QDBusConnection.sessionBus()
    if not bus.isConnected():
        return QPixmap()

    token = f"mausshot_{uuid.uuid4().hex[:12]}"
    sender = bus.baseService().lstrip(":").replace(".", "_")
    req_path = f"/org/freedesktop/portal/desktop/request/{sender}/{token}"

    loop = QEventLoop()
    state = {"uri": ""}

    class _PortalReceiver(QObject):
        @pyqtSlot(QDBusMessage)
        def on_response(self, msg: QDBusMessage) -> None:
            args = msg.arguments()
            if len(args) >= 2 and int(args[0]) == 0 and isinstance(args[1], dict):
                state["uri"] = str(args[1].get("uri", ""))
            loop.quit()

    receiver = _PortalReceiver()
    connected_paths = [req_path]
    bus.connect(
        "org.freedesktop.portal.Desktop",
        req_path,
        "org.freedesktop.portal.Request",
        "Response",
        receiver.on_response,
    )

    msg = QDBusMessage.createMethodCall(
        "org.freedesktop.portal.Desktop",
        "/org/freedesktop/portal/desktop",
        "org.freedesktop.portal.Screenshot",
        "Screenshot",
    )
    msg.setArguments(["", {"handle_token": token, "interactive": False}])
    reply = bus.call(msg)
    if reply.type() == QDBusMessage.ErrorMessage:
        bus.disconnect(
            "org.freedesktop.portal.Desktop",
            req_path,
            "org.freedesktop.portal.Request",
            "Response",
            receiver.on_response,
        )
        return QPixmap()

    if reply.arguments():
        ret_obj = reply.arguments()[0]
        actual_path = ret_obj.path() if isinstance(ret_obj, QDBusObjectPath) else str(ret_obj)
        if actual_path and actual_path != req_path:
            connected_paths.append(actual_path)
            bus.connect(
                "org.freedesktop.portal.Desktop",
                actual_path,
                "org.freedesktop.portal.Request",
                "Response",
                receiver.on_response,
            )

    QTimer.singleShot(15000, loop.quit)
    loop.exec_()

    for p in connected_paths:
        bus.disconnect(
            "org.freedesktop.portal.Desktop",
            p,
            "org.freedesktop.portal.Request",
            "Response",
            receiver.on_response,
        )

    uri = state["uri"]
    if not uri:
        return QPixmap()
    local_path = QUrl(uri).toLocalFile() if uri.startswith("file://") else uri
    if not local_path or not os.path.exists(local_path):
        return QPixmap()
    pm = QPixmap(local_path)
    try:
        os.remove(local_path)
    except OSError:
        pass
    if not pm.isNull() and pm.size() != vgeom.size() and not vgeom.size().isEmpty():
        pm = pm.scaled(vgeom.size(), Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    return pm


def _capture_wayland_pixmap(vgeom: QRect) -> QPixmap:
    fd, tmp_png = tempfile.mkstemp(prefix="mausshot_wl_", suffix=".png")
    os.close(fd)
    try:
        fast_cmds: list[list[str]] = []
        if shutil.which("grim"):
            fast_cmds.append(["grim", tmp_png])
        if shutil.which("spectacle"):
            fast_cmds.append(["spectacle", "-b", "-n", "-f", "-o", tmp_png])
        for cmd in fast_cmds:
            try:
                res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
                if res.returncode == 0 and os.path.exists(tmp_png) and os.path.getsize(tmp_png) > 0:
                    pm = QPixmap(tmp_png)
                    if not pm.isNull():
                        if pm.size() != vgeom.size() and not vgeom.size().isEmpty():
                            pm = pm.scaled(vgeom.size(), Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
                        return pm
            except Exception:
                continue
    finally:
        try:
            os.remove(tmp_png)
        except OSError:
            pass

    portal_pm = _capture_wayland_portal(vgeom)
    if not portal_pm.isNull():
        return portal_pm

    if shutil.which("gnome-screenshot"):
        fd2, tmp_png2 = tempfile.mkstemp(prefix="mausshot_wl_gs_", suffix=".png")
        os.close(fd2)
        try:
            res = subprocess.run(["gnome-screenshot", "-f", tmp_png2], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            if res.returncode == 0 and os.path.exists(tmp_png2) and os.path.getsize(tmp_png2) > 0:
                pm = QPixmap(tmp_png2)
                if not pm.isNull():
                    if pm.size() != vgeom.size() and not vgeom.size().isEmpty():
                        pm = pm.scaled(vgeom.size(), Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
                    return pm
        except Exception:
            pass
        finally:
            try:
                os.remove(tmp_png2)
            except OSError:
                pass

    return QPixmap()


def capture_virtual_desktop(app: QApplication) -> tuple[QPixmap, QRect, list[QRect]]:
    primary = app.primaryScreen()
    if primary is None:
        return QPixmap(), QRect(), []
    vgeom = primary.virtualGeometry()
    monitors = [s.geometry().translated(-vgeom.topLeft()) for s in app.screens()]

    if sys.platform == "darwin":
        canvas = QPixmap(vgeom.size())
        canvas.fill(Qt.black)
        painter = QPainter(canvas)
        for s in app.screens():
            spm = s.grabWindow(0)
            if not spm.isNull():
                rel = s.geometry().translated(-vgeom.topLeft())
                painter.drawPixmap(rel, spm)
        painter.end()
        return canvas, vgeom, monitors

    if is_wayland():
        wl_pm = _capture_wayland_pixmap(vgeom)
        if not wl_pm.isNull():
            return wl_pm, vgeom, monitors

    full_pixmap = primary.grabWindow(0, vgeom.x(), vgeom.y(), vgeom.width(), vgeom.height())
    return full_pixmap, vgeom, monitors


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            k32 = ctypes.windll.kernel32
            handle = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return False
            code = ctypes.c_ulong(0)
            ok = k32.GetExitCodeProcess(handle, ctypes.byref(code))
            k32.CloseHandle(handle)
            return bool(ok and code.value == 259)  # STILL_ACTIVE
        except Exception:
            return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def acquire_single_instance_lock(lock_path: str) -> QLockFile | None:
    lock_file = QLockFile(lock_path)
    lock_file.setStaleLockTime(0)
    if lock_file.tryLock(10):
        return lock_file
    ok, pid, _host, _app = lock_file.getLockInfo()
    if not ok or not _is_pid_alive(int(pid)):
        try:
            lock_file.removeStaleLockFile()
        except Exception:
            pass
        if os.path.exists(lock_path) and (not ok or not _is_pid_alive(int(pid))):
            try:
                os.remove(lock_path)
            except OSError:
                pass
        if lock_file.tryLock(10):
            return lock_file
    return None


def send_ipc_capture() -> bool:
    sock = QLocalSocket()
    sock.connectToServer(IPC_SERVER_NAME)
    if not sock.waitForConnected(250):
        return False
    sock.write(b"capture\n")
    sock.flush()
    sock.waitForBytesWritten(250)
    sock.disconnectFromServer()
    return True


def _tray_launch_command_str() -> str:
    cmd = self_command("--tray")
    return subprocess.list2cmdline(cmd) if sys.platform == "win32" else " ".join(f'"{c}"' if " " in c else c for c in cmd)


def _macos_plist_path() -> str:
    return os.path.expanduser("~/Library/LaunchAgents/com.hathai2k2.mausshot.plist")


def _linux_autostart_path() -> str:
    return os.path.expanduser("~/.config/autostart/mausshot.desktop")


def is_autostart_enabled() -> bool:
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_READ) as key:
                winreg.QueryValueEx(key, APP_NAME)
                return True
        except Exception:
            return False
    if sys.platform == "darwin":
        return os.path.exists(_macos_plist_path())
    return os.path.exists(_linux_autostart_path())


def set_autostart(enabled: bool) -> tuple[bool, str]:
    try:
        if sys.platform == "win32":
            import winreg

            run_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, run_path, 0, winreg.KEY_SET_VALUE) as key:
                if enabled:
                    winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, _tray_launch_command_str())
                else:
                    try:
                        winreg.DeleteValue(key, APP_NAME)
                    except FileNotFoundError:
                        pass
            return True, "Đã cập nhật tự khởi động trên Windows."

        if sys.platform == "darwin":
            plist_path = _macos_plist_path()
            if enabled:
                os.makedirs(os.path.dirname(plist_path), exist_ok=True)
                args_xml = "\n".join(f"        <string>{a}</string>" for a in self_command("--tray"))
                plist_body = (
                    '<?xml version="1.0" encoding="UTF-8"?>\n'
                    '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
                    '<plist version="1.0">\n<dict>\n'
                    "    <key>Label</key><string>com.hathai2k2.mausshot</string>\n"
                    "    <key>ProgramArguments</key>\n    <array>\n"
                    f"{args_xml}\n"
                    "    </array>\n"
                    "    <key>RunAtLoad</key><true/>\n"
                    "</dict>\n</plist>\n"
                )
                with open(plist_path, "w", encoding="utf-8") as f:
                    f.write(plist_body)
            elif os.path.exists(plist_path):
                os.remove(plist_path)
            return True, "Đã cập nhật tự khởi động trên macOS."

        desktop_path = _linux_autostart_path()
        if enabled:
            os.makedirs(os.path.dirname(desktop_path), exist_ok=True)
            icon_val = ICON_PATH if os.path.exists(ICON_PATH) else "mausshot"
            body = (
                "[Desktop Entry]\n"
                "Name=MausShot Tray\n"
                "Comment=Chụp ảnh và chú thích nhanh kiểu Lightshot\n"
                f"Exec={_tray_launch_command_str()}\n"
                f"Icon={icon_val}\n"
                "Terminal=false\n"
                "Type=Application\n"
                "X-GNOME-Autostart-enabled=true\n"
            )
            with open(desktop_path, "w", encoding="utf-8") as f:
                f.write(body)
        elif os.path.exists(desktop_path):
            os.remove(desktop_path)
        return True, "Đã cập nhật tự khởi động trên Linux."
    except Exception as e:
        return False, f"Lỗi cài tự khởi động: {e}"


def setup_gnome_keybind() -> tuple[bool, str]:
    if not sys.platform.startswith("linux") or not shutil.which("gsettings"):
        return False, "Không tìm thấy gsettings (chỉ áp dụng cho GNOME)."
    try:
        import ast

        this_file = os.path.abspath(__file__)
        if this_file.startswith("/opt/mausshot/") and os.path.exists("/usr/bin/mausshot"):
            cmd_target = "/usr/bin/mausshot"
        else:
            cmd_target = shutil.which("mausshot") or os.path.expanduser("~/.local/bin/mausshot")
            if not os.path.exists(cmd_target):
                cmd_target = " ".join(self_command("--capture"))

        subprocess.run(
            ["gsettings", "set", "org.gnome.shell.keybindings", "show-screenshot-ui", "['<Super>Print']"],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            cur_ss = subprocess.check_output(
                ["gsettings", "get", "org.gnome.shell.keybindings", "screenshot"],
                text=True,
            ).strip()
            if cur_ss == "['Print']":
                subprocess.run(
                    ["gsettings", "set", "org.gnome.shell.keybindings", "screenshot", "['<Shift>Print']"],
                    check=False,
                )
        except Exception:
            pass
        base = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/mausshot/"
        fallback_base = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/mausshot-alt/"
        raw = subprocess.check_output(
            ["gsettings", "get", "org.gnome.settings-daemon.plugins.media-keys", "custom-keybindings"],
            text=True,
        ).strip()
        items = [] if raw.startswith("@as ") else list(ast.literal_eval(raw))
        alt_taken = False
        for item in items:
            if item in (base, fallback_base):
                continue
            other_schema = f"org.gnome.settings-daemon.plugins.media-keys.custom-keybinding:{item}"
            try:
                other_bind = subprocess.check_output(
                    ["gsettings", "get", other_schema, "binding"],
                    text=True,
                ).strip()
                if other_bind == "'Print'":
                    subprocess.run(["gsettings", "set", other_schema, "binding", ""], check=False)
                elif other_bind.lower() == "'<ctrl><alt>s'":
                    alt_taken = True
            except Exception:
                pass
        if base not in items:
            items.append(base)
        if not alt_taken and fallback_base not in items:
            items.append(fallback_base)
        subprocess.run(
            ["gsettings", "set", "org.gnome.settings-daemon.plugins.media-keys", "custom-keybindings", str(items)],
            check=True,
        )
        schema = f"org.gnome.settings-daemon.plugins.media-keys.custom-keybinding:{base}"
        subprocess.run(["gsettings", "set", schema, "name", "MausShot"], check=True)
        subprocess.run(["gsettings", "set", schema, "command", cmd_target], check=True)
        subprocess.run(["gsettings", "set", schema, "binding", "Print"], check=True)

        if not alt_taken:
            alt_schema = f"org.gnome.settings-daemon.plugins.media-keys.custom-keybinding:{fallback_base}"
            subprocess.run(["gsettings", "set", alt_schema, "name", "MausShot (Ctrl+Alt+S)"], check=True)
            subprocess.run(["gsettings", "set", alt_schema, "command", cmd_target], check=True)
            subprocess.run(["gsettings", "set", alt_schema, "binding", "<Ctrl><Alt>s"], check=True)
            return True, f"Đã gán phím PrtSc và Ctrl+Alt+S -> {cmd_target}"
        return True, f"Đã gán phím PrtSc -> {cmd_target}"
    except Exception as e:
        return False, f"Không gán được phím PrtSc: {e}"


class _HotKeyBridge(QObject):
    triggered = pyqtSignal()


class WinHotKeyFilter(QAbstractNativeEventFilter):
    WM_HOTKEY = 0x0312
    MOD_ALT = 0x0001
    MOD_CONTROL = 0x0002
    MOD_NOREPEAT = 0x4000
    VK_SNAPSHOT = 0x2C

    def __init__(self, on_trigger):
        super().__init__()
        self.on_trigger = on_trigger
        self.registered_ids: list[int] = []
        self.active_labels: list[str] = []

        try:
            user32 = ctypes.windll.user32
            if user32.RegisterHotKey(None, 1, self.MOD_NOREPEAT, self.VK_SNAPSHOT):
                self.registered_ids.append(1)
                self.active_labels.append("PrtSc")
            if user32.RegisterHotKey(None, 2, self.MOD_CONTROL | self.MOD_ALT | self.MOD_NOREPEAT, ord("S")):
                self.registered_ids.append(2)
                self.active_labels.append("Ctrl+Alt+S")
        except Exception:
            pass

    def nativeEventFilter(self, event_type, message):
        if event_type in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
            try:
                import ctypes.wintypes

                msg = ctypes.wintypes.MSG.from_address(int(message))
                if msg.message == self.WM_HOTKEY and msg.wParam in self.registered_ids:
                    QTimer.singleShot(0, self.on_trigger)
                    return True, 0
            except Exception:
                pass
        return False, 0

    def unregister(self) -> None:
        try:
            user32 = ctypes.windll.user32
            for hid in self.registered_ids:
                user32.UnregisterHotKey(None, hid)
        except Exception:
            pass
        self.registered_ids.clear()


class PynputHotKeyManager:
    def __init__(self, on_trigger):
        self.bridge = _HotKeyBridge()
        self.bridge.triggered.connect(on_trigger)
        self.listener = None
        self.active_labels: list[str] = []

        try:
            from pynput import keyboard

            if sys.platform == "darwin":
                mapping = {
                    "<cmd>+<shift>+2": self._emit,
                    "<ctrl>+<alt>+s": self._emit,
                }
                labels = ["Cmd+Shift+2", "Ctrl+Alt+S"]
            else:
                mapping = {
                    "<print_screen>": self._emit,
                    "<ctrl>+<alt>+s": self._emit,
                }
                labels = ["PrtSc", "Ctrl+Alt+S"]

            self.listener = keyboard.GlobalHotKeys(mapping)
            self.listener.daemon = True
            self.listener.start()
            self.active_labels = labels
        except Exception:
            self.listener = None

    def _emit(self) -> None:
        self.bridge.triggered.emit()

    def stop(self) -> None:
        if self.listener is not None:
            try:
                self.listener.stop()
            except Exception:
                pass
            self.listener = None


class MausShotTrayApp(QObject):
    def __init__(self, app: QApplication):
        super().__init__()
        self.app = app
        self.overlay: MausShotOverlay | None = None
        self.capturing = False
        self.win_filter: WinHotKeyFilter | None = None
        self.pynput_mgr: PynputHotKeyManager | None = None

        self.tray = QSystemTrayIcon(build_app_icon(), app)
        self.tray.setToolTip(f"{APP_NAME} — Bấm để chụp màn hình")
        self.tray.activated.connect(self._on_tray_activated)

        self._setup_hotkeys()
        self._build_menu()
        self.tray.show()

        self.ipc_server = QLocalServer(self)
        QLocalServer.removeServer(IPC_SERVER_NAME)
        if self.ipc_server.listen(IPC_SERVER_NAME):
            self.ipc_server.newConnection.connect(self._on_ipc_connection)

        hotkey_text = " / ".join(self.active_labels) if self.active_labels else "Bấm icon ở khay hệ thống"
        self.tray.showMessage(
            APP_NAME,
            f"Đang chạy nền. Phím tắt: {hotkey_text}",
            QSystemTrayIcon.Information,
            3500,
        )

    def _setup_hotkeys(self) -> None:
        self.active_labels: list[str] = []
        if sys.platform == "win32":
            self.win_filter = WinHotKeyFilter(self.trigger_capture)
            self.app.installNativeEventFilter(self.win_filter)
            self.active_labels = list(self.win_filter.active_labels)
        else:
            self.pynput_mgr = PynputHotKeyManager(self.trigger_capture)
            self.active_labels = list(self.pynput_mgr.active_labels)

    def _build_menu(self) -> None:
        menu = QMenu()
        act_capture = QAction("Chụp màn hình ngay", menu)
        act_capture.triggered.connect(lambda: QTimer.singleShot(180, self.start_capture))
        menu.addAction(act_capture)

        hotkey_str = " / ".join(self.active_labels) if self.active_labels else "Chưa bật phím tắt"
        act_hk = QAction(f"Phím tắt: {hotkey_str}", menu)
        act_hk.setEnabled(False)
        menu.addAction(act_hk)

        menu.addSeparator()

        self.act_autostart = QAction("Tự khởi động cùng máy", menu)
        self.act_autostart.setCheckable(True)
        self.act_autostart.setChecked(is_autostart_enabled())
        self.act_autostart.triggered.connect(self._toggle_autostart)
        menu.addAction(self.act_autostart)

        if sys.platform.startswith("linux"):
            act_gnome = QAction("Gán phím PrtSc (GNOME)", menu)
            act_gnome.triggered.connect(self._bind_gnome_hotkey)
            menu.addAction(act_gnome)

        menu.addSeparator()
        act_quit = QAction("Thoát MausShot", menu)
        act_quit.triggered.connect(self.quit_tray)
        menu.addAction(act_quit)

        self.tray.setContextMenu(menu)

    def _toggle_autostart(self, checked: bool) -> None:
        ok, msg = set_autostart(checked)
        self.act_autostart.setChecked(is_autostart_enabled())
        notify(APP_NAME, msg)

    def _bind_gnome_hotkey(self) -> None:
        _ok, msg = setup_gnome_keybind()
        notify(APP_NAME, msg)

    def _on_tray_activated(self, reason) -> None:
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            QTimer.singleShot(40, self.start_capture)

    def _on_ipc_connection(self) -> None:
        while self.ipc_server.hasPendingConnections():
            sock = self.ipc_server.nextPendingConnection()
            if sock is None:
                continue
            if sock.waitForReadyRead(100):
                data = bytes(sock.readAll()).decode("utf-8", errors="ignore").strip()
                if "capture" in data:
                    QTimer.singleShot(20, self.trigger_capture)
            sock.disconnectFromServer()

    def trigger_capture(self) -> None:
        if self.capturing or self.overlay is not None:
            if self.overlay is not None:
                self.overlay._ensure_focus()
            return
        self.start_capture()

    def start_capture(self) -> None:
        if self.capturing or self.overlay is not None:
            return
        self.capturing = True
        full_pixmap, vgeom, monitors = capture_virtual_desktop(self.app)
        if full_pixmap.isNull():
            self.capturing = False
            notify(APP_NAME, "Không chụp được màn hình.")
            return
        self.overlay = MausShotOverlay(full_pixmap, vgeom, monitors, on_done=self._on_overlay_done)
        show_overlay_for_platform(self.overlay)

    def _on_overlay_done(self) -> None:
        self.overlay = None
        self.capturing = False

    def cleanup(self) -> None:
        if self.win_filter is not None:
            self.app.removeNativeEventFilter(self.win_filter)
            self.win_filter.unregister()
        if self.pynput_mgr is not None:
            self.pynput_mgr.stop()
        try:
            self.ipc_server.close()
            QLocalServer.removeServer(IPC_SERVER_NAME)
        except Exception:
            pass
        self.tray.hide()

    def quit_tray(self) -> None:
        if self.overlay is not None:
            self.overlay.hide()
            self.overlay = None
        self.cleanup()
        self.app.quit()


def run_capture_once() -> None:
    lock_file = acquire_single_instance_lock(LOCK_PATH)
    if lock_file is None:
        return

    app = QApplication(sys.argv)
    app.setWindowIcon(build_app_icon())

    full_pixmap, vgeom, monitors = capture_virtual_desktop(app)
    if full_pixmap.isNull():
        notify(APP_NAME, "Không chụp được màn hình.")
        lock_file.unlock()
        sys.exit(1)

    overlay = MausShotOverlay(full_pixmap, vgeom, monitors)

    def handle_signal(_signum, _frame) -> None:
        overlay.close_app()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)
    sig_pump = QTimer()
    sig_pump.timeout.connect(lambda: None)
    sig_pump.start(150)

    def handle_exception(exc_type, exc_value, exc_tb) -> None:
        try:
            overlay.hide()
        except Exception:
            pass
        notify(APP_NAME, f"Lỗi không mong muốn: {exc_value}")
        sys.__excepthook__(exc_type, exc_value, exc_tb)
        QApplication.quit()

    sys.excepthook = handle_exception

    show_overlay_for_platform(overlay)
    app.exec_()
    lock_file.unlock()


def run_tray_mode() -> None:
    lock_file = acquire_single_instance_lock(TRAY_LOCK_PATH)
    if lock_file is None:
        send_ipc_capture()
        return

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.setWindowIcon(build_app_icon())

    if not QSystemTrayIcon.isSystemTrayAvailable():
        lock_file.unlock()
        run_capture_once()
        return

    tray_app = MausShotTrayApp(app)

    def handle_signal(_signum, _frame) -> None:
        tray_app.quit_tray()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)
    sig_pump = QTimer()
    sig_pump.timeout.connect(lambda: None)
    sig_pump.start(200)

    def handle_exception(exc_type, exc_value, exc_tb) -> None:
        if tray_app.overlay is not None:
            try:
                tray_app.overlay.hide()
            except Exception:
                pass
            tray_app._on_overlay_done()
        notify(APP_NAME, f"Lỗi không mong muốn: {exc_value}")
        sys.__excepthook__(exc_type, exc_value, exc_tb)

    sys.excepthook = handle_exception

    app.exec_()
    tray_app.cleanup()
    lock_file.unlock()


def main() -> None:
    parser = argparse.ArgumentParser(description=APP_NAME)
    parser.add_argument("--serve-clipboard", metavar="PNG", help="Internal clipboard server")
    parser.add_argument("--pin", metavar="PNG", help="Show pinned floating screenshot")
    parser.add_argument("--upload", metavar="PNG", help="Upload screenshot and copy link")
    parser.add_argument("--tray", action="store_true", help="Run in background system tray with global hotkeys")
    parser.add_argument("--capture", action="store_true", help="Capture screen immediately")
    parser.add_argument("--setup-hotkey", action="store_true", help="Bind PrtSc key on GNOME desktop (Linux)")
    parser.add_argument("--autostart", choices=("on", "off"), help="Enable or disable login autostart")
    parser.add_argument("--version", action="store_true", help="Print MausShot version")
    args = parser.parse_args()

    if args.version:
        print(f"{APP_NAME} {APP_VERSION}")
        return

    if args.serve_clipboard:
        run_clipboard_server(args.serve_clipboard)
        return
    if args.pin:
        run_pin_window(args.pin)
        return
    if args.upload:
        run_upload(args.upload)
        return
    if args.setup_hotkey:
        ok, msg = setup_gnome_keybind()
        print(msg)
        sys.exit(0 if ok else 1)
    if args.autostart:
        ok, msg = set_autostart(args.autostart == "on")
        print(msg)
        sys.exit(0 if ok else 1)

    if args.capture:
        # If tray is already running, trigger it via IPC for instant capture
        if send_ipc_capture():
            return
        run_capture_once()
        return

    if args.tray:
        run_tray_mode()
        return

    # Default behavior:
    # - If a tray daemon is already running, trigger capture immediately.
    # - On Windows & macOS, launch into the background System Tray (Lightshot-style).
    # - On Linux, capture immediately (optimal for OS PrtSc keybinds).
    if send_ipc_capture():
        return

    if sys.platform in ("win32", "darwin"):
        run_tray_mode()
    else:
        run_capture_once()


if __name__ == "__main__":
    main()
