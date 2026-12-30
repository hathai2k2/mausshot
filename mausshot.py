#!/usr/bin/env python3
"""MausShot - Lightweight Lightshot-style screenshot & annotation tool (Linux / Windows / macOS)."""

from __future__ import annotations

import argparse
import ctypes
import datetime
import getpass
import hashlib
import json
import math
import mimetypes
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
import uuid
import zipfile

# Early self-contained dispatch for Wayland ScreenCast Portal helper so it can run
# under system /usr/bin/python3 (which has python3-gi/GStreamer) even when MausShot
# itself runs inside a .venv without gi (or system python3 lacks PyQt5).
SCREENCAST_TOKEN_PATH = os.path.expanduser("~/.config/mausshot/screencast_token")


def _read_screencast_token() -> str:
    try:
        if os.path.exists(SCREENCAST_TOKEN_PATH):
            with open(SCREENCAST_TOKEN_PATH, "r", encoding="utf-8") as f:
                return f.read().strip()
    except OSError:
        pass
    return ""


def _save_screencast_token(token: str) -> None:
    if not token:
        return
    try:
        os.makedirs(os.path.dirname(SCREENCAST_TOKEN_PATH), exist_ok=True)
        with open(SCREENCAST_TOKEN_PATH, "w", encoding="utf-8") as f:
            f.write(token.strip())
        os.chmod(SCREENCAST_TOKEN_PATH, 0o600)
    except OSError:
        pass


def _clear_screencast_token() -> None:
    try:
        if os.path.exists(SCREENCAST_TOKEN_PATH):
            os.remove(SCREENCAST_TOKEN_PATH)
    except OSError:
        pass


def run_wayland_portal_recorder(
    x: int,
    y: int,
    w: int,
    h: int,
    fps: int,
    screen_w: int = 0,
    screen_h: int = 0,
) -> None:
    """Subprocess helper: captures a Wayland region via ScreenCast Portal + PipeWire + GStreamer.

    Communicates with the parent process using newline-delimited JSON on stdin/stdout:
      - Ready handshake: {"event": "portal_ready", "node_id": N, "stream_w": W, "stream_h": H, ...}
      - Commands on stdin:
          {"cmd": "start", "out": "<path.mkv>", "audio_source": "<pulse_src_or_empty>"}
          {"cmd": "stop"}
          {"cmd": "quit"}
    """
    import json

    def emit(obj: dict) -> None:
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
        sys.stdout.flush()

    try:
        import gi

        gi.require_version("Gst", "1.0")
        from gi.repository import Gio, GLib, Gst
    except Exception as e:
        emit({"event": "error", "msg": f"Thiếu PyGObject/GStreamer ({e}). Cài: sudo apt install -y python3-gi gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0 gstreamer1.0-pipewire gstreamer1.0-plugins-good"})
        return

    Gst.init(None)
    if Gst.ElementFactory.find("pipewiresrc") is None:
        emit({"event": "error", "msg": "Thiếu plugin GStreamer pipewiresrc. Cài: sudo apt install -y gstreamer1.0-pipewire"})
        return
    if Gst.ElementFactory.find("matroskamux") is None:
        emit({"event": "error", "msg": "Thiếu plugin GStreamer matroskamux. Cài: sudo apt install -y gstreamer1.0-plugins-good"})
        return

    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    sender = bus.get_unique_name().lstrip(":").replace(".", "_")
    portal_dest = "org.freedesktop.portal.Desktop"
    portal_path = "/org/freedesktop/portal/desktop"
    iface = "org.freedesktop.portal.ScreenCast"

    try:
        ver_var = bus.call_sync(
            portal_dest,
            portal_path,
            "org.freedesktop.DBus.Properties",
            "Get",
            GLib.Variant("(ss)", (iface, "version")),
            GLib.VariantType("(v)"),
            Gio.DBusCallFlags.NONE,
            3000,
            None,
        )
        portal_version = int(ver_var.unpack()[0])
    except Exception:
        portal_version = 1

    def portal_request(method: str, args_variant: GLib.Variant, token: str, timeout_s: int = 90) -> tuple[int, dict]:
        req_path = f"/org/freedesktop/portal/desktop/request/{sender}/{token}"
        loop = GLib.MainLoop()
        result: dict = {"code": -1, "data": {}}
        subs: list[int] = []

        def on_response(_conn, _sender, _path, _iface, _signal, params) -> None:
            try:
                code, data = params.unpack()
                result["code"] = int(code)
                result["data"] = dict(data) if isinstance(data, dict) else {}
            except Exception:
                result["code"] = 2
            loop.quit()

        subs.append(
            bus.signal_subscribe(
                portal_dest,
                "org.freedesktop.portal.Request",
                "Response",
                req_path,
                None,
                Gio.DBusSignalFlags.NONE,
                on_response,
            )
        )
        try:
            reply = bus.call_sync(
                portal_dest,
                portal_path,
                iface,
                method,
                args_variant,
                GLib.VariantType("(o)"),
                Gio.DBusCallFlags.NONE,
                10000,
                None,
            )
            actual_path = reply.unpack()[0]
            if actual_path and actual_path != req_path:
                subs.append(
                    bus.signal_subscribe(
                        portal_dest,
                        "org.freedesktop.portal.Request",
                        "Response",
                        actual_path,
                        None,
                        Gio.DBusSignalFlags.NONE,
                        on_response,
                    )
                )
        except Exception as e:
            for sid in subs:
                bus.signal_unsubscribe(sid)
            return 2, {"_error": str(e)}

        timed_out = {"v": False}

        def on_timeout() -> bool:
            timed_out["v"] = True
            loop.quit()
            return False

        tid = GLib.timeout_add_seconds(timeout_s, on_timeout)
        loop.run()
        GLib.source_remove(tid)
        for sid in subs:
            bus.signal_unsubscribe(sid)
        if timed_out["v"]:
            return 2, {"_error": "Hết thời gian chờ chọn màn hình Wayland."}
        return result["code"], result["data"]

    def open_portal_session(use_restore_token: bool) -> tuple[bool, str, dict]:
        tok1 = f"ms_c_{uuid.uuid4().hex[:10]}"
        ses_tok = f"ms_s_{uuid.uuid4().hex[:10]}"
        code, data = portal_request(
            "CreateSession",
            GLib.Variant(
                "(a{sv})",
                ({
                    "handle_token": GLib.Variant("s", tok1),
                    "session_handle_token": GLib.Variant("s", ses_tok),
                },),
            ),
            tok1,
            timeout_s=20,
        )
        if code != 0 or not data.get("session_handle"):
            return False, data.get("_error") or f"CreateSession lỗi (code={code})", {}
        session_handle = str(data["session_handle"])

        sel_opts: dict = {
            "handle_token": GLib.Variant("s", (tok2 := f"ms_sel_{uuid.uuid4().hex[:10]}")),
            "types": GLib.Variant("u", 1 | 2),  # MONITOR | WINDOW
            "multiple": GLib.Variant("b", False),
            "cursor_mode": GLib.Variant("u", 2),  # Embedded cursor
        }
        if portal_version >= 4:
            sel_opts["persist_mode"] = GLib.Variant("u", 2)  # Persistent across runs
            if use_restore_token:
                saved = _read_screencast_token()
                if saved:
                    sel_opts["restore_token"] = GLib.Variant("s", saved)

        code, data = portal_request(
            "SelectSources",
            GLib.Variant("(oa{sv})", (session_handle, sel_opts)),
            tok2,
            timeout_s=20,
        )
        if code != 0:
            sel_opts.pop("cursor_mode", None)
            tok2b = f"ms_sel_{uuid.uuid4().hex[:10]}"
            sel_opts["handle_token"] = GLib.Variant("s", tok2b)
            code, data = portal_request(
                "SelectSources",
                GLib.Variant("(oa{sv})", (session_handle, sel_opts)),
                tok2b,
                timeout_s=20,
            )
            if code != 0:
                try:
                    bus.call_sync(portal_dest, session_handle, "org.freedesktop.portal.Session", "Close", None, None, Gio.DBusCallFlags.NONE, 2000, None)
                except Exception:
                    pass
                return False, data.get("_error") or f"SelectSources lỗi (code={code})", {}

        tok3 = f"ms_st_{uuid.uuid4().hex[:10]}"
        code, data = portal_request(
            "Start",
            GLib.Variant("(osa{sv})", (session_handle, "", {"handle_token": GLib.Variant("s", tok3)})),
            tok3,
            timeout_s=120,
        )
        if code == 1:
            try:
                bus.call_sync(portal_dest, session_handle, "org.freedesktop.portal.Session", "Close", None, None, Gio.DBusCallFlags.NONE, 2000, None)
            except Exception:
                pass
            return False, "CANCELLED", {}
        if code != 0 or not data.get("streams"):
            try:
                bus.call_sync(portal_dest, session_handle, "org.freedesktop.portal.Session", "Close", None, None, Gio.DBusCallFlags.NONE, 2000, None)
            except Exception:
                pass
            return False, data.get("_error") or f"Start lỗi (code={code})", {}

        new_tok = data.get("restore_token")
        if new_tok:
            _save_screencast_token(str(new_tok))
        data["_session_handle"] = session_handle
        return True, "", data

    had_token = bool(_read_screencast_token())
    ok, err, start_data = open_portal_session(use_restore_token=True)
    if not ok and err != "CANCELLED" and had_token:
        _clear_screencast_token()
        ok, err, start_data = open_portal_session(use_restore_token=False)
    if not ok:
        emit({"event": "error", "msg": "Đã hủy chọn màn hình Wayland." if err == "CANCELLED" else err})
        return

    session_handle = str(start_data["_session_handle"])
    streams = list(start_data["streams"])
    node_id, props = streams[0]
    node_id = int(node_id)
    props = dict(props) if isinstance(props, dict) else {}

    try:
        pw_res, fd_list = bus.call_with_unix_fd_list_sync(
            portal_dest,
            portal_path,
            iface,
            "OpenPipeWireRemote",
            GLib.Variant("(oa{sv})", (session_handle, {})),
            GLib.VariantType("(h)"),
            Gio.DBusCallFlags.NONE,
            5000,
            None,
            None,
        )
        fd_idx = int(pw_res.unpack()[0])
        pw_fd = fd_list.get(fd_idx)
    except Exception as e:
        emit({"event": "error", "msg": f"OpenPipeWireRemote lỗi: {e}"})
        try:
            bus.call_sync(portal_dest, session_handle, "org.freedesktop.portal.Session", "Close", None, None, Gio.DBusCallFlags.NONE, 2000, None)
        except Exception:
            pass
        return

    src_type = int(props.get("source_type", 1))
    pos = props.get("position", (0, 0))
    sz = props.get("size", (0, 0))
    stream_x = int(pos[0]) if isinstance(pos, (tuple, list)) and len(pos) >= 2 else 0
    stream_y = int(pos[1]) if isinstance(pos, (tuple, list)) and len(pos) >= 2 else 0
    stream_w = int(sz[0]) if isinstance(sz, (tuple, list)) and len(sz) >= 2 else 0
    stream_h = int(sz[1]) if isinstance(sz, (tuple, list)) and len(sz) >= 2 else 0

    def recompute_crop(nx: int, ny: int, nw: int, nh: int) -> tuple[int, int, int, int]:
        if src_type != 1 or stream_w <= 0 or stream_h <= 0:
            return (0, 0, 0, 0)
        sx = stream_w / float(screen_w) if screen_w > 0 and abs(stream_w - screen_w) > 2 else 1.0
        sy = stream_h / float(screen_h) if screen_h > 0 and abs(stream_h - screen_h) > 2 else 1.0
        rel_x = nx - stream_x if sx == 1.0 else nx
        rel_y = ny - stream_y if sy == 1.0 else ny
        left = max(0, int(round(rel_x * sx)))
        top = max(0, int(round(rel_y * sy)))
        crop_w = max(2, int(round(nw * sx)))
        crop_h = max(2, int(round(nh * sy)))
        if left >= stream_w - 2 or top >= stream_h - 2:
            return (0, 0, 0, 0)
        right = max(0, stream_w - (left + crop_w))
        bottom = max(0, stream_h - (top + crop_h))
        out_w = stream_w - left - right
        out_h = stream_h - top - bottom
        if out_w % 2 == 1:
            if right > 0:
                right -= 1
            else:
                left += 1
        if out_h % 2 == 1:
            if bottom > 0:
                bottom -= 1
            else:
                top += 1
        if left + right >= stream_w - 2 or top + bottom >= stream_h - 2:
            return (0, 0, 0, 0)
        return (left, top, right, bottom)

    crop_l, crop_t, crop_r, crop_b = recompute_crop(x, y, w, h)

    def build_gst_pipeline(out_path: str, audio_source: str) -> tuple[Gst.Pipeline | None, str]:
        if Gst.ElementFactory.find("vp8enc") is not None:
            venc = (
                "vp8enc deadline=1 cpu-used=8 threads=4 target-bitrate=3500000 "
                f"keyframe-max-dist={max(15, fps)} end-usage=vbr"
            )
        elif Gst.ElementFactory.find("x264enc") is not None:
            venc = f"x264enc tune=zerolatency speed-preset=ultrafast key-int-max={max(15, fps)}"
        elif Gst.ElementFactory.find("openh264enc") is not None:
            venc = "openh264enc bitrate=3500000"
        else:
            return None, "Không tìm thấy bộ mã hóa video GStreamer (vp8enc/x264enc/openh264enc)."

        crop_part = ""
        if any((crop_l, crop_t, crop_r, crop_b)) and Gst.ElementFactory.find("videocrop") is not None:
            crop_part = (
                f" ! videocrop left={crop_l} top={crop_t} right={crop_r} bottom={crop_b}"
            )

        safe_out = out_path.replace("\\", "\\\\").replace('"', '\\"')
        parts = [
            f"pipewiresrc fd={pw_fd} path={node_id} do-timestamp=true keepalive-time=1000",
            " ! queue max-size-buffers=0 max-size-time=0 max-size-bytes=0",
            crop_part,
            " ! videoconvert",
            f" ! videorate ! video/x-raw,framerate={max(1, fps)}/1,format=I420",
            f" ! {venc}",
            " ! queue",
            f' ! matroskamux name=mux ! filesink location="{safe_out}"',
        ]

        if audio_source:
            aenc = ""
            if Gst.ElementFactory.find("opusenc") is not None:
                aenc = "opusenc bitrate=128000"
            elif Gst.ElementFactory.find("vorbisenc") is not None:
                aenc = "vorbisenc"
            if aenc and Gst.ElementFactory.find("pulsesrc") is not None:
                if audio_source == "__ANULL__":
                    asrc = "audiotestsrc is-live=true wave=silence"
                else:
                    safe_src = audio_source.replace("\\", "\\\\").replace('"', '\\"')
                    asrc = f'pulsesrc device="{safe_src}"'
                parts.append(
                    f" {asrc} ! audioconvert ! audioresample ! {aenc} ! queue ! mux."
                )

        desc = "".join(parts)
        try:
            pipe = Gst.parse_launch(desc)
            return pipe, ""
        except Exception as e:
            return None, f"Lỗi tạo GStreamer pipeline: {e}"

    emit({
        "event": "portal_ready",
        "node_id": node_id,
        "src_type": src_type,
        "stream_w": stream_w,
        "stream_h": stream_h,
        "crop": [crop_l, crop_t, crop_r, crop_b],
    })

    current_pipe = None
    current_out = ""

    def stop_current_pipe() -> tuple[str, int]:
        nonlocal current_pipe, current_out
        pipe = current_pipe
        out_file = current_out
        current_pipe = None
        current_out = ""
        if pipe is not None:
            try:
                pipe.send_event(Gst.Event.new_eos())
                gst_bus = pipe.get_bus()
                if gst_bus is not None:
                    deadline = time.monotonic() + 5.0
                    while time.monotonic() < deadline:
                        msg = gst_bus.timed_pop_filtered(
                            200 * Gst.MSECOND,
                            Gst.MessageType.EOS | Gst.MessageType.ERROR,
                        )
                        if msg is not None:
                            break
            except Exception:
                pass
            try:
                pipe.set_state(Gst.State.NULL)
            except Exception:
                pass
        size = os.path.getsize(out_file) if out_file and os.path.exists(out_file) else 0
        return out_file, size

    try:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except Exception:
                continue
            cmd = req.get("cmd", "")
            if cmd == "start":
                if current_pipe is not None:
                    stop_current_pipe()
                out_path = str(req.get("out", ""))
                audio_source = str(req.get("audio_source", ""))
                pipe, err_msg = build_gst_pipeline(out_path, audio_source)
                if pipe is None:
                    emit({"event": "error", "msg": err_msg})
                    continue
                ret = pipe.set_state(Gst.State.PLAYING)
                if ret == Gst.StateChangeReturn.FAILURE:
                    pipe.set_state(Gst.State.NULL)
                    emit({"event": "error", "msg": "Không khởi động được GStreamer PLAYING."})
                    continue
                current_pipe = pipe
                current_out = out_path
                emit({"event": "started", "out": out_path})
            elif cmd == "set_region":
                nx = int(req.get("x", x))
                ny = int(req.get("y", y))
                nw = int(req.get("w", w))
                nh = int(req.get("h", h))
                crop_l, crop_t, crop_r, crop_b = recompute_crop(nx, ny, nw, nh)
                emit({"event": "region_updated", "crop": [crop_l, crop_t, crop_r, crop_b]})
            elif cmd == "stop":
                out_file, size = stop_current_pipe()
                emit({"event": "stopped", "path": out_file, "size": size})
            elif cmd == "quit":
                stop_current_pipe()
                break
    finally:
        if current_pipe is not None:
            stop_current_pipe()
        try:
            os.close(pw_fd)
        except OSError:
            pass
        try:
            bus.call_sync(
                portal_dest,
                session_handle,
                "org.freedesktop.portal.Session",
                "Close",
                None,
                None,
                Gio.DBusCallFlags.NONE,
                2000,
                None,
            )
        except Exception:
            pass
        emit({"event": "bye"})


if __name__ == "__main__" and "--wayland-portal-recorder" in sys.argv:
    _idx = sys.argv.index("--wayland-portal-recorder")
    _vals = [int(v) for v in sys.argv[_idx + 1 : _idx + 8]]
    run_wayland_portal_recorder(
        _vals[0],
        _vals[1],
        _vals[2],
        _vals[3],
        _vals[4],
        _vals[5] if len(_vals) > 5 else 0,
        _vals[6] if len(_vals) > 6 else 0,
    )
    sys.exit(0)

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
    QRegion,
)
from PyQt5.QtNetwork import QLocalServer, QLocalSocket
from PyQt5.QtWidgets import (
    QAction,
    QApplication,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

APP_NAME = "MausShot"
APP_VERSION = "1.6.1"
GITHUB_REPO = os.environ.get("MAUSSHOT_UPDATE_REPO", "hathai2k2/mausshot")
UPDATE_API_URL = os.environ.get(
    "MAUSSHOT_UPDATE_API_URL",
    f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest",
)
UPDATE_CHECK_INTERVAL_SEC = max(60, int(os.environ.get("MAUSSHOT_UPDATE_INTERVAL_SEC", str(6 * 3600))))
_USER_TAG = re.sub(r"[^A-Za-z0-9_]", "_", getpass.getuser() or "user")
LOCK_PATH = os.path.join(tempfile.gettempdir(), f"mausshot_instance_{_USER_TAG}.lock")
TRAY_LOCK_PATH = os.path.join(tempfile.gettempdir(), f"mausshot_tray_{_USER_TAG}.lock")
REC_LOCK_PATH = os.path.join(tempfile.gettempdir(), f"mausshot_rec_{_USER_TAG}.lock")
IPC_SERVER_NAME = f"mausshot_ipc_{_USER_TAG}"
SAVE_DIR = os.path.expanduser("~/Pictures/Screenshots")
SAVE_VIDEO_DIR = os.path.expanduser("~/Videos/MausShot")
RESOURCE_DIR = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
ICON_PATH = os.path.join(RESOURCE_DIR, "mausshot.svg")

RECORD_FPS_OPTIONS = [15, 30, 60]
RECORD_AUDIO_LABELS = {
    "none": "Tắt âm",
    "system": "Hệ thống",
    "mic": "Mic",
}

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
        if is_xcb_platform():
            overlay.setGeometry(overlay.vgeom)
            overlay.show()
        else:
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
    if sys.platform.startswith("linux"):
        # Prefer the top-level wrapper (/usr/bin/mausshot or ~/.local/bin/mausshot)
        # when available so newly installed user-runtime updates take effect immediately.
        wrapper = shutil.which("mausshot")
        if wrapper and os.path.exists(wrapper):
            return [wrapper, *extra_args]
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


def apply_x11_fullscreen_all_monitors(widget: QWidget, pre_map: bool = False) -> None:
    """Ask the X11 window manager to fullscreen across all monitors without grabbing input.

    When pre_map=True, sets _NET_WM_FULLSCREEN_MONITORS via XChangeProperty before the
    window is mapped so Mutter/KWin/XFWM span all monitors on Frame 1 with zero jump/flicker.
    """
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
        xlib.XChangeProperty.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_int,
        ]
        xlib.XChangeProperty.restype = ctypes.c_int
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
        mon_indices: list[int] | None = None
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
                mon_indices = [top_idx, bot_idx, left_idx, right_idx]
            if screens:
                xin.XFree(screens)
        except Exception:
            pass

        if mon_indices is not None:
            fs_mon_atom = xlib.XInternAtom(dpy_ptr, b"_NET_WM_FULLSCREEN_MONITORS", 0)
            if fs_mon_atom:
                arr = (ctypes.c_long * 4)(*mon_indices)
                # XA_CARDINAL = 6, format = 32, PropModeReplace = 0
                xlib.XChangeProperty(dpy_ptr, win_id, fs_mon_atom, 6, 32, 0, arr, 4)
            if not pre_map:
                send_root_msg(b"_NET_WM_FULLSCREEN_MONITORS", [*mon_indices, 1])

        if pre_map:
            wm_state_atom = xlib.XInternAtom(dpy_ptr, b"_NET_WM_STATE", 0)
            fs_atom = xlib.XInternAtom(dpy_ptr, b"_NET_WM_STATE_FULLSCREEN", 0)
            above_atom = xlib.XInternAtom(dpy_ptr, b"_NET_WM_STATE_ABOVE", 0)
            skip_tb = xlib.XInternAtom(dpy_ptr, b"_NET_WM_STATE_SKIP_TASKBAR", 0)
            skip_pg = xlib.XInternAtom(dpy_ptr, b"_NET_WM_STATE_SKIP_PAGER", 0)
            if wm_state_atom:
                atoms = [a for a in (fs_atom, above_atom, skip_tb, skip_pg) if a]
                if atoms:
                    arr_a = (ctypes.c_ulong * len(atoms))(*atoms)
                    # XA_ATOM = 4, format = 32, PropModeReplace = 0
                    xlib.XChangeProperty(dpy_ptr, win_id, wm_state_atom, 4, 32, 0, arr_a, len(atoms))
        else:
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
    elif icon_id == "record":
        painter.setPen(QPen(QColor(248, 113, 113), 1.6))
        painter.setBrush(Qt.NoBrush)
        painter.drawEllipse(QPointF(cx, cy), 6.2, 6.2)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(239, 68, 68))
        painter.drawEllipse(QPointF(cx, cy), 3.6, 3.6)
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
    def __init__(
        self,
        full_pixmap: QPixmap,
        vgeom: QRect,
        monitors: list[QRect],
        on_done=None,
        record_mode: bool = False,
    ):
        super().__init__()
        self.full_pixmap = full_pixmap
        self.vgeom = vgeom
        self.monitors = monitors  # Relative to overlay (0, 0)
        self.on_done = on_done
        self.record_mode = record_mode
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
        self.pending_update: dict | None = get_cached_pending_update(ignore_dismissed=False)
        self.update_btn_rect: QRectF | None = None
        self.update_close_rect: QRectF | None = None
        self.update_hover: str | None = None
        self._x11_fs_applied: bool = False
        maybe_spawn_bg_update_check()

        flags = Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
        if is_xcb_platform():
            flags |= Qt.X11BypassWindowManagerHint
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WA_DeleteOnClose, False)
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)
        self.setAttribute(Qt.WA_NoSystemBackground, True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMouseTracking(True)
        self.setGeometry(vgeom)
        self.setCursor(Qt.CrossCursor)

    def _ensure_focus(self) -> None:
        if self.isVisible():
            if is_xcb_platform() and self.geometry() != self.vgeom:
                self.setGeometry(self.vgeom)
            app_inst = QApplication.instance()
            if app_inst is None or not app_inst.platformName().startswith("wayland"):
                self.activateWindow()
            self.raise_()
            if self.text_editor is None:
                self.setFocus()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._ensure_focus()
        QTimer.singleShot(40, self._ensure_focus)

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

        if self.record_mode:
            v_tools = []
            h_actions = [
                ("record", "record", "Quay video vùng chọn (Enter)"),
                ("fullscreen", "rect", "Chọn toàn màn hình (Ctrl+A)"),
                ("close", "close", "Hủy (Esc)"),
            ]
        else:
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
                ("record", "record", "Quay video vùng chọn (Ctrl+R)"),
                ("upload", "upload", "Upload & copy link (Ctrl+U)"),
                ("pin", "pin", "Ghim ảnh lên màn hình (Ctrl+P)"),
                ("save_as", "save_as", "Lưu thành... (Ctrl+Shift+S)"),
                ("save", "save", "Lưu nhanh (Ctrl+S)"),
                ("copy", "copy", "Copy vào Clipboard (Ctrl+C / Enter)"),
                ("close", "close", "Hủy (Esc)"),
            ]

        vw = BTN_SIZE + TB_PAD * 2
        vh = (len(v_tools) * BTN_SIZE + (len(v_tools) - 1) * TB_GAP + TB_PAD * 2) if v_tools else 0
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

        if self.show_palette and v_tools:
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

        return (QRectF(vx, vy, vw, vh) if v_tools else None), QRectF(hx, hy, hw, hh)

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
        if self.update_hover is not None or self.hover_btn or self.hit_palette(pt):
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
        ox = self.vgeom.x() - self.x()
        oy = self.vgeom.y() - self.y()
        painter.drawPixmap(ox, oy, self.full_pixmap)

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

            border_col = QColor(239, 68, 68, 245) if self.record_mode else QColor(168, 85, 247, 245)
            dash_pen = QPen(border_col, 1.2, Qt.DashLine)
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
            hint = (
                "Kéo chọn vùng để quay video  ·  Ctrl+A chọn màn  ·  Esc hủy"
                if self.record_mode
                else "Kéo để chọn vùng  ·  Ctrl+A chọn màn  ·  Ctrl+R quay video  ·  Esc hủy"
            )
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

        self._draw_update_banner(painter)

    def _draw_update_banner(self, painter: QPainter) -> None:
        self.update_btn_rect = None
        self.update_close_rect = None
        if not self.pending_update or self.drag_mode is not None:
            return
        new_ver = self.pending_update.get("latest_version", "")
        if not new_ver:
            return

        anchor_pt = self.sel.center() if (self.has_selection and self.sel) else self.mouse_pos
        mon = self.monitor_for_point(anchor_pt)

        lbl_font = QFont("Sans Serif", 9, QFont.Bold)
        btn_font = QFont("Sans Serif", 9, QFont.Bold)
        fm_lbl = QFontMetrics(lbl_font)
        fm_btn = QFontMetrics(btn_font)

        msg_text = f"Đã có MausShot v{new_ver}"
        cta_text = "⬆ Cập nhật ngay"
        msg_w = fm_lbl.horizontalAdvance(msg_text)
        cta_w = fm_btn.horizontalAdvance(cta_text) + 20
        close_w = 24
        pill_h = max(fm_lbl.height(), fm_btn.height()) + 16
        pill_w = 14 + 10 + msg_w + 12 + cta_w + 6 + close_w + 10

        px = clamp(mon.x() + (mon.width() - pill_w) / 2.0, mon.x() + 8, mon.x() + mon.width() - pill_w - 8)
        py = float(mon.y() + 14)
        pill_rect = QRectF(px, py, pill_w, pill_h)
        if self.has_selection and self.sel and self.sel.adjusted(-10, -10, 10, 10).intersects(pill_rect):
            alt_py = float(mon.y() + mon.height() - pill_h - 16)
            alt_rect = QRectF(px, alt_py, pill_w, pill_h)
            if not self.sel.adjusted(-10, -10, 10, 10).intersects(alt_rect):
                py = alt_py
                pill_rect = alt_rect

        painter.save()
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setPen(QPen(QColor(168, 85, 247, 195), 1.3))
        painter.setBrush(QColor(22, 22, 30, 244))
        painter.drawRoundedRect(pill_rect, 10, 10)

        # Green indicator dot
        dot_y = py + pill_h / 2.0
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(74, 222, 128))
        painter.drawEllipse(QPointF(px + 15, dot_y), 4.0, 4.0)

        # Version label
        painter.setFont(lbl_font)
        painter.setPen(QColor(246, 246, 252))
        text_rect = QRectF(px + 25, py, msg_w + 2, pill_h)
        painter.drawText(text_rect, Qt.AlignVCenter | Qt.AlignLeft, msg_text)

        # Primary 1-click update button
        btn_h = pill_h - 10
        btn_x = text_rect.right() + 10
        btn_y = py + 5
        btn_rect = QRectF(btn_x, btn_y, cta_w, btn_h)
        self.update_btn_rect = btn_rect
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(147, 51, 234) if self.update_hover == "install" else QColor(124, 58, 237))
        painter.drawRoundedRect(btn_rect, 6, 6)
        painter.setFont(btn_font)
        painter.setPen(QColor(255, 255, 255))
        painter.drawText(btn_rect, Qt.AlignCenter, cta_text)

        # Dismiss button
        cls_rect = QRectF(btn_rect.right() + 6, btn_y, close_w, btn_h)
        self.update_close_rect = cls_rect
        if self.update_hover == "dismiss":
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(255, 255, 255, 36))
            painter.drawRoundedRect(cls_rect, 6, 6)
        painter.setPen(QColor(210, 210, 225) if self.update_hover == "dismiss" else QColor(160, 160, 178))
        painter.drawText(cls_rect, Qt.AlignCenter, "✕")
        painter.restore()

    def action_open_updater(self) -> None:
        spawn_detached(self_command("--update-gui", "--auto-install"))
        self.close_app()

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
        if event.button() != Qt.LeftButton:
            return
        pt = QPointF(event.pos())
        if self.pending_update and self.drag_mode is None:
            if self.update_btn_rect is not None and self.update_btn_rect.contains(pt):
                self.action_open_updater()
                return
            if self.update_close_rect is not None and self.update_close_rect.contains(pt):
                dismiss_cached_update(str(self.pending_update.get("latest_version", "")))
                self.pending_update = None
                self.update_btn_rect = None
                self.update_close_rect = None
                self.update_hover = None
                self.update_cursor()
                self.update()
                return
        if self.has_selection and self.sel and self.active_tool is None and self.sel.contains(pt) and not self.hit_button(pt):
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

        if self.pending_update and self.drag_mode is None:
            if self.update_btn_rect is not None and self.update_btn_rect.contains(pt):
                self.action_open_updater()
                return
            if self.update_close_rect is not None and self.update_close_rect.contains(pt):
                dismiss_cached_update(str(self.pending_update.get("latest_version", "")))
                self.pending_update = None
                self.update_btn_rect = None
                self.update_close_rect = None
                self.update_hover = None
                self.update_cursor()
                self.update()
                return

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
        old_upd_hover = self.update_hover
        self.update_hover = None
        if self.pending_update and self.drag_mode is None:
            if self.update_btn_rect is not None and self.update_btn_rect.contains(pt):
                self.update_hover = "install"
            elif self.update_close_rect is not None and self.update_close_rect.contains(pt):
                self.update_hover = "dismiss"
        self.hover_btn = self.hit_button(pt) if (self.has_selection and self.update_hover is None) else None
        self.update_cursor()
        if (
            old_upd_hover != self.update_hover
            or (old_hover is None) != (self.hover_btn is None)
            or (old_hover and self.hover_btn and old_hover["id"] != self.hover_btn["id"])
            or not self.has_selection
        ):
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
        elif tid == "fullscreen":
            mon = self.monitor_for_point(self.mouse_pos)
            self.sel = QRectF(mon)
            self.has_selection = True
            self.update()
        elif tid == "record":
            self.action_record()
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

        if ctrl and key == Qt.Key_R:
            if self.has_selection:
                self.action_record()
            else:
                self.record_mode = not self.record_mode
                self.update()
            return

        if key in (Qt.Key_Return, Qt.Key_Enter) and self.has_selection and self.text_editor is None:
            if self.record_mode:
                self.action_record()
            else:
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

    def action_record(self) -> None:
        try:
            self.commit_inline_text()
            rect = self.normalized_sel_rect()
            if not rect:
                return
            if not shutil.which("ffmpeg"):
                self.hide_overlay()
                notify(APP_NAME, "Chưa cài ffmpeg. Cài nhanh: sudo apt install -y ffmpeg")
                self._finish_session()
                return
            gx = self.vgeom.x() + rect.x()
            gy = self.vgeom.y() + rect.y()
            gw = max(2, rect.width() - (rect.width() % 2))
            gh = max(2, rect.height() - (rect.height() % 2))
            self.hide_overlay()
            spawn_detached(
                self_command("--record-region", str(gx), str(gy), str(gw), str(gh))
            )
        except Exception as e:
            self.hide_overlay()
            notify(APP_NAME, f"Lỗi mở quay video: {e}")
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


def copy_text_linux(text: str) -> None:
    if is_wayland() and shutil.which("wl-copy"):
        try:
            proc = subprocess.Popen(
                ["wl-copy"],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            if proc.stdin is not None:
                proc.stdin.write(text.encode("utf-8"))
                proc.stdin.close()
            proc.wait(timeout=2)
            return
        except Exception:
            pass
    spawn_detached(self_command("--serve-text", text))


def open_path_with_default(path: str) -> None:
    try:
        if sys.platform == "win32":
            os.startfile(path)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            subprocess.Popen(["xdg-open", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        notify(APP_NAME, f"Không mở được {path}: {e}")


def find_ffmpeg() -> str | None:
    """Return a working ffmpeg binary, preferring /usr/bin/ffmpeg if PATH copy lacks x11grab/libx264."""
    candidates: list[str] = []
    on_path = shutil.which("ffmpeg")
    if on_path:
        candidates.append(on_path)
    if sys.platform.startswith("linux") and os.path.exists("/usr/bin/ffmpeg"):
        if "/usr/bin/ffmpeg" not in candidates:
            candidates.append("/usr/bin/ffmpeg")
    if not candidates:
        return None
    if not sys.platform.startswith("linux") or len(candidates) == 1:
        return candidates[0]
    for cand in candidates:
        try:
            devs = subprocess.run(
                [cand, "-hide_banner", "-devices"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=2.0,
            ).stdout
            encs = subprocess.run(
                [cand, "-hide_banner", "-encoders"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=2.0,
            ).stdout
            if "x11grab" in devs and "libx264" in encs:
                return cand
        except Exception:
            continue
    return candidates[0]


def find_gi_python() -> str | None:
    """Return a Python interpreter that can import gi + Gst 1.0 (system python3 preferred)."""
    if not sys.platform.startswith("linux"):
        return None
    check_code = (
        "import gi; gi.require_version('Gst', '1.0'); "
        "from gi.repository import Gst, Gio, GLib; print('OK')"
    )
    candidates: list[str] = []
    if not getattr(sys, "frozen", False):
        candidates.append(sys.executable)
    for p in ("/usr/bin/python3", shutil.which("python3") or ""):
        if p and os.path.exists(p) and p not in candidates:
            candidates.append(p)
    for py in candidates:
        try:
            res = subprocess.run(
                [py, "-c", check_code],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=3.0,
            )
            if res.returncode == 0 and "OK" in res.stdout:
                return py
        except Exception:
            continue
    return None


def is_gnome_wayland() -> bool:
    if not is_wayland():
        return False
    desktop = os.environ.get("XDG_CURRENT_DESKTOP", "").upper()
    return "GNOME" in desktop or "UBUNTU" in desktop


def detect_pulse_audio_sources() -> dict[str, str]:
    """Return available PulseAudio/PipeWire sources keyed by 'system' and 'mic'."""
    result: dict[str, str] = {}
    ffmpeg_bin = find_ffmpeg()
    if not sys.platform.startswith("linux") or not ffmpeg_bin:
        return result
    try:
        proc = subprocess.run(
            [ffmpeg_bin, "-hide_banner", "-sources", "pulse"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=2.5,
        )
        in_section = False
        sys_default = ""
        sys_fallback = ""
        mic_default = ""
        mic_fallback = ""
        for raw in proc.stdout.splitlines():
            line = raw.strip()
            if not line:
                continue
            if line.lower().startswith("auto-detected sources"):
                in_section = True
                continue
            if line.lower().startswith("cannot list"):
                break
            if not in_section:
                continue
            is_def = line.startswith("*")
            if is_def:
                line = line[1:].strip()
            src_name = line.split()[0] if line else ""
            if not src_name or not re.match(r"^[A-Za-z0-9_.\-:@]+$", src_name):
                continue
            if ".monitor" in src_name:
                if is_def:
                    sys_default = src_name
                elif not sys_fallback:
                    sys_fallback = src_name
            else:
                if is_def:
                    mic_default = src_name
                elif not mic_fallback:
                    mic_fallback = src_name
        if sys_default or sys_fallback:
            result["system"] = sys_default or sys_fallback
        if mic_default or mic_fallback:
            result["mic"] = mic_default or mic_fallback
    except Exception:
        pass
    return result


class ScreenRecorderEngine:
    """Segment-based recorder (ffmpeg x11grab on X11, ScreenCast Portal+PipeWire+GStreamer on Wayland)."""

    def __init__(self):
        self.temp_dir = ""
        self.segments: list[str] = []
        self.segment_has_audio: bool | None = None
        self.current_proc: subprocess.Popen | None = None
        self.portal_proc: subprocess.Popen | None = None
        self.portal_ready = False
        self.portal_crop_notice = ""
        self.backend = "wayland_portal" if (is_wayland() and find_gi_python()) else "ffmpeg"
        self.current_seg = ""
        self.log_file = None
        self.log_path = ""
        self.last_error = ""
        self.ffmpeg_bin = find_ffmpeg() or "ffmpeg"

    def _ensure_temp_dir(self) -> None:
        if not self.temp_dir or not os.path.isdir(self.temp_dir):
            self.temp_dir = tempfile.mkdtemp(prefix="mausshot_rec_")
            self.log_path = os.path.join(self.temp_dir, "ffmpeg.log")

    def build_segment_command(
        self,
        x: int,
        y: int,
        w: int,
        h: int,
        fps: int,
        audio_mode: str,
        out_seg: str,
        fmt: str = "mp4",
        bounds: QRect | None = None,
    ) -> tuple[list[str], str, bool]:
        """Build the ffmpeg command for one segment; returns (cmd, warning_note, has_audio)."""
        gx = max(0, int(x))
        gy = max(0, int(y))
        gw = max(2, int(w))
        gh = max(2, int(h))
        if bounds is not None and not bounds.isEmpty() and sys.platform.startswith("linux"):
            max_w = max(2, bounds.width() - gx)
            max_h = max(2, bounds.height() - gy)
            gw = min(gw, max_w)
            gh = min(gh, max_h)
        even_w = max(2, gw - (gw % 2))
        even_h = max(2, gh - (gh % 2))
        fps = max(1, int(fps))
        warning = ""

        cmd = [self.ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "warning"]
        if sys.platform == "win32":
            cmd += [
                "-thread_queue_size", "1024",
                "-f", "gdigrab",
                "-framerate", str(fps),
                "-draw_mouse", "1",
                "-offset_x", str(int(x)),
                "-offset_y", str(int(y)),
                "-video_size", f"{even_w}x{even_h}",
                "-i", "desktop",
            ]
        elif sys.platform == "darwin":
            cmd += [
                "-f", "avfoundation",
                "-framerate", str(fps),
                "-capture_cursor", "1",
                "-i", "1:none",
            ]
            warning = "macOS hiện quay qua avfoundation mặc định."
        else:
            disp = os.environ.get("DISPLAY") or ":0"
            cmd += [
                "-thread_queue_size", "1024",
                "-f", "x11grab",
                "-framerate", str(fps),
                "-draw_mouse", "1",
                "-video_size", f"{even_w}x{even_h}",
                "-i", f"{disp}+{gx},{gy}",
            ]

        has_audio = False
        need_audio_match = self.segment_has_audio is True
        if fmt == "mp4" and sys.platform.startswith("linux") and (audio_mode in ("system", "mic") or need_audio_match):
            sources = detect_pulse_audio_sources()
            src = sources.get(audio_mode, "") if audio_mode in ("system", "mic") else ""
            if src:
                cmd += [
                    "-thread_queue_size", "1024",
                    "-f", "pulse",
                    "-i", src,
                ]
                has_audio = True
            elif need_audio_match:
                cmd += [
                    "-f", "lavfi",
                    "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
                ]
                has_audio = True
                warning = "Mất nguồn âm thanh khi tiếp tục — chèn im lặng để giữ đồng bộ video."
            elif audio_mode in ("system", "mic"):
                label = "micro" if audio_mode == "mic" else "âm thanh hệ thống"
                warning = f"Không tìm thấy {label}, quay không tiếng."

        if has_audio:
            cmd += ["-map", "0:v:0", "-map", "1:a:0"]
        cmd += [
            "-c:v", "libx264",
            "-preset", "ultrafast",
            "-crf", "21",
            "-pix_fmt", "yuv420p",
        ]
        if has_audio:
            cmd += ["-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2"]
        cmd.append(out_seg)
        return cmd, warning, has_audio

    def _ensure_portal_helper(self, x: int, y: int, w: int, h: int, fps: int) -> tuple[bool, str]:
        import json

        if self.portal_proc is not None and self.portal_proc.poll() is None and self.portal_ready:
            return True, ""
        gi_py = find_gi_python()
        if not gi_py:
            return False, "Không tìm thấy python3-gi / GStreamer để quay native Wayland."
        app = QApplication.instance()
        vgeom = app.primaryScreen().virtualGeometry() if (app and app.primaryScreen()) else QRect(0, 0, 0, 0)
        cmd = [
            gi_py,
            os.path.abspath(__file__),
            "--wayland-portal-recorder",
            str(int(x)), str(int(y)), str(int(w)), str(int(h)), str(int(fps)),
            str(vgeom.width()), str(vgeom.height()),
        ]
        try:
            self._ensure_temp_dir()
            self.log_file = open(self.log_path, "ab")
            self.portal_proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=self.log_file,
                text=True,
                bufsize=1,
            )
            if self.portal_proc.stdout is None:
                return False, "Không mở được kênh giao tiếp với portal recorder."
            line = self.portal_proc.stdout.readline().strip()
            if not line:
                return False, self.read_log_tail() or "Portal recorder dừng đột ngột."
            ev = json.loads(line)
            if ev.get("event") != "portal_ready":
                self._stop_portal_helper()
                return False, ev.get("msg") or "Không khởi tạo được ScreenCast Portal."
            self.portal_ready = True
            if ev.get("src_type") == 2:
                self.portal_crop_notice = "Đang quay toàn bộ cửa sổ đã chọn."
            elif ev.get("crop") == [0, 0, 0, 0] and ev.get("stream_w", 0) > 0:
                self.portal_crop_notice = "Đang quay toàn màn hình đã chia sẻ."
            return True, self.portal_crop_notice
        except Exception as e:
            self._stop_portal_helper()
            return False, str(e)

    def _portal_send(self, payload: dict) -> dict:
        import json

        proc = self.portal_proc
        if proc is None or proc.poll() is not None or proc.stdin is None or proc.stdout is None:
            return {"event": "error", "msg": "Portal recorder không còn chạy."}
        proc.stdin.write(json.dumps(payload) + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline().strip()
        if not line:
            return {"event": "error", "msg": self.read_log_tail() or "Mất kết nối với portal recorder."}
        try:
            return json.loads(line)
        except Exception:
            return {"event": "error", "msg": f"Phản hồi không hợp lệ: {line[:120]}"}

    def _stop_portal_helper(self) -> None:
        proc = self.portal_proc
        self.portal_proc = None
        self.portal_ready = False
        if proc is not None:
            try:
                if proc.poll() is None and proc.stdin is not None:
                    proc.stdin.write('{"cmd":"quit"}\n')
                    proc.stdin.flush()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.terminate()
                    proc.wait(timeout=2)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
        self._close_log()

    def start_segment(
        self,
        x: int,
        y: int,
        w: int,
        h: int,
        fmt: str,
        fps: int,
        audio_mode: str,
    ) -> tuple[bool, str]:
        self._ensure_temp_dir()
        seg_path = os.path.join(self.temp_dir, f"seg_{len(self.segments) + 1:03d}.mkv")

        if self.backend == "wayland_portal":
            ok, p_warn = self._ensure_portal_helper(x, y, w, h, fps)
            if not ok:
                return False, p_warn
            if self.segments:
                self._portal_send({"cmd": "set_region", "x": int(x), "y": int(y), "w": int(w), "h": int(h)})
            audio_src = ""
            has_audio = False
            warning = p_warn
            need_audio_match = self.segment_has_audio is True
            if fmt == "mp4" and (audio_mode in ("system", "mic") or need_audio_match):
                sources = detect_pulse_audio_sources()
                src = sources.get(audio_mode, "") if audio_mode in ("system", "mic") else ""
                if src:
                    audio_src = src
                    has_audio = True
                elif need_audio_match:
                    audio_src = "__ANULL__"
                    has_audio = True
                    warning = "Mất nguồn âm thanh khi tiếp tục — chèn im lặng để giữ đồng bộ video."
                elif audio_mode in ("system", "mic"):
                    label = "micro" if audio_mode == "mic" else "âm thanh hệ thống"
                    warning = f"Không tìm thấy {label}, quay không tiếng."
            ev = self._portal_send({"cmd": "start", "out": seg_path, "audio_source": audio_src})
            if ev.get("event") != "started":
                return False, ev.get("msg") or "Không bắt đầu được quay Wayland."
            self.current_seg = seg_path
            if self.segment_has_audio is None:
                self.segment_has_audio = has_audio
            return True, warning

        ffmpeg_bin = find_ffmpeg()
        if not ffmpeg_bin:
            return False, "Chưa cài ffmpeg (sudo apt install -y ffmpeg)."
        self.ffmpeg_bin = ffmpeg_bin
        bounds = None
        app = QApplication.instance()
        if app is not None and app.primaryScreen() is not None:
            bounds = app.primaryScreen().virtualGeometry()
        cmd, warning, has_audio = self.build_segment_command(
            x, y, w, h, fps, audio_mode, seg_path, fmt=fmt, bounds=bounds
        )
        try:
            self.log_file = open(self.log_path, "ab")
            self.current_proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=self.log_file,
                start_new_session=True,
            )
            self.current_seg = seg_path
            time.sleep(0.18)
            if self.current_proc.poll() is not None:
                self._close_log()
                self.current_proc = None
                err_tail = self.read_log_tail()
                return False, f"ffmpeg dừng ngay khi bắt đầu: {err_tail or 'kiểm tra DISPLAY/quyền màn hình'}"
            if self.segment_has_audio is None:
                self.segment_has_audio = has_audio
            return True, warning
        except Exception as e:
            self._close_log()
            self.current_proc = None
            return False, str(e)

    def _close_log(self) -> None:
        if self.log_file is not None:
            try:
                self.log_file.close()
            except Exception:
                pass
            self.log_file = None

    def read_log_tail(self, max_chars: int = 240) -> str:
        if not self.log_path or not os.path.exists(self.log_path):
            return ""
        try:
            with open(self.log_path, "r", encoding="utf-8", errors="replace") as f:
                data = f.read().strip()
            return data[-max_chars:] if len(data) > max_chars else data
        except Exception:
            return ""

    def stop_segment(self) -> str | None:
        if self.backend == "wayland_portal":
            seg = self.current_seg
            self.current_seg = ""
            if self.portal_proc is not None and self.portal_proc.poll() is None and seg:
                ev = self._portal_send({"cmd": "stop"})
                out_p = str(ev.get("path") or seg)
                if os.path.exists(out_p) and os.path.getsize(out_p) > 256:
                    self.segments.append(out_p)
                    return out_p
            return None

        proc = self.current_proc
        seg = self.current_seg
        self.current_proc = None
        self.current_seg = ""
        if proc is not None:
            try:
                if proc.poll() is None and proc.stdin is not None:
                    proc.stdin.write(b"q\n")
                    proc.stdin.flush()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.terminate()
                    proc.wait(timeout=2)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=1)
                    except Exception:
                        pass
            finally:
                try:
                    if proc.stdin is not None:
                        proc.stdin.close()
                except Exception:
                    pass
                self._close_log()
        if seg and os.path.exists(seg) and os.path.getsize(seg) > 256:
            self.segments.append(seg)
            return seg
        return None

    def is_segment_running(self) -> bool:
        if self.backend == "wayland_portal":
            return self.portal_proc is not None and self.portal_proc.poll() is None and bool(self.current_seg)
        return self.current_proc is not None and self.current_proc.poll() is None

    def finalize(self, fmt: str, fps: int, out_path: str) -> tuple[bool, str]:
        if self.current_proc is not None or (self.backend == "wayland_portal" and self.current_seg):
            self.stop_segment()
        if self.backend == "wayland_portal":
            self._stop_portal_helper()
        if not self.segments:
            return False, self.read_log_tail() or "Không có dữ liệu video được ghi."

        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        try:
            if len(self.segments) == 1:
                merged = self.segments[0]
            else:
                merged = os.path.join(self.temp_dir, "merged.mkv")
                concat_txt = os.path.join(self.temp_dir, "concat.txt")
                with open(concat_txt, "w", encoding="utf-8") as f:
                    for seg in self.segments:
                        escaped = seg.replace("'", "'\\''")
                        f.write(f"file '{escaped}'\n")
                res = subprocess.run(
                    [
                        self.ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "warning",
                        "-f", "concat", "-safe", "0", "-i", concat_txt,
                        "-c", "copy", merged,
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=180,
                )
                if res.returncode != 0 or not os.path.exists(merged):
                    return False, (res.stderr or "Lỗi nối đoạn video.").strip()[-240:]

            if fmt == "gif":
                gif_fps = min(20, max(5, int(fps)))
                vf = (
                    f"fps={gif_fps},scale=trunc(iw/2)*2:-1:flags=lanczos,"
                    f"split[s0][s1];[s0]palettegen=max_colors=128:stats_mode=diff[p];"
                    f"[s1][p]paletteuse=dither=bayer:bayer_scale=5"
                )
                res = subprocess.run(
                    [
                        self.ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "warning",
                        "-i", merged, "-vf", vf, "-loop", "0", out_path,
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=300,
                )
            else:
                if self.backend == "wayland_portal":
                    cmd_mp4 = [
                        self.ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "warning",
                        "-i", merged,
                        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "22", "-pix_fmt", "yuv420p",
                    ]
                    if self.segment_has_audio:
                        cmd_mp4 += ["-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2"]
                    cmd_mp4 += ["-movflags", "+faststart", out_path]
                else:
                    cmd_mp4 = [
                        self.ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "warning",
                        "-i", merged, "-c", "copy", "-movflags", "+faststart", out_path,
                    ]
                res = subprocess.run(
                    cmd_mp4,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=300,
                )

            if res.returncode != 0 or not os.path.exists(out_path) or os.path.getsize(out_path) == 0:
                return False, (res.stderr or "Lỗi xuất file video.").strip()[-240:]
            return True, out_path
        except Exception as e:
            return False, str(e)

    def cleanup(self) -> None:
        if self.current_proc is not None or (self.backend == "wayland_portal" and self.current_seg):
            self.stop_segment()
        if self.portal_proc is not None:
            self._stop_portal_helper()
        if self.temp_dir and os.path.isdir(self.temp_dir):
            shutil.rmtree(self.temp_dir, ignore_errors=True)
        self.temp_dir = ""
        self.segments = []
        self.segment_has_audio = None


class RecordingRegionBorder(QWidget):
    """Hollow frame strictly outside the capture rect: center hole passes clicks through,
    edges/corners let users resize (when ready) or move (when paused, or Shift+drag when ready)."""

    rect_changed = pyqtSignal(QRect)

    def __init__(self, target_rect: QRect):
        super().__init__()
        self.pad = 8  # Outer grab zone thickness (always strictly outside target_rect)
        self.target_rect = QRect(target_rect)
        self.state = "ready"  # ready | countdown | recording | paused
        self._drag_mode: str | None = None
        self._drag_start_global = QPoint()
        self._drag_orig_rect = QRect()

        self.setWindowFlags(
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.Tool
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setMouseTracking(True)
        self._sync_geometry()

    def _screen_bounds(self) -> QRect:
        app = QApplication.instance()
        if app is not None and app.primaryScreen() is not None:
            return app.primaryScreen().virtualGeometry()
        return QRect(0, 0, 1920, 1080)

    def _sync_geometry(self) -> None:
        outer = self.target_rect.adjusted(-self.pad, -self.pad, self.pad, self.pad)
        self.setGeometry(outer)
        self._apply_edge_mask()

    def _apply_edge_mask(self) -> None:
        w, h, t = self.width(), self.height(), self.pad
        region = QRegion(0, 0, w, t)
        region += QRegion(0, h - t, w, t)
        region += QRegion(0, 0, t, h)
        region += QRegion(w - t, 0, t, h)
        self.setMask(region)

    def set_state(self, state: str) -> None:
        self.state = state
        self._drag_mode = None
        if state == "recording":
            self.setCursor(Qt.ArrowCursor)
        self.update()

    def _hit_zone(self, pt: QPoint) -> str | None:
        if self.state == "recording" or self.state == "countdown":
            return None
        if self.state == "paused":
            return "move"
        w, h = self.width(), self.height()
        corner = 20
        near_l = pt.x() < corner
        near_r = pt.x() >= w - corner
        near_t = pt.y() < corner
        near_b = pt.y() >= h - corner
        if near_t and near_l:
            return "nw"
        if near_t and near_r:
            return "ne"
        if near_b and near_l:
            return "sw"
        if near_b and near_r:
            return "se"
        if pt.y() < self.pad:
            return "n"
        if pt.y() >= h - self.pad:
            return "s"
        if pt.x() < self.pad:
            return "w"
        if pt.x() >= w - self.pad:
            return "e"
        return None

    def _cursor_for_zone(self, zone: str | None) -> Qt.CursorShape:
        if zone == "move":
            return Qt.SizeAllCursor
        if zone in ("nw", "se"):
            return Qt.SizeFDiagCursor
        if zone in ("ne", "sw"):
            return Qt.SizeBDiagCursor
        if zone in ("n", "s"):
            return Qt.SizeVerCursor
        if zone in ("e", "w"):
            return Qt.SizeHorCursor
        return Qt.ArrowCursor

    def mousePressEvent(self, event) -> None:
        if event.button() != Qt.LeftButton or self.state in ("recording", "countdown"):
            return
        if self.state == "paused" or (event.modifiers() & Qt.ShiftModifier):
            self._drag_mode = "move"
        else:
            self._drag_mode = self._hit_zone(event.pos())
        if self._drag_mode:
            self._drag_start_global = event.globalPos()
            self._drag_orig_rect = QRect(self.target_rect)
            self.setCursor(self._cursor_for_zone(self._drag_mode))

    def mouseMoveEvent(self, event) -> None:
        if not self._drag_mode:
            zone = "move" if (self.state == "paused" or (self.state == "ready" and (event.modifiers() & Qt.ShiftModifier))) else self._hit_zone(event.pos())
            self.setCursor(self._cursor_for_zone(zone))
            return

        delta = event.globalPos() - self._drag_start_global
        bounds = self._screen_bounds()
        orig = self._drag_orig_rect
        min_w, min_h = 64, 48

        if self._drag_mode == "move":
            nx = int(clamp(orig.x() + delta.x(), bounds.left(), bounds.right() - orig.width() + 1))
            ny = int(clamp(orig.y() + delta.y(), bounds.top(), bounds.bottom() - orig.height() + 1))
            new_rect = QRect(nx, ny, orig.width(), orig.height())
        else:
            x1, y1, x2, y2 = orig.left(), orig.top(), orig.right() + 1, orig.bottom() + 1
            if "w" in self._drag_mode:
                x1 = int(clamp(orig.left() + delta.x(), bounds.left(), x2 - min_w))
            if "e" in self._drag_mode:
                x2 = int(clamp(orig.right() + 1 + delta.x(), x1 + min_w, bounds.right() + 1))
            if "n" in self._drag_mode:
                y1 = int(clamp(orig.top() + delta.y(), bounds.top(), y2 - min_h))
            if "s" in self._drag_mode:
                y2 = int(clamp(orig.bottom() + 1 + delta.y(), y1 + min_h, bounds.bottom() + 1))
            nw = max(min_w, (x2 - x1) - ((x2 - x1) % 2))
            nh = max(min_h, (y2 - y1) - ((y2 - y1) % 2))
            if "w" in self._drag_mode:
                x1 = x2 - nw
            if "n" in self._drag_mode:
                y1 = y2 - nh
            new_rect = QRect(x1, y1, nw, nh)

        if new_rect != self.target_rect:
            self.target_rect = new_rect
            self._sync_geometry()
            self.update()
            self.rect_changed.emit(QRect(new_rect))

    def mouseReleaseEvent(self, event) -> None:
        if self._drag_mode:
            self._drag_mode = None
            zone = self._hit_zone(event.pos())
            self.setCursor(self._cursor_for_zone(zone))

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        if self.state == "recording":
            line_col = QColor(239, 68, 68, 225)
            corner_col = QColor(248, 113, 113, 255)
            style = Qt.SolidLine
        elif self.state == "paused":
            line_col = QColor(245, 158, 11, 230)
            corner_col = QColor(251, 191, 36, 255)
            style = Qt.DashLine
        elif self.state == "countdown":
            line_col = QColor(251, 191, 36, 235)
            corner_col = QColor(253, 224, 71, 255)
            style = Qt.SolidLine
        else:
            line_col = QColor(168, 85, 247, 230)
            corner_col = QColor(192, 132, 252, 255)
            style = Qt.DashLine

        # Draw strictly outside target_rect (target_rect occupies [pad .. w-pad])
        p = self.pad - 1.5
        rw = self.width() - 2 * p
        rh = self.height() - 2 * p
        painter.setPen(QPen(line_col, 1.8, style))
        painter.setBrush(Qt.NoBrush)
        painter.drawRect(QRectF(p, p, rw, rh))

        # Bold L-shaped corner brackets for easy visual grabbing
        bl = max(12.0, min(26.0, min(rw, rh) * 0.16))
        painter.setPen(QPen(corner_col, 4.0, Qt.SolidLine, Qt.SquareCap))
        painter.drawLine(QPointF(p, p), QPointF(p + bl, p))
        painter.drawLine(QPointF(p, p), QPointF(p, p + bl))
        painter.drawLine(QPointF(p + rw, p), QPointF(p + rw - bl, p))
        painter.drawLine(QPointF(p + rw, p), QPointF(p + rw, p + bl))
        painter.drawLine(QPointF(p, p + rh), QPointF(p + bl, p + rh))
        painter.drawLine(QPointF(p, p + rh), QPointF(p, p + rh - bl))
        painter.drawLine(QPointF(p + rw, p + rh), QPointF(p + rw - bl, p + rh))
        painter.drawLine(QPointF(p + rw, p + rh), QPointF(p + rw, p + rh - bl))

        # Subtle midpoint edge grips when editable
        if self.state == "ready":
            painter.setPen(Qt.NoPen)
            painter.setBrush(corner_col)
            mx = p + rw / 2.0
            my = p + rh / 2.0
            painter.drawRoundedRect(QRectF(mx - 12, p - 2, 24, 4), 2, 2)
            painter.drawRoundedRect(QRectF(mx - 12, p + rh - 2, 24, 4), 2, 2)
            painter.drawRoundedRect(QRectF(p - 2, my - 12, 4, 24), 2, 2)
            painter.drawRoundedRect(QRectF(p + rw - 2, my - 12, 4, 24), 2, 2)


def _format_duration(seconds: float) -> str:
    secs = max(0, int(round(seconds)))
    mins, rem = divmod(secs, 60)
    hrs, mins = divmod(mins, 60)
    return f"{hrs:02d}:{mins:02d}:{rem:02d}" if hrs else f"{mins:02d}:{rem:02d}"


def _extract_video_thumbnail(video_path: str, width: int = 104, height: int = 62) -> QPixmap | None:
    if not video_path or not os.path.exists(video_path):
        return None
    ffmpeg_bin = find_ffmpeg()
    if not ffmpeg_bin:
        return None
    fd, tmp_png = tempfile.mkstemp(prefix="mausshot_thumb_", suffix=".png")
    os.close(fd)
    try:
        res = subprocess.run(
            [
                ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error",
                "-i", video_path, "-vframes", "1",
                "-vf", f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height}",
                tmp_png,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        if res.returncode == 0 and os.path.exists(tmp_png) and os.path.getsize(tmp_png) > 0:
            pm = QPixmap(tmp_png)
            if not pm.isNull():
                return pm
    except Exception:
        pass
    finally:
        try:
            os.remove(tmp_png)
        except OSError:
            pass
    return None


class FrameMoveTab(QWidget):
    """Small draggable tab pinned right above the capture frame so moving it needs no Shift key."""

    dragged = pyqtSignal(QPoint)

    def __init__(self, target_rect: QRect):
        super().__init__()
        self.target_rect = QRect(target_rect)
        self.state = "ready"  # ready | paused
        self._dragging = False
        self._drag_start = QPoint()
        self._orig_top_left = QPoint()

        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setCursor(Qt.SizeAllCursor)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.pill = QLabel()
        self.pill.setAttribute(Qt.WA_StyledBackground, True)
        lay.addWidget(self.pill)
        self.update_view(target_rect, "ready")

    def update_view(self, target_rect: QRect, state: str) -> None:
        self.target_rect = QRect(target_rect)
        self.state = state
        if state == "paused":
            bg, bd, fg = "#2a2010", "rgba(251,191,36,0.75)", "#fbbf24"
            tip = "Kéo để dời khung quay (giữ nguyên kích thước)"
        else:
            bg, bd, fg = "#1e1a2b", "rgba(192,132,252,0.75)", "#e9d5ff"
            tip = "Kéo để dời cả khung quay (không cần giữ Shift)"
        self.pill.setText(f"⠿  Kéo · {target_rect.width()}×{target_rect.height()}")
        self.pill.setToolTip(tip)
        self.pill.setStyleSheet(
            f"QLabel {{ background-color: {bg}; color: {fg}; border: 1px solid {bd}; "
            f"border-radius: 6px; padding: 3px 8px; font-size: 11px; font-weight: bold; }}"
        )
        self.pill.adjustSize()
        self.adjustSize()
        app = QApplication.instance()
        screen = app.screenAt(target_rect.center()) if app else None
        if screen is None and app is not None:
            screen = app.primaryScreen()
        sgeom = screen.availableGeometry() if screen else QRect(0, 0, 1920, 1080)
        x = int(clamp(target_rect.left() - 4, sgeom.left() + 4, sgeom.right() - self.width() - 4))
        y = target_rect.top() - self.height() - 10
        if y < sgeom.top() + 4:
            y = target_rect.bottom() + 10
        self.move(x, y)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self._dragging = True
            self._drag_start = event.globalPos()
            self._orig_top_left = self.target_rect.topLeft()

    def mouseMoveEvent(self, event) -> None:
        if self._dragging and (event.buttons() & Qt.LeftButton):
            delta = event.globalPos() - self._drag_start
            self.dragged.emit(self._orig_top_left + delta)

    def mouseReleaseEvent(self, event) -> None:
        self._dragging = False


class RecordingControlBar(QWidget):
    """Sleek draggable floating recording toolbar & post-record preview card."""

    export_finished = pyqtSignal(bool, str)
    upload_finished = pyqtSignal(bool, str, str)

    def __init__(self, target_rect: QRect, auto_start: bool = False):
        super().__init__()
        self.target_rect = QRect(target_rect)
        self.engine = ScreenRecorderEngine()
        self.border = RecordingRegionBorder(target_rect)
        self.move_tab = FrameMoveTab(target_rect)

        self.state = "ready"  # ready | countdown | recording | paused | exporting | done
        self.fmt = "mp4"
        self.fps_idx = 1  # 30 fps
        self.audio_modes = ["none", "system", "mic"]
        self.audio_idx = 0
        self.countdown_enabled = False
        self.countdown_left = 0
        self.elapsed_sec = 0.0
        self._seg_started_at = 0.0
        self._blink_on = True
        self._confirm_discard = False
        self.output_path = ""
        self.output_thumb: QPixmap | None = None
        self.upload_state = "idle"  # idle | uploading | done | error
        self.upload_url = ""
        self.upload_host = ""
        self.upload_error = ""
        self.copied_feedback = False
        self._drag_offset = QPoint()

        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setStyleSheet(
            "QWidget#barInner { background-color: #18181f; border: 1px solid rgba(255,255,255,0.16); border-radius: 12px; }"
            "QLabel { color: #f4f4fa; font-family: 'Sans Serif'; font-size: 12px; }"
            "QLabel#grip { color: rgba(255,255,255,0.34); font-size: 14px; padding: 0px 2px; }"
            "QLabel#meta { color: rgba(244,244,250,0.62); font-size: 11px; }"
            "QLabel#title { color: #f8f8fc; font-size: 12px; font-weight: bold; }"
            "QLabel#okText { color: #4ade80; font-size: 11px; font-weight: bold; }"
            "QLabel#errText { color: #f87171; font-size: 11px; }"
            "QFrame#vSep { background-color: rgba(255,255,255,0.14); max-width: 1px; min-width: 1px; margin: 3px 1px; }"
            "QFrame#hSep { background-color: rgba(255,255,255,0.10); max-height: 1px; min-height: 1px; }"
            "QWidget#segWrap { background-color: rgba(255,255,255,0.07); border-radius: 7px; }"
            "QPushButton { background: rgba(255,255,255,0.09); color: #f4f4fa; border: none; border-radius: 7px; "
            "padding: 5px 10px; font-size: 12px; font-weight: bold; }"
            "QPushButton:hover { background: rgba(255,255,255,0.17); }"
            "QPushButton:disabled { color: rgba(255,255,255,0.40); background: rgba(255,255,255,0.05); }"
            "QPushButton#segBtn { background: transparent; color: rgba(244,244,250,0.68); padding: 4px 8px; border-radius: 6px; font-size: 11px; }"
            "QPushButton#segBtn:hover { color: #ffffff; background: rgba(255,255,255,0.10); }"
            "QPushButton#segActive { background: #7c3aed; color: #ffffff; padding: 4px 8px; border-radius: 6px; font-size: 11px; }"
            "QPushButton#btnRec { background: #dc2626; color: white; padding: 5px 12px; }"
            "QPushButton#btnRec:hover { background: #ef4444; }"
            "QPushButton#btnPrimary { background: #7c3aed; color: white; padding: 5px 11px; }"
            "QPushButton#btnPrimary:hover { background: #9333ea; }"
            "QPushButton#btnStop { background: #7c3aed; color: white; padding: 5px 11px; }"
            "QPushButton#btnStop:hover { background: #9333ea; }"
            "QPushButton#btnDelayOn { background: rgba(245,158,11,0.24); color: #fbbf24; border: 1px solid rgba(251,191,36,0.45); padding: 4px 7px; font-size: 11px; }"
            "QPushButton#btnDelayOff { background: rgba(255,255,255,0.07); color: rgba(244,244,250,0.68); padding: 4px 7px; font-size: 11px; }"
            "QPushButton#btnUpdatePill { background: rgba(124,58,237,0.28); color: #e9d5ff; border: 1px solid rgba(168,85,247,0.62); padding: 4px 8px; font-size: 11px; }"
            "QPushButton#btnUpdatePill:hover { background: #7c3aed; color: #ffffff; }"
            "QPushButton#btnIcon { background: rgba(255,255,255,0.08); color: rgba(244,244,250,0.86); padding: 5px 8px; font-size: 12px; }"
            "QPushButton#btnClose { background: transparent; color: rgba(248,113,113,0.92); padding: 5px 8px; }"
            "QPushButton#btnClose:hover { background: rgba(239,68,68,0.22); color: #fecaca; }"
            "QPushButton#btnDiscardConfirm { background: #dc2626; color: #ffffff; padding: 5px 9px; }"
            "QMenu { background-color: #1f1f28; color: #f4f4fa; border: 1px solid rgba(255,255,255,0.18); border-radius: 8px; padding: 4px; }"
            "QMenu::item { padding: 6px 14px; border-radius: 5px; font-size: 12px; }"
            "QMenu::item:selected { background-color: #7c3aed; color: white; }"
            "QMenu::item:disabled { color: rgba(255,255,255,0.35); }"
        )
        outer_layout = QHBoxLayout(self)
        outer_layout.setContentsMargins(0, 0, 0, 0)
        self.inner = QWidget(self)
        self.inner.setObjectName("barInner")
        self.inner.setAttribute(Qt.WA_StyledBackground, True)
        outer_layout.addWidget(self.inner)

        self.layout_box = QVBoxLayout(self.inner)
        self.layout_box.setContentsMargins(9, 7, 9, 7)
        self.layout_box.setSpacing(7)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self._on_tick)
        self.countdown_timer = QTimer(self)
        self.countdown_timer.timeout.connect(self._on_countdown_tick)
        self.discard_reset_timer = QTimer(self)
        self.discard_reset_timer.setSingleShot(True)
        self.discard_reset_timer.timeout.connect(self._reset_discard_confirm)
        self.copy_reset_timer = QTimer(self)
        self.copy_reset_timer.setSingleShot(True)
        self.copy_reset_timer.timeout.connect(self._reset_copy_feedback)

        self.export_finished.connect(self._on_export_done)
        self.upload_finished.connect(self._on_upload_done)
        self.border.rect_changed.connect(self._on_border_rect_changed)
        self.move_tab.dragged.connect(self._on_move_tab_dragged)
        maybe_spawn_bg_update_check()

        self._rebuild_ui()
        self.border.show()
        self.move_tab.show()
        self.show()
        self._position_outside_region()
        self.setFocus()

        if is_gnome_wayland() and not find_gi_python():
            notify(
                APP_NAME,
                "Thiếu plugin Wayland Portal/GStreamer để quay native. "
                "Cài: sudo apt install -y python3-gi gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0 gstreamer1.0-pipewire gstreamer1.0-plugins-good",
            )

        if auto_start:
            QTimer.singleShot(120, self.start_recording)

    def _clear_layout_recursive(self, layout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
            sub = item.layout()
            if sub is not None:
                self._clear_layout_recursive(sub)

    def _make_btn(self, label: str, tip: str = "", obj_name: str = "") -> QPushButton:
        btn = QPushButton(label)
        btn.setFocusPolicy(Qt.NoFocus)
        btn.setCursor(Qt.PointingHandCursor)
        if obj_name:
            btn.setObjectName(obj_name)
        if tip:
            btn.setToolTip(tip)
        return btn

    def _make_vsep(self) -> QWidget:
        sep = QWidget()
        sep.setFixedSize(1, 18)
        sep.setStyleSheet("background-color: rgba(255,255,255,0.16);")
        return sep

    def _make_grip(self) -> QLabel:
        grip = QLabel("⠿")
        grip.setObjectName("grip")
        grip.setCursor(Qt.SizeAllCursor)
        grip.setToolTip("Kéo để di chuyển thanh quay")
        return grip

    def _audio_button_label(self) -> str:
        mode = self.audio_modes[self.audio_idx]
        if mode == "system":
            return "Hệ thống ▾"
        if mode == "mic":
            return "Mic ▾"
        return "Tắt âm ▾"

    def _show_fps_menu(self, anchor_btn: QPushButton) -> None:
        menu = QMenu(self)
        labels = {15: "15 fps · Nhẹ", 30: "30 fps · Chuẩn", 60: "60 fps · Mượt"}
        for idx, fps in enumerate(RECORD_FPS_OPTIONS):
            prefix = "✓ " if idx == self.fps_idx else "   "
            act = menu.addAction(f"{prefix}{labels.get(fps, f'{fps} fps')}")
            act.triggered.connect(lambda _checked=False, i=idx: self._set_fps(i))
        menu.exec_(anchor_btn.mapToGlobal(QPoint(0, anchor_btn.height() + 4)))

    def _show_audio_menu(self, anchor_btn: QPushButton) -> None:
        menu = QMenu(self)
        sources = detect_pulse_audio_sources() if sys.platform.startswith("linux") else {}
        entries = [
            ("none", "Tắt âm thanh", True),
            ("system", "Âm thanh hệ thống", "system" in sources or not sys.platform.startswith("linux")),
            ("mic", "Microphone", "mic" in sources or not sys.platform.startswith("linux")),
        ]
        for idx, (mode, label, available) in enumerate(entries):
            prefix = "✓ " if idx == self.audio_idx else "   "
            suffix = "" if available else " (không có)"
            act = menu.addAction(f"{prefix}{label}{suffix}")
            act.setEnabled(available)
            act.triggered.connect(lambda _checked=False, i=idx: self._set_audio(i))
        menu.exec_(anchor_btn.mapToGlobal(QPoint(0, anchor_btn.height() + 4)))

    def _set_format(self, fmt: str) -> None:
        if self.fmt == fmt:
            return
        self.fmt = fmt
        self.fps_idx = 0 if fmt == "gif" else 1
        self._rebuild_ui()

    def _set_fps(self, idx: int) -> None:
        self.fps_idx = idx
        self._rebuild_ui()

    def _set_audio(self, idx: int) -> None:
        self.audio_idx = idx
        self._rebuild_ui()

    def _on_border_rect_changed(self, new_rect: QRect) -> None:
        self.target_rect = QRect(new_rect)
        if self.state == "ready" and hasattr(self, "lbl_dim") and self.lbl_dim is not None:
            self.lbl_dim.setText(f"{new_rect.width()}×{new_rect.height()}")
        if self.state in ("ready", "paused"):
            self.move_tab.update_view(new_rect, self.state)
            self._position_outside_region()

    def _on_move_tab_dragged(self, new_top_left: QPoint) -> None:
        if self.state not in ("ready", "paused"):
            return
        bounds = self.border._screen_bounds()
        nx = int(clamp(new_top_left.x(), bounds.left(), bounds.right() - self.target_rect.width() + 1))
        ny = int(clamp(new_top_left.y(), bounds.top(), bounds.bottom() - self.target_rect.height() + 1))
        new_rect = QRect(nx, ny, self.target_rect.width(), self.target_rect.height())
        if new_rect == self.target_rect:
            return
        self.target_rect = new_rect
        self.border.target_rect = QRect(new_rect)
        self.border._sync_geometry()
        self.border.update()
        self.move_tab.update_view(new_rect, self.state)
        self._position_outside_region()

    def _toggle_countdown(self) -> None:
        self.countdown_enabled = not self.countdown_enabled
        self._rebuild_ui()

    def _reselect_region(self) -> None:
        self.timer.stop()
        self.countdown_timer.stop()
        self.engine.cleanup()
        spawn_detached(self_command("--record"))
        self.close_all()

    def _launch_updater_from_bar(self) -> None:
        self.timer.stop()
        self.countdown_timer.stop()
        self.engine.cleanup()
        spawn_detached(self_command("--update-gui", "--auto-install"))
        self.close_all()

    def _rebuild_ui(self) -> None:
        self._clear_layout_recursive(self.layout_box)

        if self.state == "ready":
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(6)
            row.addWidget(self._make_grip())

            btn_rec = self._make_btn("● Quay", "Bắt đầu quay (Enter)", "btnRec")
            btn_rec.clicked.connect(self.on_press_record)
            row.addWidget(btn_rec)

            row.addWidget(self._make_vsep())

            seg = QWidget()
            seg.setObjectName("segWrap")
            seg_lay = QHBoxLayout(seg)
            seg_lay.setContentsMargins(2, 2, 2, 2)
            seg_lay.setSpacing(2)
            b_mp4 = self._make_btn("MP4", "Quay video MP4 (H.264)", "segActive" if self.fmt == "mp4" else "segBtn")
            b_mp4.clicked.connect(lambda: self._set_format("mp4"))
            b_gif = self._make_btn("GIF", "Quay ảnh động GIF", "segActive" if self.fmt == "gif" else "segBtn")
            b_gif.clicked.connect(lambda: self._set_format("gif"))
            seg_lay.addWidget(b_mp4)
            seg_lay.addWidget(b_gif)
            row.addWidget(seg)

            btn_fps = self._make_btn(f"{RECORD_FPS_OPTIONS[self.fps_idx]}fps ▾", "Chọn tốc độ khung hình")
            btn_fps.clicked.connect(lambda: self._show_fps_menu(btn_fps))
            row.addWidget(btn_fps)

            if self.fmt == "mp4" and sys.platform.startswith("linux"):
                btn_audio = self._make_btn(self._audio_button_label(), "Chọn nguồn âm thanh (tự kiểm tra mic)")
                btn_audio.clicked.connect(lambda: self._show_audio_menu(btn_audio))
                row.addWidget(btn_audio)

            row.addWidget(self._make_vsep())

            delay_lbl = "3s" if self.countdown_enabled else "0s"
            delay_tip = "Đang bật đếm ngược 3 giây trước khi quay" if self.countdown_enabled else "Bật đếm ngược 3 giây trước khi quay"
            btn_delay = self._make_btn(delay_lbl, delay_tip, "btnDelayOn" if self.countdown_enabled else "btnDelayOff")
            btn_delay.clicked.connect(self._toggle_countdown)
            row.addWidget(btn_delay)

            btn_resel = self._make_btn("↺", "Chọn lại vùng quay", "btnIcon")
            btn_resel.clicked.connect(self._reselect_region)
            row.addWidget(btn_resel)

            dim = QLabel(f"{self.target_rect.width()}×{self.target_rect.height()}")
            dim.setObjectName("meta")
            dim.setToolTip("Kéo cạnh/góc khung để đổi kích thước · Giữ Shift + kéo cạnh để dời khung")
            self.lbl_dim = dim
            row.addWidget(dim)

            pending_upd = get_cached_pending_update(ignore_dismissed=False)
            if pending_upd and pending_upd.get("latest_version"):
                u_ver = pending_upd["latest_version"]
                btn_upd = self._make_btn(
                    f"⬆ v{u_ver}",
                    f"Đã có MausShot v{u_ver} — Bấm để cập nhật ngay",
                    "btnUpdatePill",
                )
                btn_upd.clicked.connect(self._launch_updater_from_bar)
                row.addWidget(btn_upd)

            btn_close = self._make_btn("✕", "Hủy (Esc)", "btnClose")
            btn_close.clicked.connect(self.cancel_and_quit)
            row.addWidget(btn_close)

            self.layout_box.addLayout(row)

        elif self.state == "countdown":
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(8)
            row.addWidget(self._make_grip())

            lbl = QLabel(f"● Bắt đầu sau {self.countdown_left}s...")
            lbl.setStyleSheet("color: #fbbf24; font-weight: bold;")
            row.addWidget(lbl)

            btn_now = self._make_btn("Quay ngay", "Bỏ qua đếm ngược (Enter)", "btnRec")
            btn_now.clicked.connect(self._start_now_from_countdown)
            row.addWidget(btn_now)

            btn_cancel = self._make_btn("✕", "Hủy đếm ngược (Esc)", "btnClose")
            btn_cancel.clicked.connect(self._cancel_countdown)
            row.addWidget(btn_cancel)

            self.layout_box.addLayout(row)

        elif self.state in ("recording", "paused"):
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(6)
            row.addWidget(self._make_grip())

            self.lbl_status = QLabel()
            self.lbl_status.setMinimumWidth(68)
            self._update_timer_label()
            row.addWidget(self.lbl_status)

            row.addWidget(self._make_vsep())

            btn_pause = self._make_btn(
                "▶ Tiếp" if self.state == "paused" else "⏸ Tạm dừng",
                "Tạm dừng / tiếp tục (Space)",
            )
            btn_pause.clicked.connect(self.toggle_pause)
            row.addWidget(btn_pause)

            btn_stop = self._make_btn("■ Dừng && Lưu", "Dừng và lưu video (Enter)", "btnStop")
            btn_stop.clicked.connect(self.stop_and_save)
            row.addWidget(btn_stop)

            row.addWidget(self._make_vsep())

            if self._confirm_discard:
                btn_cancel = self._make_btn("Bỏ?", "Bấm lần nữa để xóa bản quay", "btnDiscardConfirm")
            else:
                btn_cancel = self._make_btn("✕", "Hủy & bỏ bản quay", "btnClose")
            btn_cancel.clicked.connect(self._on_click_discard)
            row.addWidget(btn_cancel)

            self.layout_box.addLayout(row)

        elif self.state == "exporting":
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(8)
            row.addWidget(self._make_grip())
            lbl = QLabel(f"Đang xuất {self.fmt.upper()}...")
            lbl.setStyleSheet("color: #c084fc; font-weight: bold;")
            row.addWidget(lbl)
            self.layout_box.addLayout(row)

        elif self.state == "done":
            # Clean 2-row preview card
            top = QHBoxLayout()
            top.setContentsMargins(0, 0, 0, 0)
            top.setSpacing(10)

            if self.output_thumb is not None and not self.output_thumb.isNull():
                thumb_lbl = QLabel()
                thumb_lbl.setPixmap(self.output_thumb)
                thumb_lbl.setFixedSize(self.output_thumb.size())
                thumb_lbl.setStyleSheet("border: 1px solid rgba(255,255,255,0.16); border-radius: 6px;")
                top.addWidget(thumb_lbl)

            info_col = QVBoxLayout()
            info_col.setContentsMargins(0, 0, 0, 0)
            info_col.setSpacing(2)
            fname = os.path.basename(self.output_path) or "video"
            title_lbl = QLabel(fname)
            title_lbl.setObjectName("title")
            info_col.addWidget(title_lbl)

            size_bytes = 0
            try:
                size_bytes = os.path.getsize(self.output_path)
            except OSError:
                pass
            if size_bytes >= 1024 * 1024:
                size_txt = f"{size_bytes / (1024 * 1024):.1f} MB"
            else:
                size_txt = f"{max(1, size_bytes // 1024)} KB" if size_bytes > 0 else "0 KB"
            dur_txt = _format_duration(self.elapsed_sec)
            meta_lbl = QLabel(f"Đã lưu · {dur_txt} · {size_txt} · {self.target_rect.width()}×{self.target_rect.height()}")
            meta_lbl.setObjectName("meta")
            info_col.addWidget(meta_lbl)

            if self.upload_state == "uploading":
                st = QLabel("Đang upload lấy link...")
                st.setStyleSheet("color: #c084fc; font-size: 11px;")
                info_col.addWidget(st)
            elif self.upload_state == "done":
                short_url = self.upload_url if len(self.upload_url) <= 46 else self.upload_url[:43] + "..."
                st = QLabel(f"✓ Đã copy link ({self.upload_host}): {short_url}")
                st.setObjectName("okText")
                info_col.addWidget(st)
            elif self.upload_state == "error":
                st = QLabel(f"Upload lỗi: {self.upload_error[:52]}")
                st.setObjectName("errText")
                st.setToolTip(self.upload_error)
                info_col.addWidget(st)

            top.addLayout(info_col, 1)

            btn_close = self._make_btn("✕", "Đóng (Esc)", "btnClose")
            btn_close.clicked.connect(self.close_all)
            top.addWidget(btn_close, 0, Qt.AlignTop)
            self.layout_box.addLayout(top)

            hsep = QWidget()
            hsep.setFixedHeight(1)
            hsep.setStyleSheet("background-color: rgba(255,255,255,0.12);")
            self.layout_box.addWidget(hsep)

            actions = QHBoxLayout()
            actions.setContentsMargins(0, 0, 0, 0)
            actions.setSpacing(6)

            btn_open = self._make_btn("▶ Mở video", "Phát file video vừa quay", "btnPrimary")
            btn_open.clicked.connect(lambda: open_path_with_default(self.output_path))
            actions.addWidget(btn_open)

            btn_dir = self._make_btn("Thư mục", "Mở thư mục chứa video")
            btn_dir.clicked.connect(lambda: open_path_with_default(os.path.dirname(self.output_path)))
            actions.addWidget(btn_dir)

            copy_lbl = "✓ Đã copy" if self.copied_feedback else "Copy path"
            btn_copy = self._make_btn(copy_lbl, "Copy đường dẫn file video")
            btn_copy.clicked.connect(self._copy_output_path)
            actions.addWidget(btn_copy)

            if self.upload_state == "uploading":
                btn_up = self._make_btn("Đang upload...")
                btn_up.setEnabled(False)
                actions.addWidget(btn_up)
            elif self.upload_state == "done":
                btn_open_link = self._make_btn("Mở link", "Mở link vừa upload trên trình duyệt")
                btn_open_link.clicked.connect(lambda: open_path_with_default(self.upload_url))
                actions.addWidget(btn_open_link)
                btn_copy_link = self._make_btn("Copy link")
                btn_copy_link.clicked.connect(self._copy_uploaded_url)
                actions.addWidget(btn_copy_link)
            elif self.upload_state == "error":
                btn_retry = self._make_btn("Thử lại", "Thử upload lại")
                btn_retry.clicked.connect(self._upload_output)
                actions.addWidget(btn_retry)
                btn_log = self._make_btn("Xem log", f"Mở {UPLOAD_LOG_PATH}")
                btn_log.clicked.connect(lambda: open_path_with_default(UPLOAD_LOG_PATH))
                actions.addWidget(btn_log)
            else:
                btn_up = self._make_btn("Upload link", "Tải video lên host & copy link tự động")
                btn_up.clicked.connect(self._upload_output)
                actions.addWidget(btn_up)

            self.layout_box.addLayout(actions)

        self.layout_box.invalidate()
        self.layout_box.activate()
        self.inner.adjustSize()
        self.adjustSize()
        self._position_outside_region()
        self.inner.update()
        self.update()

    def _position_outside_region(self) -> None:
        app = QApplication.instance()
        screen = app.screenAt(self.target_rect.center()) if app else None
        if screen is None and app is not None:
            screen = app.primaryScreen()
        sgeom = screen.availableGeometry() if screen else QRect(0, 0, 1920, 1080)
        bw, bh = max(140, self.width()), max(38, self.height())
        if self.state == "done":
            x = int(clamp(self.target_rect.center().x() - bw / 2.0, sgeom.left() + 10, sgeom.right() - bw - 10))
            y = int(clamp(self.target_rect.bottom() + 12, sgeom.top() + 10, sgeom.bottom() - bh - 10))
        else:
            x = int(clamp(self.target_rect.right() - bw + 4, sgeom.left() + 8, sgeom.right() - bw - 8))
            y = self.target_rect.bottom() + 12
            if y + bh > sgeom.bottom() - 8:
                y = self.target_rect.top() - bh - 12
            if y < sgeom.top() + 8:
                y = int(clamp(sgeom.bottom() - bh - 16, sgeom.top() + 8, sgeom.bottom() - bh - 8))
        self.move(x, y)

    def _update_timer_label(self) -> None:
        if not hasattr(self, "lbl_status"):
            return
        total = self.elapsed_sec
        if self.state == "recording":
            total += max(0.0, time.monotonic() - self._seg_started_at)
        ts = _format_duration(total)
        if self.state == "paused":
            self.lbl_status.setText(f"⏸ {ts}")
            self.lbl_status.setStyleSheet("color: #fbbf24; font-weight: bold;")
        else:
            dot = "●" if self._blink_on else "○"
            self.lbl_status.setText(f"{dot} {ts}")
            self.lbl_status.setStyleSheet("color: #f87171; font-weight: bold;")

    def _on_tick(self) -> None:
        if self.state == "recording":
            if not self.engine.is_segment_running():
                self.timer.stop()
                err = self.engine.read_log_tail()
                notify(APP_NAME, f"Quay video bị ngắt: {err or 'ffmpeg dừng đột ngột'}")
                if self.engine.segments:
                    self.stop_and_save()
                else:
                    self.cancel_and_quit()
                return
            self._blink_on = not self._blink_on
            self._update_timer_label()

    def on_press_record(self) -> None:
        if self.state != "ready":
            return
        if self.countdown_enabled:
            self.state = "countdown"
            self.countdown_left = 3
            self.border.set_state("countdown")
            self.move_tab.hide()
            self._rebuild_ui()
            self.countdown_timer.start(1000)
        else:
            self.start_recording()

    def _on_countdown_tick(self) -> None:
        self.countdown_left -= 1
        if self.countdown_left <= 0:
            self.countdown_timer.stop()
            self.state = "ready"
            self.start_recording()
        else:
            self._rebuild_ui()

    def _start_now_from_countdown(self) -> None:
        self.countdown_timer.stop()
        self.state = "ready"
        self.start_recording()

    def _cancel_countdown(self) -> None:
        self.countdown_timer.stop()
        self.state = "ready"
        self.border.set_state("ready")
        self.move_tab.update_view(self.target_rect, "ready")
        self.move_tab.show()
        self._rebuild_ui()

    def _on_click_discard(self) -> None:
        total = self.elapsed_sec
        if self.state == "recording":
            total += max(0.0, time.monotonic() - self._seg_started_at)
        if total < 3.0 or self._confirm_discard:
            self.cancel_and_quit()
            return
        self._confirm_discard = True
        self._rebuild_ui()
        self.discard_reset_timer.start(2500)

    def _reset_discard_confirm(self) -> None:
        if self._confirm_discard:
            self._confirm_discard = False
            if self.state in ("recording", "paused"):
                self._rebuild_ui()

    def _reset_copy_feedback(self) -> None:
        if self.copied_feedback:
            self.copied_feedback = False
            if self.state == "done":
                self._rebuild_ui()

    def start_recording(self) -> None:
        if self.state != "ready":
            return
        fps = RECORD_FPS_OPTIONS[self.fps_idx]
        audio_mode = self.audio_modes[self.audio_idx] if self.fmt == "mp4" else "none"
        ok, msg = self.engine.start_segment(
            self.target_rect.x(),
            self.target_rect.y(),
            self.target_rect.width(),
            self.target_rect.height(),
            self.fmt,
            fps,
            audio_mode,
        )
        if not ok:
            notify(APP_NAME, f"Không thể quay video: {msg}")
            self.cancel_and_quit()
            return
        if msg:
            notify(APP_NAME, msg)
        self.state = "recording"
        self.elapsed_sec = 0.0
        self._seg_started_at = time.monotonic()
        self._blink_on = True
        self._confirm_discard = False
        self.border.set_state("recording")
        self.move_tab.hide()
        self._rebuild_ui()
        self.timer.start(500)

    def toggle_pause(self) -> None:
        if self.state == "recording":
            self.timer.stop()
            self.elapsed_sec += max(0.0, time.monotonic() - self._seg_started_at)
            self.engine.stop_segment()
            self.state = "paused"
            self.border.set_state("paused")
            self.move_tab.update_view(self.target_rect, "paused")
            self.move_tab.show()
            self._rebuild_ui()
        elif self.state == "paused":
            fps = RECORD_FPS_OPTIONS[self.fps_idx]
            audio_mode = self.audio_modes[self.audio_idx] if self.fmt == "mp4" else "none"
            ok, msg = self.engine.start_segment(
                self.target_rect.x(),
                self.target_rect.y(),
                self.target_rect.width(),
                self.target_rect.height(),
                self.fmt,
                fps,
                audio_mode,
            )
            if not ok:
                notify(APP_NAME, f"Không thể tiếp tục quay: {msg}")
                self.stop_and_save()
                return
            if msg:
                notify(APP_NAME, msg)
            self.state = "recording"
            self._seg_started_at = time.monotonic()
            self._blink_on = True
            self.border.set_state("recording")
            self.move_tab.hide()
            self._rebuild_ui()
            self.timer.start(500)

    def stop_and_save(self) -> None:
        if self.state not in ("recording", "paused"):
            return
        self.timer.stop()
        self.discard_reset_timer.stop()
        self._confirm_discard = False
        if self.state == "recording":
            self.elapsed_sec += max(0.0, time.monotonic() - self._seg_started_at)
            self.engine.stop_segment()
        self.state = "exporting"
        self.border.hide()
        self.move_tab.hide()
        self._rebuild_ui()

        os.makedirs(SAVE_VIDEO_DIR, exist_ok=True)
        ts = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        ext = "gif" if self.fmt == "gif" else "mp4"
        out_path = os.path.join(SAVE_VIDEO_DIR, f"Record_{ts}.{ext}")
        fps = RECORD_FPS_OPTIONS[self.fps_idx]

        def worker() -> None:
            ok, result = self.engine.finalize(self.fmt, fps, out_path)
            self.export_finished.emit(ok, result)

        threading.Thread(target=worker, daemon=True).start()

    def _on_export_done(self, ok: bool, result: str) -> None:
        self.engine.cleanup()
        if not ok:
            notify(APP_NAME, f"Lỗi xuất video: {result}")
            self.close_all()
            return
        self.output_path = result
        self.output_thumb = _extract_video_thumbnail(result)
        self.upload_state = "idle"
        self.state = "done"
        self._rebuild_ui()
        notify(APP_NAME, f"Đã lưu video: {result}")

    def _copy_output_path(self) -> None:
        if not self.output_path:
            return
        if sys.platform.startswith("linux"):
            copy_text_linux(self.output_path)
        else:
            QApplication.clipboard().setText(self.output_path)
        self.copied_feedback = True
        self._rebuild_ui()
        self.copy_reset_timer.start(2000)

    def _copy_uploaded_url(self) -> None:
        if not self.upload_url:
            return
        if sys.platform.startswith("linux"):
            copy_text_linux(self.upload_url)
        else:
            QApplication.clipboard().setText(self.upload_url)
        notify(APP_NAME, "Đã copy link video")

    def _upload_output(self) -> None:
        if not self.output_path or not os.path.exists(self.output_path):
            return
        if self.upload_state == "uploading":
            return
        self.upload_state = "uploading"
        self.upload_error = ""
        self._rebuild_ui()

        target = self.output_path
        is_video = target.lower().endswith((".mp4", ".mkv", ".webm", ".mov", ".gif"))

        def worker() -> None:
            ok, res, host = upload_file_with_fallback(target, is_video=is_video)
            self.upload_finished.emit(ok, res, host)

        threading.Thread(target=worker, daemon=True).start()

    def _on_upload_done(self, ok: bool, res: str, host: str) -> None:
        if ok:
            self.upload_state = "done"
            self.upload_url = res
            self.upload_host = host
            if sys.platform.startswith("linux"):
                copy_text_linux(res)
            else:
                QApplication.clipboard().setText(res)
            notify(APP_NAME, f"Upload xong ({host}) & đã copy link: {res}")
        else:
            self.upload_state = "error"
            self.upload_error = res
            notify(APP_NAME, f"Upload thất bại: {res[:120]}")
        self._rebuild_ui()

    def cancel_and_quit(self) -> None:
        self.timer.stop()
        self.countdown_timer.stop()
        self.discard_reset_timer.stop()
        self.copy_reset_timer.stop()
        self.engine.cleanup()
        self.close_all()

    def close_all(self) -> None:
        self.timer.stop()
        self.countdown_timer.stop()
        self.discard_reset_timer.stop()
        self.copy_reset_timer.stop()
        self.move_tab.close()
        self.border.close()
        self.close()
        QApplication.quit()

    def keyPressEvent(self, event) -> None:
        key = event.key()
        if key == Qt.Key_Escape:
            if self.state == "countdown":
                self._cancel_countdown()
            elif self.state in ("ready", "done"):
                self.cancel_and_quit()
        elif key in (Qt.Key_Return, Qt.Key_Enter):
            if self.state == "ready":
                self.on_press_record()
            elif self.state == "countdown":
                self._start_now_from_countdown()
            elif self.state in ("recording", "paused"):
                self.stop_and_save()
        elif key == Qt.Key_Space and self.state in ("recording", "paused"):
            self.toggle_pause()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self._drag_offset = event.globalPos() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, event) -> None:
        if event.buttons() & Qt.LeftButton and not self._drag_offset.isNull():
            self.move(event.globalPos() - self._drag_offset)

    def mouseReleaseEvent(self, event) -> None:
        self._drag_offset = QPoint()


def run_record_region(x: int, y: int, w: int, h: int, auto_start: bool = False) -> None:
    lock_file = acquire_single_instance_lock(REC_LOCK_PATH)
    if lock_file is None:
        notify(APP_NAME, "Đang có một phiên quay video khác hoạt động.")
        return

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    app.setWindowIcon(build_app_icon())

    rect = QRect(int(x), int(y), max(2, int(w) - (int(w) % 2)), max(2, int(h) - (int(h) % 2)))
    bar = RecordingControlBar(rect, auto_start=auto_start)

    def handle_signal(_signum, _frame) -> None:
        if bar.state == "exporting":
            return
        if bar.state in ("recording", "paused"):
            QTimer.singleShot(0, bar.stop_and_save)
        else:
            QTimer.singleShot(0, bar.cancel_and_quit)

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)
    if hasattr(signal, "SIGUSR1"):
        signal.signal(signal.SIGUSR1, handle_signal)
    sig_pump = QTimer()
    sig_pump.timeout.connect(lambda: None)
    sig_pump.start(150)

    app.exec_()
    lock_file.unlock()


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


UPLOAD_LOG_PATH = os.path.join(tempfile.gettempdir(), f"mausshot_upload_{_USER_TAG}.log")


def _log_upload(msg: str) -> None:
    try:
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(UPLOAD_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] {msg}\n")
    except OSError:
        pass


def _upload_via_curl(
    curl_bin: str,
    url: str,
    form_fields: list[str],
    timeout_sec: int,
) -> tuple[bool, str]:
    cmd = [
        curl_bin, "-sS", "-L", "--http1.1",
        "--max-time", str(timeout_sec),
        "-A", f"MausShot/{APP_VERSION}",
        "-w", "\n__HTTP__%{http_code}",
    ]
    for fld in form_fields:
        cmd += ["-F", fld]
    cmd.append(url)
    kwargs: dict = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "timeout": timeout_sec + 10,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    try:
        res = subprocess.run(cmd, **kwargs)
        out = (res.stdout or "")
        err = (res.stderr or "").strip()
        http_code = ""
        if "\n__HTTP__" in out:
            body, http_code = out.rsplit("\n__HTTP__", 1)
            body = body.strip()
            http_code = http_code.strip()
        else:
            body = out.strip()
        if res.returncode != 0:
            return False, err or f"curl exit {res.returncode}"
        if http_code and not http_code.startswith("2"):
            return False, f"HTTP {http_code} ({body[:100]})"
        return True, body
    except Exception as e:
        return False, str(e)


def _upload_via_urllib(
    endpoint: str,
    fields: list[tuple[str, str]],
    file_field: str,
    file_path: str,
    timeout_sec: int,
) -> tuple[bool, str]:
    try:
        boundary = f"----MausShotBoundary{uuid.uuid4().hex}"
        chunks: list[bytes] = []
        for k, v in fields:
            chunks.append(
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{k}"\r\n\r\n'
                f"{v}\r\n".encode("utf-8")
            )
        fname = os.path.basename(file_path) or "upload.bin"
        safe_fname = fname.replace('"', "_")
        ctype = mimetypes.guess_type(safe_fname)[0] or "application/octet-stream"
        with open(file_path, "rb") as f:
            raw_bytes = f.read()
        chunks.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{file_field}"; filename="{safe_fname}"\r\n'
            f"Content-Type: {ctype}\r\n\r\n".encode("utf-8")
        )
        chunks.append(raw_bytes)
        chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
        body = b"".join(chunks)
        req = urllib.request.Request(
            endpoint,
            data=body,
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "User-Agent": f"MausShot/{APP_VERSION}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            return True, resp.read().decode("utf-8", errors="replace").strip()
    except Exception as e:
        return False, str(e)


def upload_file_with_fallback(file_path: str, is_video: bool) -> tuple[bool, str, str]:
    """Stream-upload a file using curl (fallback urllib) across multiple hosts.

    Returns (ok, url_or_error, host_name).
    """
    import json

    file_size = os.path.getsize(file_path)
    timeout_sec = 300 if is_video else 30
    curl_bin = shutil.which("curl")
    if sys.platform == "win32" and not curl_bin:
        win_curl = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "curl.exe")
        if os.path.exists(win_curl):
            curl_bin = win_curl

    # Ordered by permanence and reliability:
    # 1. catbox.moe (permanent, <= 200 MB, 2 attempts to survive transient empty-200 hiccups)
    # 2. qu.ax (30 days, <= 256 MB, direct link, no auth)
    # 3. gofile.io (long-lived while active, supports large files)
    # 4. tmpfiles.org (48h explicit expire=172800 instead of default 1h, <= 100 MB)
    hosts: list[dict] = []
    if file_size <= 200 * 1024 * 1024:
        hosts.append({
            "name": "catbox.moe",
            "url": "https://catbox.moe/user/api.php",
            "fields": [("reqtype", "fileupload")],
            "file_field": "fileToUpload",
            "parser": "plain",
            "retries": 2,
        })
    if file_size <= 256 * 1024 * 1024:
        hosts.append({
            "name": "qu.ax (30 ngày)",
            "url": "https://qu.ax/upload.php",
            "fields": [],
            "file_field": "files[]",
            "parser": "quax",
            "retries": 1,
        })
    if file_size <= 1024 * 1024 * 1024:
        hosts.append({
            "name": "gofile.io",
            "url": "https://upload.gofile.io/uploadfile",
            "fields": [],
            "file_field": "file",
            "parser": "gofile",
            "retries": 1,
        })
    if file_size <= 100 * 1024 * 1024:
        hosts.append({
            "name": "tmpfiles.org (48h)",
            "url": "https://tmpfiles.org/api/v1/upload",
            "fields": [("expire", "172800")],
            "file_field": "file",
            "parser": "tmpfiles",
            "retries": 1,
        })

    if not hosts:
        return False, "File lớn hơn 1 GB (vượt giới hạn host miễn phí).", ""

    errors: list[str] = []
    for h in hosts:
        attempts = max(1, int(h.get("retries", 1)))
        for attempt in range(attempts):
            if curl_bin:
                form_fields = [f"{k}={v}" for k, v in h["fields"]]
                form_fields.append(f'{h["file_field"]}=@{file_path}')
                ok, raw = _upload_via_curl(curl_bin, h["url"], form_fields, timeout_sec)
            else:
                ok, raw = _upload_via_urllib(h["url"], h["fields"], h["file_field"], file_path, timeout_sec)

            if not ok:
                err_msg = f"{h['name']}: {raw[:160]}"
                _log_upload(f"FAIL {err_msg}")
                if attempt + 1 < attempts:
                    time.sleep(0.8)
                    continue
                errors.append(err_msg)
                break

            link = ""
            parser_kind = h["parser"]
            if parser_kind == "tmpfiles":
                try:
                    data = json.loads(raw)
                    cand = str(data.get("data", {}).get("url", "")).strip()
                    if cand.startswith("http"):
                        link = cand
                except Exception:
                    pass
            elif parser_kind == "quax":
                try:
                    data = json.loads(raw)
                    files_list = data.get("files") or []
                    if files_list and isinstance(files_list[0], dict):
                        cand = str(files_list[0].get("url", "")).strip()
                        if cand.startswith("http"):
                            link = cand
                except Exception:
                    pass
            elif parser_kind == "gofile":
                try:
                    data = json.loads(raw)
                    cand = str(data.get("data", {}).get("downloadPage", "")).strip()
                    if cand.startswith("http"):
                        link = cand
                except Exception:
                    pass
            elif raw.startswith("http://") or raw.startswith("https://"):
                first_line = raw.splitlines()[0].strip()
                if len(first_line) > 12:
                    link = first_line

            if link:
                _log_upload(f"OK {h['name']} ({file_size} bytes) -> {link}")
                return True, link, h["name"]

            err_msg = f"{h['name']}: phản hồi lạ ({raw[:100]})"
            _log_upload(f"BAD_RESP {err_msg}")
            if attempt + 1 < attempts:
                time.sleep(0.8)
                continue
            errors.append(err_msg)
            break

    return False, " | ".join(errors) if errors else "Không có host upload khả dụng.", ""


def run_upload(file_path: str, delete_after: bool = True) -> None:
    app = QApplication(sys.argv)
    if os.path.exists(ICON_PATH):
        app.setWindowIcon(QIcon(ICON_PATH))
    if not os.path.exists(file_path):
        notify(APP_NAME, f"Không tìm thấy file: {file_path}")
        return
    file_size = os.path.getsize(file_path)
    if file_size == 0:
        notify(APP_NAME, "File rỗng, không thể upload.")
        return
    if file_size > 1024 * 1024 * 1024:
        notify(APP_NAME, "File lớn hơn 1 GB (vượt giới hạn upload miễn phí).")
        return
    is_video = file_path.lower().endswith((".mp4", ".mkv", ".webm", ".mov", ".gif"))
    notify(APP_NAME, "Đang upload video..." if is_video else "Đang upload ảnh...")

    ok, result, host_name = upload_file_with_fallback(file_path, is_video=is_video)
    if not ok:
        if delete_after:
            os.makedirs(SAVE_DIR, exist_ok=True)
            ts = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            fallback = os.path.join(SAVE_DIR, f"Screenshot_{ts}.png")
            try:
                os.replace(file_path, fallback)
            except OSError:
                pass
            notify(APP_NAME, f"Upload thất bại ({result[:140]}). Đã lưu: {fallback}")
        else:
            notify(APP_NAME, f"Upload thất bại ({result[:140]}). Xem log: {UPLOAD_LOG_PATH}")
        return

    url = result
    if delete_after:
        try:
            os.remove(file_path)
        except OSError:
            pass

    note_suffix = f" ({host_name})" if host_name != "catbox.moe" else ""
    notify(APP_NAME, f"Upload xong{note_suffix} & đã copy link: {url}")
    if is_wayland() and shutil.which("wl-copy"):
        copy_text_linux(url)
        QTimer.singleShot(300, app.quit)
        app.exec_()
        return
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
        QTimer.singleShot(800, app.quit)
        app.exec_()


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


def send_ipc_command(cmd: str = "capture") -> bool:
    sock = QLocalSocket()
    sock.connectToServer(IPC_SERVER_NAME)
    if not sock.waitForConnected(250):
        return False
    sock.write(f"{cmd}\n".encode("utf-8"))
    sock.flush()
    sock.waitForBytesWritten(250)
    sock.disconnectFromServer()
    return True


def send_ipc_capture() -> bool:
    return send_ipc_command("capture")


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
                stderr=subprocess.DEVNULL,
            ).strip()
            if cur_ss == "['Print']":
                subprocess.run(
                    ["gsettings", "set", "org.gnome.shell.keybindings", "screenshot", "['<Shift>Print']"],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
        except Exception:
            pass
        # Ubuntu 20.04 (GNOME 3.36) stores screenshot binding in media-keys
        try:
            cur_legacy = subprocess.check_output(
                ["gsettings", "get", "org.gnome.settings-daemon.plugins.media-keys", "screenshot"],
                text=True,
                stderr=subprocess.DEVNULL,
            ).strip()
            if cur_legacy in ("'Print'", "['Print']"):
                target_val = "'<Shift>Print'" if cur_legacy.startswith("'") else "['<Shift>Print']"
                subprocess.run(
                    ["gsettings", "set", "org.gnome.settings-daemon.plugins.media-keys", "screenshot", target_val],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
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
                    stderr=subprocess.DEVNULL,
                ).strip()
                if other_bind == "'Print'":
                    subprocess.run(["gsettings", "set", other_schema, "binding", ""], check=False)
                elif other_bind.lower() in ("'<ctrl><alt>s'", "'<primary><alt>s'", "'<control><alt>s'"):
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
            setup_linux_update_timer(cmd_target)
            return True, f"Đã gán phím PrtSc và Ctrl+Alt+S -> {cmd_target}"
        setup_linux_update_timer(cmd_target)
        return True, f"Đã gán phím PrtSc -> {cmd_target}"
    except Exception as e:
        return False, f"Không gán được phím PrtSc: {e}"


# ---------------------------------------------------------------------------
# Cross-Platform Update Checker & 1-Click Updater (MausBot-style)
# ---------------------------------------------------------------------------


def _parse_version_tuple(ver_str: str) -> tuple[int, ...]:
    cleaned = (ver_str or "").strip().lstrip("vV")
    nums = [int(x) for x in re.findall(r"\d+", cleaned)]
    return tuple(nums) if nums else (0,)


def is_newer_version(candidate: str, current: str = APP_VERSION) -> bool:
    c_tup = _parse_version_tuple(candidate)
    cur_tup = _parse_version_tuple(current)
    max_len = max(len(c_tup), len(cur_tup))
    c_pad = c_tup + (0,) * (max_len - len(c_tup))
    cur_pad = cur_tup + (0,) * (max_len - len(cur_tup))
    return c_pad > cur_pad


def _update_state_path() -> str:
    override = os.environ.get("MAUSSHOT_UPDATE_STATE_PATH", "").strip()
    if override:
        return override
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return os.path.join(base, "MausShot", "update_state.json")
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/MausShot/update_state.json")
    cache_root = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return os.path.join(cache_root, "mausshot", "update_state.json")


def _linux_runtime_dir() -> str:
    override = os.environ.get("MAUSSHOT_RUNTIME_DIR", "").strip()
    if override:
        return override
    data_root = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return os.path.join(data_root, "mausshot-runtime")


def _read_update_state() -> dict:
    path = _update_state_path()
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _write_update_state(state: dict) -> None:
    path = _update_state_path()
    try:
        parent = os.path.dirname(path)
        os.makedirs(parent, exist_ok=True)
        tmp_path = f"{path}.tmp.{os.getpid()}"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
    except Exception:
        pass


def get_cached_pending_update(ignore_dismissed: bool = False) -> dict | None:
    state = _read_update_state()
    latest = str(state.get("latest_version", "")).strip().lstrip("vV")
    asset_url = str(state.get("asset_url", "")).strip()
    if not latest or not asset_url:
        return None
    if not is_newer_version(latest, APP_VERSION):
        return None
    if not ignore_dismissed and str(state.get("dismissed_version", "")).strip().lstrip("vV") == latest:
        return None
    return state


def dismiss_cached_update(version: str) -> None:
    ver = (version or "").strip().lstrip("vV")
    if not ver:
        return
    state = _read_update_state()
    state["dismissed_version"] = ver
    _write_update_state(state)


def clear_pending_update_for_version(version: str = APP_VERSION) -> None:
    ver = (version or APP_VERSION).strip().lstrip("vV")
    state = _read_update_state()
    state["notified_version"] = ver
    if not is_newer_version(str(state.get("latest_version", "")), ver):
        state["latest_version"] = ver
    _write_update_state(state)


def _http_get_bytes(url: str, timeout: int = 20) -> bytes:
    if shutil.which("curl"):
        try:
            res = subprocess.run(
                [
                    "curl",
                    "-fsSL",
                    "--http1.1",
                    "--connect-timeout",
                    "8",
                    "--max-time",
                    str(timeout),
                    "-H",
                    f"User-Agent: MausShot/{APP_VERSION}",
                    url,
                ],
                capture_output=True,
                timeout=timeout + 5,
            )
            if res.returncode == 0 and res.stdout:
                return res.stdout
        except Exception:
            pass

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": f"MausShot/{APP_VERSION}",
            "Accept": "application/vnd.github+json, */*",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _http_download_file(url: str, dest_path: str, progress_cb=None, timeout: int = 120) -> None:
    # Try streaming with urllib first for smooth byte progress; fallback to curl for OS TLS compatibility.
    try:
        req = urllib.request.Request(url, headers={"User-Agent": f"MausShot/{APP_VERSION}"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            total = int(resp.headers.get("Content-Length") or 0)
            downloaded = 0
            with open(dest_path, "wb") as out:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    out.write(chunk)
                    downloaded += len(chunk)
                    if progress_cb is not None:
                        progress_cb(downloaded, total)
        if os.path.exists(dest_path) and os.path.getsize(dest_path) > 0:
            return
    except Exception:
        pass

    if shutil.which("curl"):
        res = subprocess.run(
            [
                "curl",
                "-fsSL",
                "--http1.1",
                "--connect-timeout",
                "10",
                "--max-time",
                str(timeout),
                "-H",
                f"User-Agent: MausShot/{APP_VERSION}",
                "-o",
                dest_path,
                url,
            ],
            capture_output=True,
            text=True,
            timeout=timeout + 10,
        )
        if res.returncode == 0 and os.path.exists(dest_path) and os.path.getsize(dest_path) > 0:
            if progress_cb is not None:
                sz = os.path.getsize(dest_path)
                progress_cb(sz, sz)
            return
        err = (res.stderr or "").strip() or f"curl mã lỗi {res.returncode}"
        raise RuntimeError(f"Không tải được gói cập nhật ({err}).")

    raise RuntimeError("Không tải được gói cập nhật từ GitHub Releases.")


def _select_platform_asset(assets: list[dict]) -> tuple[str, str, str]:
    if sys.platform == "win32":
        suffix = "-windows-x64.zip"
    elif sys.platform == "darwin":
        suffix = "-macos-arm64.zip"
    else:
        suffix = "-linux.tar.gz"

    asset_name = ""
    asset_url = ""
    sha256_url = ""
    for a in assets:
        if not isinstance(a, dict):
            continue
        name = str(a.get("name", ""))
        burl = str(a.get("browser_download_url", ""))
        if not name or not burl:
            continue
        if name == "SHA256SUMS.txt":
            sha256_url = burl
        elif name.endswith(suffix) and not asset_url:
            asset_name = name
            asset_url = burl
    return asset_name, asset_url, sha256_url


def check_for_update_online(notify_if_new: bool = False) -> dict:
    prev = _read_update_state()
    now = time.time()
    try:
        raw = _http_get_bytes(UPDATE_API_URL, timeout=18)
        rel = json.loads(raw.decode("utf-8", errors="replace"))
        tag_name = str(rel.get("tag_name", "")).strip()
        latest_ver = tag_name.lstrip("vV")
        html_url = str(rel.get("html_url", "")).strip() or f"https://github.com/{GITHUB_REPO}/releases"
        notes = str(rel.get("body", "") or "").strip()
        asset_name, asset_url, sha256_url = _select_platform_asset(rel.get("assets") or [])

        # Only advertise an update once the current OS's package asset is actually attached.
        has_pkg = bool(latest_ver and asset_url)
        newer = bool(has_pkg and is_newer_version(latest_ver, APP_VERSION))

        state = {
            "checked_at": now if (has_pkg or not is_newer_version(latest_ver, APP_VERSION)) else prev.get("checked_at", 0),
            "latest_version": latest_ver if has_pkg else prev.get("latest_version", APP_VERSION),
            "tag_name": tag_name,
            "html_url": html_url,
            "asset_name": asset_name,
            "asset_url": asset_url,
            "sha256_url": sha256_url,
            "release_notes": notes[:1200],
            "dismissed_version": prev.get("dismissed_version", ""),
            "notified_version": prev.get("notified_version", ""),
        }

        if newer and notify_if_new and state.get("notified_version") != latest_ver:
            state["notified_version"] = latest_ver
            notify(
                APP_NAME,
                f"Đã có bản mới v{latest_ver} (đang dùng v{APP_VERSION}) — Mở MausShot bấm 'Cập nhật ngay'!",
            )

        _write_update_state(state)
        return {
            "ok": True,
            "has_update": newer,
            "current_version": APP_VERSION,
            "latest_version": latest_ver or APP_VERSION,
            "asset_name": asset_name,
            "asset_url": asset_url,
            "sha256_url": sha256_url,
            "html_url": html_url,
            "release_notes": notes[:1200],
            "pending_asset": bool(latest_ver and is_newer_version(latest_ver, APP_VERSION) and not asset_url),
        }
    except Exception as e:
        prev["checked_at"] = now - UPDATE_CHECK_INTERVAL_SEC + 900  # retry after 15m on network error
        _write_update_state(prev)
        return {
            "ok": False,
            "has_update": False,
            "current_version": APP_VERSION,
            "latest_version": APP_VERSION,
            "error": str(e),
        }


def maybe_spawn_bg_update_check() -> None:
    if os.environ.get("MAUSSHOT_DISABLE_AUTO_CHECK", "") == "1":
        return
    try:
        state = _read_update_state()
        last_chk = float(state.get("checked_at") or 0.0)
        now = time.time()
        if now - last_chk < UPDATE_CHECK_INTERVAL_SEC:
            return
        state["checked_at"] = now
        _write_update_state(state)
        spawn_detached(self_command("--bg-check-update"))
    except Exception:
        pass


def verify_file_sha256(file_path: str, asset_name: str, sha256_url: str) -> tuple[bool, str]:
    if not sha256_url:
        return True, "Bỏ qua SHA-256 (release không đính kèm SHA256SUMS.txt)."
    try:
        sums_text = _http_get_bytes(sha256_url, timeout=18).decode("utf-8", errors="replace")
    except Exception as e:
        return False, f"Không tải được SHA256SUMS.txt để đối chiếu an toàn: {e}"

    expected = ""
    for line in sums_text.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2:
            continue
        digest, fname = parts[0].strip().lower(), os.path.basename(parts[1].strip().lstrip("*"))
        if fname == asset_name and re.fullmatch(r"[0-9a-f]{64}", digest):
            expected = digest
            break

    if not expected:
        return False, f"Không tìm thấy mã SHA-256 của {asset_name} trong SHA256SUMS.txt."

    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    actual = h.hexdigest().lower()
    if actual != expected:
        return False, f"Sai mã SHA-256 (tải lỗi hoặc gói bị thay đổi): {actual[:12]} != {expected[:12]}"
    return True, f"SHA-256 hợp lệ ({actual[:12]}...)"


def _safe_extract_tar_gz(tar_path: str, extract_dir: str) -> None:
    abs_root = os.path.abspath(extract_dir)
    with tarfile.open(tar_path, "r:gz") as tf:
        for member in tf.getmembers():
            dest = os.path.abspath(os.path.join(abs_root, member.name))
            if not (dest == abs_root or dest.startswith(abs_root + os.sep)):
                raise RuntimeError(f"Đường dẫn không an toàn trong gói tar: {member.name}")
        tf.extractall(abs_root)


def perform_update_install(update_info: dict, status_cb=None) -> tuple[bool, str, bool]:
    """Download, verify SHA-256, and install the update across Linux / Windows / macOS.

    Returns (ok, message, requires_exit_for_swap).
    """
    new_ver = str(update_info.get("latest_version", "")).strip().lstrip("vV")
    asset_name = str(update_info.get("asset_name", "")).strip()
    asset_url = str(update_info.get("asset_url", "")).strip()
    sha256_url = str(update_info.get("sha256_url", "")).strip()

    if not new_ver or not asset_url or not asset_name:
        return False, "Thiếu thông tin gói cập nhật cho hệ điều hành này.", False

    def report(msg: str, pct: int) -> None:
        if status_cb is not None:
            status_cb(msg, pct)

    work_dir = tempfile.mkdtemp(prefix="mausshot_update_")
    keep_work_dir = False
    try:
        pkg_path = os.path.join(work_dir, asset_name)
        report(f"Đang tải {asset_name}...", 10)

        def on_dl(done_b: int, total_b: int) -> None:
            if total_b > 0:
                pct = int(10 + min(58, (done_b * 58) / total_b))
                mb_done = done_b / (1024 * 1024)
                mb_tot = total_b / (1024 * 1024)
                report(f"Đang tải v{new_ver} ({mb_done:.1f} / {mb_tot:.1f} MB)...", pct)

        _http_download_file(asset_url, pkg_path, progress_cb=on_dl, timeout=180)

        report("Đang kiểm tra mã toàn vẹn SHA-256...", 72)
        ok_hash, hash_msg = verify_file_sha256(pkg_path, asset_name, sha256_url)
        if not ok_hash:
            return False, hash_msg, False

        report(f"Đang cài đặt MausShot v{new_ver}...", 85)

        if sys.platform.startswith("linux"):
            extract_dir = os.path.join(work_dir, "extracted")
            os.makedirs(extract_dir, exist_ok=True)
            _safe_extract_tar_gz(pkg_path, extract_dir)

            found_py = ""
            found_svg = ""
            extra_pys: list[tuple[str, str]] = []
            for root_d, _dirs, files in os.walk(extract_dir):
                if "mausshot.py" in files and not found_py:
                    found_py = os.path.join(root_d, "mausshot.py")
                    for fn in files:
                        if (fn.endswith(".py") or fn.endswith(".apk")) and fn != "mausshot.py":
                            extra_pys.append((fn, os.path.join(root_d, fn)))
                if "mausshot.svg" in files and not found_svg:
                    found_svg = os.path.join(root_d, "mausshot.svg")

            if not found_py:
                return False, "Gói cập nhật Linux không chứa mausshot.py.", False

            with open(found_py, "r", encoding="utf-8", errors="replace") as f:
                head_txt = f.read(4096)
            if "APP_VERSION" not in head_txt and "MausShot" not in head_txt:
                return False, "File mausshot.py tải về không hợp lệ.", False

            runtime_dir = _linux_runtime_dir()
            os.makedirs(runtime_dir, exist_ok=True)

            def atomic_copy(src: str, dst: str, mode: int) -> None:
                tmp_dst = f"{dst}.tmp.{os.getpid()}"
                shutil.copy2(src, tmp_dst)
                os.chmod(tmp_dst, mode)
                os.replace(tmp_dst, dst)

            atomic_copy(found_py, os.path.join(runtime_dir, "mausshot.py"), 0o755)
            for fn, src_fp in extra_pys:
                atomic_copy(src_fp, os.path.join(runtime_dir, fn), 0o644)
            if found_svg:
                atomic_copy(found_svg, os.path.join(runtime_dir, "mausshot.svg"), 0o644)
            ver_tmp = os.path.join(runtime_dir, f"VERSION.tmp.{os.getpid()}")
            with open(ver_tmp, "w", encoding="utf-8") as vf:
                vf.write(f"{new_ver}\n")
            os.replace(ver_tmp, os.path.join(runtime_dir, "VERSION"))

            # If running from a non-git user-writable portable install, sync it directly too.
            cur_dir = os.path.dirname(os.path.abspath(__file__))
            if (
                not cur_dir.startswith("/opt/")
                and not cur_dir.startswith("/usr/")
                and os.path.abspath(cur_dir) != os.path.abspath(runtime_dir)
                and not os.path.exists(os.path.join(cur_dir, ".git"))
                and os.access(cur_dir, os.W_OK)
            ):
                try:
                    atomic_copy(found_py, os.path.join(cur_dir, "mausshot.py"), 0o755)
                    for fn, src_fp in extra_pys:
                        atomic_copy(src_fp, os.path.join(cur_dir, fn), 0o644)
                    if found_svg:
                        atomic_copy(found_svg, os.path.join(cur_dir, "mausshot.svg"), 0o644)
                    cver_tmp = os.path.join(cur_dir, f"VERSION.tmp.{os.getpid()}")
                    with open(cver_tmp, "w", encoding="utf-8") as cvf:
                        cvf.write(f"{new_ver}\n")
                    os.replace(cver_tmp, os.path.join(cur_dir, "VERSION"))
                except Exception:
                    pass

            clear_pending_update_for_version(new_ver)
            report(f"Đã cập nhật xong lên v{new_ver}!", 100)
            return True, f"Đã cập nhật thành công lên MausShot v{new_ver}!", False

        if sys.platform == "win32":
            extract_dir = os.path.join(work_dir, "extracted")
            os.makedirs(extract_dir, exist_ok=True)
            with zipfile.ZipFile(pkg_path, "r") as zf:
                zf.extractall(extract_dir)
            new_exe = ""
            for root_d, _dirs, files in os.walk(extract_dir):
                for fn in files:
                    if fn.lower() == "mausshot.exe":
                        new_exe = os.path.join(root_d, fn)
                        break
            if not new_exe:
                return False, "Gói cập nhật Windows không chứa MausShot.exe.", False

            if getattr(sys, "frozen", False):
                target_exe = os.path.abspath(sys.executable)
            else:
                local_app = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
                target_exe = os.path.join(local_app, "Programs", "MausShot", "MausShot.exe")
            os.makedirs(os.path.dirname(target_exe), exist_ok=True)

            ps_script = os.path.join(work_dir, "apply_update.ps1")
            cur_pid = os.getpid()
            with open(ps_script, "w", encoding="utf-8") as pf:
                pf.write(
                    "$ErrorActionPreference = 'SilentlyContinue'\n"
                    f"$OldPid = {cur_pid}\n"
                    "for ($i = 0; $i -lt 60; $i++) {\n"
                    "  if (-not (Get-Process -Id $OldPid -ErrorAction SilentlyContinue)) { break }\n"
                    "  Start-Sleep -Milliseconds 250\n"
                    "}\n"
                    "Get-Process -Name 'MausShot' -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue\n"
                    "Start-Sleep -Milliseconds 300\n"
                    f"$Src = '{new_exe.replace(chr(39), chr(39)*2)}'\n"
                    f"$Dst = '{target_exe.replace(chr(39), chr(39)*2)}'\n"
                    "for ($r = 0; $r -lt 12; $r++) {\n"
                    "  Copy-Item -Path $Src -Destination $Dst -Force\n"
                    "  if ($?) { break }\n"
                    "  Start-Sleep -Milliseconds 300\n"
                    "}\n"
                    f"Start-Process -FilePath $Dst -ArgumentList '--tray','--just-updated','{new_ver}'\n"
                    "Start-Sleep -Seconds 1\n"
                    f"Remove-Item -Path '{work_dir.replace(chr(39), chr(39)*2)}' -Recurse -Force\n"
                )
            clear_pending_update_for_version(new_ver)
            keep_work_dir = True
            spawn_detached(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-WindowStyle",
                    "Hidden",
                    "-File",
                    ps_script,
                ]
            )
            report(f"Đã tải xong v{new_ver}, đang khởi động lại...", 100)
            return True, f"Đã cập nhật lên v{new_ver} — MausShot đang tự khởi động lại.", True

        if sys.platform == "darwin":
            extract_dir = os.path.join(work_dir, "extracted")
            os.makedirs(extract_dir, exist_ok=True)
            res = subprocess.run(["ditto", "-x", "-k", pkg_path, extract_dir], capture_output=True)
            if res.returncode != 0:
                with zipfile.ZipFile(pkg_path, "r") as zf:
                    zf.extractall(extract_dir)
            new_app = os.path.join(extract_dir, "MausShot.app")
            if not os.path.isdir(new_app):
                for root_d, dirs, _files in os.walk(extract_dir):
                    if "MausShot.app" in dirs:
                        new_app = os.path.join(root_d, "MausShot.app")
                        break
            if not os.path.isdir(new_app):
                return False, "Gói cập nhật macOS không chứa MausShot.app.", False

            target_app = "/Applications/MausShot.app"
            exe_abs = os.path.abspath(sys.executable)
            if ".app/Contents/MacOS/" in exe_abs:
                target_app = exe_abs.split(".app/Contents/MacOS/", 1)[0] + ".app"

            sh_script = os.path.join(work_dir, "apply_update.sh")
            cur_pid = os.getpid()
            with open(sh_script, "w", encoding="utf-8") as sf:
                sf.write(
                    "#!/usr/bin/env bash\n"
                    f"OLD_PID={cur_pid}\n"
                    "for _ in $(seq 1 60); do\n"
                    '  kill -0 "$OLD_PID" 2>/dev/null || break\n'
                    "  sleep 0.25\n"
                    "done\n"
                    "pkill -x MausShot 2>/dev/null || true\n"
                    "sleep 0.3\n"
                    f'TARGET_APP="{target_app}"\n'
                    f'NEW_APP="{new_app}"\n'
                    'BACKUP_APP="${TARGET_APP}.old.$$"\n'
                    'if [ -d "$TARGET_APP" ]; then mv "$TARGET_APP" "$BACKUP_APP" || exit 1; fi\n'
                    'if ditto "$NEW_APP" "$TARGET_APP"; then\n'
                    '  rm -rf "$BACKUP_APP"\n'
                    '  xattr -dr com.apple.quarantine "$TARGET_APP" 2>/dev/null || true\n'
                    f'  open "$TARGET_APP" --args --just-updated "{new_ver}"\n'
                    "else\n"
                    '  [ -d "$BACKUP_APP" ] && mv "$BACKUP_APP" "$TARGET_APP"\n'
                    "fi\n"
                    f'rm -rf "{work_dir}"\n'
                )
            os.chmod(sh_script, 0o755)
            clear_pending_update_for_version(new_ver)
            keep_work_dir = True
            spawn_detached(["/bin/bash", sh_script])
            report(f"Đã tải xong v{new_ver}, đang khởi động lại...", 100)
            return True, f"Đã cập nhật lên v{new_ver} — MausShot đang tự khởi động lại.", True

        return False, f"Chưa hỗ trợ tự cập nhật trên nền tảng {sys.platform}.", False
    except Exception as e:
        return False, f"Lỗi cập nhật: {e}", False
    finally:
        if not keep_work_dir:
            shutil.rmtree(work_dir, ignore_errors=True)


def setup_linux_update_timer(mausshot_cmd: str = "") -> bool:
    """Install a lightweight systemd --user timer on Linux to check for updates every 6 hours."""
    if not sys.platform.startswith("linux") or not shutil.which("systemctl"):
        return False
    try:
        real_home = os.path.expanduser("~")
        if not mausshot_cmd:
            mausshot_cmd = shutil.which("mausshot") or "/usr/bin/mausshot"
        if not os.path.exists(mausshot_cmd):
            return False

        unit_dir = os.path.join(real_home, ".config", "systemd", "user")
        os.makedirs(unit_dir, exist_ok=True)
        svc_path = os.path.join(unit_dir, "mausshot-update-check.service")
        tmr_path = os.path.join(unit_dir, "mausshot-update-check.timer")

        with open(svc_path, "w", encoding="utf-8") as sf:
            sf.write(
                "[Unit]\n"
                "Description=MausShot background release check\n"
                "After=network-online.target\n\n"
                "[Service]\n"
                "Type=oneshot\n"
                f"ExecStart={mausshot_cmd} --bg-check-update\n"
            )
        with open(tmr_path, "w", encoding="utf-8") as tf:
            tf.write(
                "[Unit]\n"
                "Description=Check for MausShot updates every 6 hours\n\n"
                "[Timer]\n"
                "OnStartupSec=3min\n"
                "OnUnitActiveSec=6h\n"
                "Persistent=true\n\n"
                "[Install]\n"
                "WantedBy=timers.target\n"
            )
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(
            ["systemctl", "--user", "enable", "--now", "mausshot-update-check.timer"],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except Exception:
        return False


class MausShotUpdateDialog(QWidget):
    """Sleek MausBot-style 1-click floating update card."""

    check_finished = pyqtSignal(dict)
    progress_changed = pyqtSignal(str, int)
    install_finished = pyqtSignal(bool, str, bool)

    def __init__(
        self,
        initial_update: dict | None = None,
        auto_install: bool = False,
        standalone: bool = True,
        on_restart_tray=None,
    ):
        super().__init__()
        self.update_info = initial_update
        self.auto_install = auto_install
        self.standalone = standalone
        self.on_restart_tray = on_restart_tray
        self._busy = False
        self._done_ok = False
        self._drag_offset = QPoint()

        self.setWindowTitle(f"Cập nhật {APP_NAME}")
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setFixedWidth(410)

        self.setStyleSheet(
            "QWidget#updCard { background-color: #181820; border: 1.3px solid rgba(168,85,247,0.55); border-radius: 13px; }"
            "QLabel { color: #f4f4fa; font-family: 'Sans Serif'; font-size: 12px; }"
            "QLabel#updTitle { color: #ffffff; font-size: 14px; font-weight: bold; }"
            "QLabel#updSub { color: rgba(244,244,250,0.72); font-size: 12px; }"
            "QLabel#updNotes { background: rgba(255,255,255,0.05); color: rgba(244,244,250,0.82); "
            "border-radius: 7px; padding: 7px 9px; font-size: 11px; }"
            "QLabel#updOk { color: #4ade80; font-size: 12px; font-weight: bold; }"
            "QLabel#updErr { color: #f87171; font-size: 12px; }"
            "QProgressBar { background: rgba(255,255,255,0.08); border: none; border-radius: 5px; height: 10px; text-align: center; color: transparent; }"
            "QProgressBar::chunk { background-color: #8b5cf6; border-radius: 5px; }"
            "QPushButton { background: rgba(255,255,255,0.09); color: #f4f4fa; border: none; border-radius: 7px; "
            "padding: 6px 13px; font-size: 12px; font-weight: bold; }"
            "QPushButton:hover { background: rgba(255,255,255,0.18); }"
            "QPushButton:disabled { color: rgba(255,255,255,0.38); background: rgba(255,255,255,0.05); }"
            "QPushButton#btnInstall { background: #7c3aed; color: #ffffff; }"
            "QPushButton#btnInstall:hover { background: #9333ea; }"
            "QPushButton#btnCloseX { background: transparent; color: rgba(244,244,250,0.62); padding: 3px 7px; font-size: 13px; }"
            "QPushButton#btnCloseX:hover { background: rgba(255,255,255,0.12); color: #ffffff; }"
        )

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.card = QWidget(self)
        self.card.setObjectName("updCard")
        self.card.setAttribute(Qt.WA_StyledBackground, True)
        outer.addWidget(self.card)

        lay = QVBoxLayout(self.card)
        lay.setContentsMargins(15, 13, 15, 14)
        lay.setSpacing(10)

        top_row = QHBoxLayout()
        top_row.setSpacing(8)
        self.lbl_title = QLabel(f"⬆ Cập nhật {APP_NAME}")
        self.lbl_title.setObjectName("updTitle")
        top_row.addWidget(self.lbl_title, 1)

        self.btn_x = QPushButton("✕")
        self.btn_x.setObjectName("btnCloseX")
        self.btn_x.setCursor(Qt.PointingHandCursor)
        self.btn_x.clicked.connect(self._close_card)
        top_row.addWidget(self.btn_x)
        lay.addLayout(top_row)

        self.lbl_sub = QLabel("Đang kiểm tra phiên bản mới nhất trên GitHub...")
        self.lbl_sub.setObjectName("updSub")
        self.lbl_sub.setWordWrap(True)
        lay.addWidget(self.lbl_sub)

        self.lbl_notes = QLabel("")
        self.lbl_notes.setObjectName("updNotes")
        self.lbl_notes.setWordWrap(True)
        self.lbl_notes.hide()
        lay.addWidget(self.lbl_notes)

        self.progress = QProgressBar()
        self.progress.setFixedHeight(8)
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.hide()
        lay.addWidget(self.progress)

        self.lbl_status = QLabel("")
        self.lbl_status.setWordWrap(True)
        self.lbl_status.hide()
        lay.addWidget(self.lbl_status)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        btn_row.addStretch(1)

        self.btn_later = QPushButton("Để sau")
        self.btn_later.setCursor(Qt.PointingHandCursor)
        self.btn_later.clicked.connect(self._close_card)
        btn_row.addWidget(self.btn_later)

        self.btn_primary = QPushButton("⬆ Cập nhật ngay")
        self.btn_primary.setObjectName("btnInstall")
        self.btn_primary.setCursor(Qt.PointingHandCursor)
        self.btn_primary.clicked.connect(self._on_primary_clicked)
        btn_row.addWidget(self.btn_primary)
        lay.addLayout(btn_row)

        self.check_finished.connect(self._on_check_done)
        self.progress_changed.connect(self._on_progress)
        self.install_finished.connect(self._on_install_done)

        self._center_on_screen()

        if self.update_info and self.update_info.get("asset_url"):
            self._populate_update_info(self.update_info)
            if self.auto_install:
                QTimer.singleShot(80, self.start_install)
        else:
            self._start_online_check()

    def _center_on_screen(self) -> None:
        self.adjustSize()
        scr = QGuiApplication.screenAt(QGuiApplication.primaryScreen().geometry().center()) if QGuiApplication.primaryScreen() else None
        if scr is None:
            scr = QGuiApplication.primaryScreen()
        if scr is not None:
            ag = scr.availableGeometry()
            self.move(ag.x() + (ag.width() - self.width()) // 2, ag.y() + (ag.height() - max(180, self.height())) // 3)

    def _sync_card_height(self) -> None:
        self.card.layout().activate()
        self.card.adjustSize()
        if self.layout() is not None:
            self.layout().activate()
        self.adjustSize()

    def _populate_update_info(self, info: dict) -> None:
        new_ver = info.get("latest_version", "")
        self.lbl_title.setText(f"⬆ Đã có {APP_NAME} v{new_ver}")
        self.lbl_sub.setText(f"Phiên bản hiện tại: v{APP_VERSION}  →  Bản mới: v{new_ver}")
        notes = (info.get("release_notes") or "").strip()
        if notes:
            lines = [ln.strip() for ln in notes.splitlines() if ln.strip()][:4]
            preview = "\n".join(lines)
            if len(preview) > 240:
                preview = preview[:237] + "..."
            self.lbl_notes.setText(preview)
            self.lbl_notes.show()
        self.btn_primary.setText(f"⬆ Cập nhật lên v{new_ver}")
        self.btn_primary.setEnabled(True)
        self.btn_primary.show()
        self._sync_card_height()

    def _start_online_check(self) -> None:
        self._busy = True
        self.btn_primary.setEnabled(False)
        self.lbl_sub.setText("Đang kiểm tra bản mới trên GitHub Releases...")
        self.progress.setRange(0, 0)
        self.progress.show()

        def worker() -> None:
            res = check_for_update_online(notify_if_new=False)
            self.check_finished.emit(res)

        threading.Thread(target=worker, daemon=True).start()

    def _on_check_done(self, res: dict) -> None:
        self._busy = False
        self.progress.setRange(0, 100)
        self.progress.hide()
        if not res.get("ok"):
            self.lbl_title.setText(f"Không kiểm tra được cập nhật")
            self.lbl_sub.setText(str(res.get("error") or "Lỗi kết nối mạng."))
            self.btn_primary.setText("Thử lại")
            self.btn_primary.setEnabled(True)
            self._sync_card_height()
            return

        if res.get("has_update"):
            self.update_info = res
            self._populate_update_info(res)
            if self.auto_install:
                QTimer.singleShot(60, self.start_install)
        else:
            self.lbl_title.setText(f"✓ {APP_NAME} đang ở bản mới nhất")
            if res.get("pending_asset"):
                self.lbl_sub.setText(
                    f"Bản v{res.get('latest_version')} vừa phát hành, gói cho hệ điều hành này đang được GitHub đóng gói. Thử lại sau ít phút."
                )
            else:
                self.lbl_sub.setText(f"Bạn đang dùng phiên bản mới nhất (v{APP_VERSION}).")
            self.btn_primary.hide()
            self.btn_later.setText("Đóng")
            self._sync_card_height()

    def _on_primary_clicked(self) -> None:
        if self._busy:
            return
        if self._done_ok:
            spawn_detached(self_command("--capture"))
            self._close_card()
            return
        if not self.update_info or not self.update_info.get("asset_url"):
            self._start_online_check()
            return
        self.start_install()

    def start_install(self) -> None:
        if self._busy or not self.update_info:
            return
        self._busy = True
        self.btn_primary.setEnabled(False)
        self.btn_later.setEnabled(False)
        self.btn_x.setEnabled(False)
        self.progress.setRange(0, 100)
        self.progress.setValue(5)
        self.progress.show()
        self.lbl_status.setObjectName("updSub")
        self.lbl_status.setStyleSheet("color: #d8b4fe; font-size: 11px;")
        self.lbl_status.setText("Đang bắt đầu tải gói cập nhật...")
        self.lbl_status.show()
        self._sync_card_height()

        info_copy = dict(self.update_info)

        def worker() -> None:
            ok, msg, need_exit = perform_update_install(
                info_copy,
                status_cb=lambda text, pct: self.progress_changed.emit(text, pct),
            )
            self.install_finished.emit(ok, msg, need_exit)

        threading.Thread(target=worker, daemon=True).start()

    def _on_progress(self, text: str, pct: int) -> None:
        self.progress.setValue(max(0, min(100, pct)))
        self.lbl_status.setText(text)

    def _on_install_done(self, ok: bool, msg: str, need_exit: bool) -> None:
        self._busy = False
        self.btn_later.setEnabled(True)
        self.btn_x.setEnabled(True)
        new_ver = str((self.update_info or {}).get("latest_version", "")).lstrip("vV")

        if ok:
            self._done_ok = True
            self.lbl_title.setText(f"✓ Đã lên {APP_NAME} v{new_ver}")
            self.progress.setValue(100)
            self.lbl_status.setStyleSheet("color: #4ade80; font-size: 12px; font-weight: bold;")
            self.lbl_status.setText(f"✓ {msg}")
            self.lbl_status.show()
            if need_exit:
                QTimer.singleShot(450, QApplication.quit)
                return
            # On Linux: if a background tray daemon is running, restart it into the new version seamlessly.
            if self.on_restart_tray is not None:
                QTimer.singleShot(350, lambda: self.on_restart_tray(new_ver))
                return
            if send_ipc_command("quit"):
                QTimer.singleShot(300, lambda: spawn_detached(self_command("--tray", "--just-updated", new_ver)))
            self.lbl_sub.setText(f"Lần bấm PrtSc kế tiếp sẽ chạy ngay {APP_NAME} v{new_ver}.")
            self.btn_primary.setText("Chụp thử ngay")
            self.btn_primary.setEnabled(True)
            self.btn_primary.show()
            self.btn_later.setText("Đóng")
            self._sync_card_height()
        else:
            self.lbl_status.setStyleSheet("color: #f87171; font-size: 12px;")
            self.lbl_status.setText(f"✕ {msg}")
            self.lbl_status.show()
            self.btn_primary.setText("Thử lại")
            self.btn_primary.setEnabled(True)
            self.btn_primary.show()
            self.btn_later.setText("Đóng")
            self._sync_card_height()

    def _close_card(self) -> None:
        if self._busy:
            return
        self.hide()
        if self.standalone:
            QApplication.quit()
        else:
            self.deleteLater()

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key_Escape and not self._busy:
            self._close_card()
        elif event.key() in (Qt.Key_Return, Qt.Key_Enter) and not self._busy and self.btn_primary.isVisible():
            self._on_primary_clicked()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self._drag_offset = event.globalPos() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, event) -> None:
        if event.buttons() & Qt.LeftButton and not self._drag_offset.isNull():
            self.move(event.globalPos() - self._drag_offset)


def run_update_gui(auto_install: bool = False) -> None:
    app = QApplication(sys.argv)
    app.setWindowIcon(build_app_icon())
    cached = get_cached_pending_update(ignore_dismissed=True)
    dlg = MausShotUpdateDialog(initial_update=cached, auto_install=auto_install, standalone=True)
    dlg.show()
    dlg.raise_()
    dlg.activateWindow()
    app.exec_()


def run_update_cli(check_only: bool = False) -> int:
    print(f"==> Đang kiểm tra cập nhật cho {APP_NAME} v{APP_VERSION}...")
    res = check_for_update_online(notify_if_new=False)
    if not res.get("ok"):
        print(f"Lỗi kiểm tra cập nhật: {res.get('error')}", file=sys.stderr)
        return 1
    if not res.get("has_update"):
        if res.get("pending_asset"):
            print(f"Bản v{res.get('latest_version')} vừa lên nhưng gói cho hệ điều hành này đang được build.")
        else:
            print(f"✓ {APP_NAME} v{APP_VERSION} đang là bản mới nhất.")
        return 0

    new_ver = res["latest_version"]
    print(f"⬆ Phát hiện bản mới: v{new_ver} ({res.get('asset_name')})")
    if check_only:
        print(f"Chạy 'mausshot --update' để cập nhật ngay (hoặc xem: {res.get('html_url')}).")
        return 0

    def cli_status(msg: str, pct: int) -> None:
        print(f"  [{pct:3d}%] {msg}")

    ok, msg, _need_exit = perform_update_install(res, status_cb=cli_status)
    if ok:
        print(f"✓ {msg}")
        return 0
    print(f"✕ {msg}", file=sys.stderr)
    return 1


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
    update_checked = pyqtSignal(dict)

    def __init__(self, app: QApplication, just_updated_ver: str = ""):
        super().__init__()
        self.app = app
        self.overlay: MausShotOverlay | None = None
        self.update_dialog: MausShotUpdateDialog | None = None
        self.pending_update: dict | None = get_cached_pending_update(ignore_dismissed=True)
        self.capturing = False
        self.win_filter: WinHotKeyFilter | None = None
        self.pynput_mgr: PynputHotKeyManager | None = None

        self.tray = QSystemTrayIcon(build_app_icon(), app)
        self.tray.setToolTip(f"{APP_NAME} v{APP_VERSION} — Bấm để chụp màn hình")
        self.tray.activated.connect(self._on_tray_activated)
        self.update_checked.connect(self._on_bg_update_checked)

        self._setup_hotkeys()
        self._build_menu()
        self._refresh_update_menu_state()
        self.tray.show()

        self.ipc_server = QLocalServer(self)
        QLocalServer.removeServer(IPC_SERVER_NAME)
        if self.ipc_server.listen(IPC_SERVER_NAME):
            self.ipc_server.newConnection.connect(self._on_ipc_connection)

        self.update_timer = QTimer(self)
        self.update_timer.timeout.connect(self._trigger_bg_update_check)
        self.update_timer.start(UPDATE_CHECK_INTERVAL_SEC * 1000)
        QTimer.singleShot(2500, self._trigger_bg_update_check)

        if just_updated_ver:
            clear_pending_update_for_version(just_updated_ver)
            self.tray.showMessage(
                APP_NAME,
                f"Đã cập nhật thành công lên MausShot v{just_updated_ver}!",
                QSystemTrayIcon.Information,
                4000,
            )
        else:
            hotkey_text = " / ".join(self.active_labels) if self.active_labels else "Bấm icon ở khay hệ thống"
            self.tray.showMessage(
                APP_NAME,
                f"Đang chạy nền (v{APP_VERSION}). Phím tắt: {hotkey_text}",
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
        self.act_update_now = QAction("⬆ Cập nhật ngay...", menu)
        self.act_update_now.setVisible(False)
        self.act_update_now.triggered.connect(lambda: self._open_update_dialog(auto_install=True))
        menu.addAction(self.act_update_now)

        self.sep_update_top = menu.addSeparator()
        self.sep_update_top.setVisible(False)

        act_capture = QAction("Chụp màn hình ngay", menu)
        act_capture.triggered.connect(lambda: QTimer.singleShot(180, lambda: self.start_capture(False)))
        menu.addAction(act_capture)

        act_record = QAction("Quay video màn hình", menu)
        act_record.triggered.connect(lambda: QTimer.singleShot(180, lambda: self.start_capture(True)))
        menu.addAction(act_record)

        hotkey_str = " / ".join(self.active_labels) if self.active_labels else "Chưa bật phím tắt"
        act_hk = QAction(f"Phím tắt: {hotkey_str}", menu)
        act_hk.setEnabled(False)
        menu.addAction(act_hk)

        menu.addSeparator()

        act_chk_upd = QAction(f"Kiểm tra cập nhật... (v{APP_VERSION})", menu)
        act_chk_upd.triggered.connect(lambda: self._open_update_dialog(auto_install=False))
        menu.addAction(act_chk_upd)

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

    def _refresh_update_menu_state(self) -> None:
        if self.pending_update and is_newer_version(str(self.pending_update.get("latest_version", "")), APP_VERSION):
            ver = self.pending_update["latest_version"]
            self.act_update_now.setText(f"⬆ Cập nhật lên v{ver} ngay...")
            self.act_update_now.setVisible(True)
            self.sep_update_top.setVisible(True)
            self.tray.setToolTip(f"{APP_NAME} v{APP_VERSION} — Đã có bản mới v{ver}!")
        else:
            self.act_update_now.setVisible(False)
            self.sep_update_top.setVisible(False)
            self.tray.setToolTip(f"{APP_NAME} v{APP_VERSION} — Bấm để chụp màn hình")

    def _trigger_bg_update_check(self) -> None:
        if os.environ.get("MAUSSHOT_DISABLE_AUTO_CHECK", "") == "1":
            return

        def worker() -> None:
            res = check_for_update_online(notify_if_new=False)
            self.update_checked.emit(res)

        threading.Thread(target=worker, daemon=True).start()

    def _on_bg_update_checked(self, res: dict) -> None:
        if not res.get("ok"):
            return
        if res.get("has_update"):
            ver = str(res.get("latest_version", ""))
            state = _read_update_state()
            already_notified = str(state.get("notified_version", "")) == ver
            self.pending_update = res
            self._refresh_update_menu_state()
            if not already_notified:
                state["notified_version"] = ver
                _write_update_state(state)
                self.tray.showMessage(
                    APP_NAME,
                    f"Đã có bản mới v{ver} — Mở menu khay hệ thống để cập nhật 1 bấm!",
                    QSystemTrayIcon.Information,
                    5000,
                )
        else:
            self.pending_update = None
            self._refresh_update_menu_state()

    def _open_update_dialog(self, auto_install: bool = False) -> None:
        if self.update_dialog is not None and self.update_dialog.isVisible():
            self.update_dialog.raise_()
            self.update_dialog.activateWindow()
            return
        init_info = self.pending_update if (auto_install and self.pending_update) else None
        self.update_dialog = MausShotUpdateDialog(
            initial_update=init_info,
            auto_install=auto_install,
            standalone=False,
            on_restart_tray=self._restart_tray_after_linux_update,
        )
        self.update_dialog.show()
        self.update_dialog.raise_()
        self.update_dialog.activateWindow()

    def _restart_tray_after_linux_update(self, new_ver: str) -> None:
        spawn_detached(self_command("--tray", "--just-updated", new_ver))
        self.quit_tray()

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
                if "quit" in data:
                    QTimer.singleShot(20, self.quit_tray)
                elif "record" in data:
                    QTimer.singleShot(20, lambda: self.trigger_capture(True))
                elif "capture" in data:
                    QTimer.singleShot(20, lambda: self.trigger_capture(False))
            sock.disconnectFromServer()

    def trigger_capture(self, record_mode: bool = False) -> None:
        if self.capturing or self.overlay is not None:
            if self.overlay is not None:
                self.overlay._ensure_focus()
            return
        self.start_capture(record_mode=record_mode)

    def start_capture(self, record_mode: bool = False) -> None:
        if self.capturing or self.overlay is not None:
            return
        self.capturing = True
        full_pixmap, vgeom, monitors = capture_virtual_desktop(self.app)
        if full_pixmap.isNull():
            self.capturing = False
            notify(APP_NAME, "Không chụp được màn hình.")
            return
        self.overlay = MausShotOverlay(
            full_pixmap, vgeom, monitors, on_done=self._on_overlay_done, record_mode=record_mode
        )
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


def run_annotate_image(img_path: str, delete_after: bool = False) -> None:
    """Open an existing image file centered inside MausShotOverlay for annotation/pin/upload."""
    app = QApplication(sys.argv)
    app.setWindowIcon(build_app_icon())

    src_pm = QPixmap(img_path)
    if delete_after:
        try:
            os.remove(img_path)
        except OSError:
            pass
    if src_pm.isNull():
        notify(APP_NAME, f"Không mở được ảnh để chú thích: {img_path}")
        sys.exit(1)

    full_pm, vgeom, monitors = capture_virtual_desktop(app)
    primary = app.primaryScreen()
    if full_pm.isNull() or vgeom.isEmpty():
        sg = primary.geometry() if primary else QRect(0, 0, 1920, 1080)
        vgeom = sg
        monitors = [QRect(0, 0, sg.width(), sg.height())]
        full_pm = QPixmap(sg.size())
        full_pm.fill(QColor("#111118"))

    from PyQt5.QtGui import QCursor
    cur_scr = QGuiApplication.screenAt(QCursor.pos()) or primary
    if cur_scr is not None:
        sg = cur_scr.geometry()
        mon_rect = QRect(sg.x() - vgeom.x(), sg.y() - vgeom.y(), sg.width(), sg.height())
    else:
        mon_rect = monitors[0] if monitors else QRect(0, 0, vgeom.width(), vgeom.height())

    avail_w = max(240, int(mon_rect.width() * 0.78))
    avail_h = max(320, int(mon_rect.height() * 0.80))
    disp_pm = src_pm
    if disp_pm.width() > avail_w or disp_pm.height() > avail_h:
        disp_pm = disp_pm.scaled(avail_w, avail_h, Qt.KeepAspectRatio, Qt.SmoothTransformation)

    px = mon_rect.x() + (mon_rect.width() - disp_pm.width()) // 2
    py = mon_rect.y() + (mon_rect.height() - disp_pm.height()) // 2

    canvas = QPixmap(full_pm)
    canvas.setDevicePixelRatio(1.0)
    painter = QPainter(canvas)
    painter.fillRect(0, 0, canvas.width(), canvas.height(), QColor(10, 10, 16, 175))
    painter.setPen(QPen(QColor(168, 85, 247, 150), 2))
    painter.drawRect(px - 2, py - 2, disp_pm.width() + 3, disp_pm.height() + 3)
    painter.drawPixmap(px, py, disp_pm)
    painter.end()

    overlay = MausShotOverlay(canvas, vgeom, monitors, record_mode=False)
    overlay.sel = QRectF(float(px), float(py), float(disp_pm.width()), float(disp_pm.height()))
    overlay.has_selection = True
    overlay.setCursor(Qt.ArrowCursor)

    def handle_signal(_signum, _frame) -> None:
        overlay.close_app()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)
    sig_pump = QTimer()
    sig_pump.timeout.connect(lambda: None)
    sig_pump.start(150)

    show_overlay_for_platform(overlay)
    app.exec_()


def run_capture_once(record_mode: bool = False) -> None:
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

    overlay = MausShotOverlay(full_pixmap, vgeom, monitors, record_mode=record_mode)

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


def run_tray_mode(just_updated_ver: str = "") -> None:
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

    tray_app = MausShotTrayApp(app, just_updated_ver=just_updated_ver)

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
    parser.add_argument("--serve-text", metavar="TEXT", help="Internal text clipboard server")
    parser.add_argument("--pin", metavar="PNG", help="Show pinned floating screenshot")
    parser.add_argument("--upload", metavar="PNG", help="Upload screenshot and copy link")
    parser.add_argument("--upload-file", metavar="FILE", help="Upload video/image file without deleting it")
    parser.add_argument("--record", action="store_true", help="Open selection overlay in video recording mode")
    parser.add_argument("--annotate", metavar="PNG", help="Open an existing image in the annotation overlay")
    parser.add_argument("--annotate-temp", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--mirror", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--mirror-device", metavar="SERIAL", default="", help=argparse.SUPPRESS)
    parser.add_argument(
        "--record-region",
        nargs=4,
        type=int,
        metavar=("X", "Y", "W", "H"),
        help="Open floating recorder bar for a screen region",
    )
    parser.add_argument(
        "--wayland-portal-recorder",
        nargs="+",
        metavar="ARG",
        help=argparse.SUPPRESS,
    )
    parser.add_argument("--auto-start", action="store_true", help="Start recording immediately with --record-region")
    parser.add_argument("--tray", action="store_true", help="Run in background system tray with global hotkeys")
    parser.add_argument("--capture", action="store_true", help="Capture screen immediately")
    parser.add_argument("--setup-hotkey", action="store_true", help="Bind PrtSc key on GNOME desktop (Linux)")
    parser.add_argument("--autostart", choices=("on", "off"), help="Enable or disable login autostart")
    parser.add_argument("--check-update", action="store_true", help="Check GitHub Releases for a newer MausShot version")
    parser.add_argument("--update", action="store_true", help="Download, verify SHA-256, and install the latest MausShot release")
    parser.add_argument("--update-gui", action="store_true", help="Open the floating 1-click MausShot update card")
    parser.add_argument("--auto-install", action="store_true", help="Start downloading immediately when opening --update-gui")
    parser.add_argument("--bg-check-update", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--just-updated", metavar="VER", default="", help=argparse.SUPPRESS)
    parser.add_argument("--version", action="store_true", help="Print MausShot version")
    args = parser.parse_args()

    if args.version:
        print(f"{APP_NAME} {APP_VERSION}")
        return

    if args.bg_check_update:
        check_for_update_online(notify_if_new=True)
        return
    if args.check_update:
        sys.exit(run_update_cli(check_only=True))
    if args.update:
        sys.exit(run_update_cli(check_only=False))
    if args.update_gui:
        run_update_gui(auto_install=args.auto_install)
        return

    if args.serve_clipboard:
        run_clipboard_server(args.serve_clipboard)
        return
    if args.serve_text is not None:
        run_text_clipboard_server(args.serve_text)
        return
    if args.pin:
        run_pin_window(args.pin)
        return
    if args.upload:
        run_upload(args.upload, delete_after=True)
        return
    if args.upload_file:
        run_upload(args.upload_file, delete_after=False)
        return
    if args.wayland_portal_recorder:
        vals = [int(v) for v in args.wayland_portal_recorder]
        rx, ry, rw, rh, rfps = vals[0], vals[1], vals[2], vals[3], vals[4]
        sw = vals[5] if len(vals) > 5 else 0
        sh = vals[6] if len(vals) > 6 else 0
        run_wayland_portal_recorder(rx, ry, rw, rh, rfps, sw, sh)
        return
    if args.record_region:
        rx, ry, rw, rh = args.record_region
        run_record_region(rx, ry, rw, rh, auto_start=args.auto_start)
        return
    if args.setup_hotkey:
        ok, msg = setup_gnome_keybind()
        print(msg)
        sys.exit(0 if ok else 1)
    if args.autostart:
        ok, msg = set_autostart(args.autostart == "on")
        print(msg)
        sys.exit(0 if ok else 1)

    if args.record:
        if send_ipc_command("record"):
            return
        run_capture_once(record_mode=True)
        return

    if args.annotate:
        run_annotate_image(args.annotate, delete_after=args.annotate_temp)
        return

    if args.mirror or args.mirror_device:
        mm_bin = shutil.which("mausmirror")
        if mm_bin:
            cmd = [mm_bin] + (["--device", args.mirror_device] if args.mirror_device else [])
            spawn_detached(cmd)
            return
        notify(APP_NAME, "MausMirror đã tách thành app riêng (`mausmirror` — github.com/hathai2k2/mausmirror).")
        return

    if args.capture:
        # If tray is already running, trigger it via IPC for instant capture
        if send_ipc_capture():
            return
        run_capture_once()
        return

    if args.tray:
        run_tray_mode(just_updated_ver=args.just_updated)
        return

    # Default behavior:
    # - If a tray daemon is already running, trigger capture immediately.
    # - On Windows & macOS, launch into the background System Tray (Lightshot-style).
    # - On Linux, capture immediately (optimal for OS PrtSc keybinds).
    if send_ipc_capture():
        return

    if sys.platform in ("win32", "darwin"):
        run_tray_mode(just_updated_ver=args.just_updated)
    else:
        run_capture_once()


if __name__ == "__main__":
    main()
