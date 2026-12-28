#!/usr/bin/env python3
"""MausMirror - Android QR Wireless Pairing, Scrcpy v5.x Mirroring & MausShot Dock."""

from __future__ import annotations

import ctypes
import datetime
import getpass
import hashlib
import json
import os
import platform
import random
import re
import shutil
import socket
import string
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
import uuid
import zipfile
from typing import Callable

SCRCPY_RELEASES_API = "https://api.github.com/repos/Genymobile/scrcpy/releases/latest"
MIN_SCRCPY_MAJOR_MINOR = (2, 4)  # Android 14+ & audio require scrcpy >= 2.4 (Ubuntu apt 1.25 crashes on Android 14+)

_USER_TAG = re.sub(r"[^a-zA-Z0-9_.-]", "_", getpass.getuser() or str(os.getuid() if hasattr(os, "getuid") else "user"))


def _runtime_base_dir() -> str:
    env_dir = os.environ.get("MAUSSHOT_RUNTIME_DIR", "").strip()
    if env_dir:
        return env_dir
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return os.path.join(base, "MausShot", "runtime")
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/MausShot/runtime")
    xdg_data = os.environ.get("XDG_DATA_HOME", "").strip() or os.path.expanduser("~/.local/share")
    return os.path.join(xdg_data, "mausshot-runtime")


def _config_dir() -> str:
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
        return os.path.join(base, "MausShot")
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/MausShot")
    xdg_cfg = os.environ.get("XDG_CONFIG_HOME", "").strip() or os.path.expanduser("~/.config")
    return os.path.join(xdg_cfg, "mausshot")


KNOWN_DEVICES_PATH = os.path.join(_config_dir(), "mirror_devices.json")


def _subproc_kwargs() -> dict:
    kw: dict = {}
    if sys.platform == "win32":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return kw


# ==============================================================================
# 1. Pure-Python ISO/IEC 18004 QR Code Matrix Encoder (Byte mode, EC Level M)
#    Zero external dependencies — renders crisp vector QR via PyQt5 QPainter.
# ==============================================================================

# Version 1..6 parameters for Error Correction Level M:
# (total_codewords, ec_codewords_per_block, num_blocks_group1, data_cw_group1, num_blocks_group2, data_cw_group2, alignment_centers)
_QR_VER_M: dict[int, tuple[int, int, int, int, int, int, tuple[int, ...]]] = {
    1: (26, 10, 1, 16, 0, 0, ()),
    2: (44, 16, 1, 28, 0, 0, (6, 18)),
    3: (70, 26, 1, 44, 0, 0, (6, 22)),
    4: (100, 18, 2, 32, 0, 0, (6, 26)),
    5: (134, 24, 2, 43, 0, 0, (6, 30)),
    6: (172, 16, 4, 27, 0, 0, (6, 34)),
}

_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i] = _x
    _GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator_poly(degree: int) -> list[int]:
    poly = [1]
    for i in range(degree):
        nxt = [0] * (len(poly) + 1)
        root = _GF_EXP[i]
        for j, coeff in enumerate(poly):
            nxt[j] ^= coeff
            nxt[j + 1] ^= _gf_mul(coeff, root)
        poly = nxt
    return poly


def _rs_encode(data: list[int], ec_len: int) -> list[int]:
    gen = _rs_generator_poly(ec_len)
    rem = [0] * ec_len
    for byte in data:
        factor = byte ^ rem[0]
        rem = rem[1:] + [0]
        for i in range(ec_len):
            rem[i] ^= _gf_mul(gen[i + 1], factor)
    return rem


def _bch_format_bits(ec_level_bits: int, mask: int) -> int:
    data = ((ec_level_bits & 0x3) << 3) | (mask & 0x7)
    rem = data << 10
    for i in range(4, -1, -1):
        if rem & (1 << (i + 10)):
            rem ^= 0x537 << i
    return ((data << 10) | rem) ^ 0x5412


def encode_qr_matrix(text: str, quiet_zone: int = 2) -> list[list[bool]]:
    """Encode a UTF-8 string (up to 106 bytes) into a boolean QR matrix (True = dark module)."""
    payload = text.encode("utf-8")
    ver = 0
    for v, params in _QR_VER_M.items():
        cap = params[2] * params[3] + params[4] * params[5]
        # Byte mode header = 4 bits + 8 bits length = 12 bits -> max data = cap - 2 bytes
        if len(payload) + 2 <= cap:
            ver = v
            break
    if ver == 0:
        raise ValueError(f"Chuỗi QR quá dài ({len(payload)} bytes, tối đa 106 bytes).")

    total_cw, ec_cw, nb1, dc1, nb2, dc2, align_pos = _QR_VER_M[ver]
    total_data_cw = nb1 * dc1 + nb2 * dc2

    bits: list[int] = []

    def push_bits(val: int, length: int) -> None:
        for shift in range(length - 1, -1, -1):
            bits.append((val >> shift) & 1)

    push_bits(0b0100, 4)  # Byte mode
    push_bits(len(payload), 8)
    for b in payload:
        push_bits(b, 8)

    max_bits = total_data_cw * 8
    push_bits(0, min(4, max_bits - len(bits)))
    while len(bits) % 8 != 0:
        bits.append(0)

    data_bytes = [int("".join(str(b) for b in bits[i : i + 8]), 2) for i in range(0, len(bits), 8)]
    pad_seq = (0xEC, 0x11)
    p_idx = 0
    while len(data_bytes) < total_data_cw:
        data_bytes.append(pad_seq[p_idx % 2])
        p_idx += 1

    blocks_data: list[list[int]] = []
    blocks_ec: list[list[int]] = []
    pos = 0
    for _ in range(nb1):
        blk = data_bytes[pos : pos + dc1]
        pos += dc1
        blocks_data.append(blk)
        blocks_ec.append(_rs_encode(blk, ec_cw))
    for _ in range(nb2):
        blk = data_bytes[pos : pos + dc2]
        pos += dc2
        blocks_data.append(blk)
        blocks_ec.append(_rs_encode(blk, ec_cw))

    interleaved: list[int] = []
    max_dc = max(dc1, dc2)
    for i in range(max_dc):
        for blk in blocks_data:
            if i < len(blk):
                interleaved.append(blk[i])
    for i in range(ec_cw):
        for blk in blocks_ec:
            interleaved.append(blk[i])

    stream_bits: list[int] = []
    for cw in interleaved:
        for shift in range(7, -1, -1):
            stream_bits.append((cw >> shift) & 1)
    # Remainder bits for v2..6 = 7
    if ver >= 2:
        stream_bits.extend([0] * 7)

    size = 17 + 4 * ver
    grid: list[list[int]] = [[0] * size for _ in range(size)]
    is_func: list[list[bool]] = [[False] * size for _ in range(size)]

    def set_func(r: int, c: int, dark: bool) -> None:
        if 0 <= r < size and 0 <= c < size:
            grid[r][c] = 1 if dark else 0
            is_func[r][c] = True

    def place_finder(top: int, left: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = top + dr, left + dc
                if not (0 <= r < size and 0 <= c < size):
                    continue
                if 0 <= dr <= 6 and 0 <= dc <= 6:
                    dark = dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4)
                else:
                    dark = False
                set_func(r, c, dark)

    place_finder(0, 0)
    place_finder(0, size - 7)
    place_finder(size - 7, 0)

    for i in range(8, size - 8):
        set_func(6, i, i % 2 == 0)
        set_func(i, 6, i % 2 == 0)

    if align_pos:
        for ar in align_pos:
            for ac in align_pos:
                if (ar == 6 and ac == 6) or (ar == 6 and ac == size - 7) or (ar == size - 7 and ac == 6):
                    continue
                for dr in range(-2, 3):
                    for dc in range(-2, 3):
                        dark = max(abs(dr), abs(dc)) != 1
                        set_func(ar + dr, ac + dc, dark)

    # Reserve format info modules & dark module
    for i in range(9):
        if i != 6:
            set_func(8, i, False)
            set_func(i, 8, False)
    for i in range(8):
        set_func(8, size - 1 - i, False)
        set_func(size - 1 - i, 8, False)
    set_func(size - 8, 8, True)

    # Place data bits upward/downward in 2-column zig-zag
    bit_idx = 0
    upward = True
    col = size - 1
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for dc in (0, -1):
                c = col + dc
                if not is_func[r][c]:
                    val = stream_bits[bit_idx] if bit_idx < len(stream_bits) else 0
                    grid[r][c] = val
                    bit_idx += 1
        upward = not upward
        col -= 2

    def mask_fn(mask_id: int, r: int, c: int) -> bool:
        if mask_id == 0:
            return (r + c) % 2 == 0
        if mask_id == 1:
            return r % 2 == 0
        if mask_id == 2:
            return c % 3 == 0
        if mask_id == 3:
            return (r + c) % 3 == 0
        if mask_id == 4:
            return ((r // 2) + (c // 3)) % 2 == 0
        if mask_id == 5:
            return ((r * c) % 2 + (r * c) % 3) == 0
        if mask_id == 6:
            return (((r * c) % 2 + (r * c) % 3) % 2) == 0
        return (((r + c) % 2 + (r * c) % 3) % 2) == 0

    def write_format(mat: list[list[int]], mask_id: int) -> None:
        # Level M = 00 in QR format indicator
        fmt = _bch_format_bits(0b00, mask_id)
        bits_15 = [(fmt >> i) & 1 for i in range(15)]  # bit 0..14
        # Around top-left
        coords_tl = [
            (8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
            (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8),
        ]
        for idx, (r, c) in enumerate(coords_tl):
            mat[r][c] = bits_15[14 - idx]
        # Bottom-left + top-right
        for i in range(7):
            mat[size - 1 - i][8] = bits_15[14 - i]
        for i in range(8):
            mat[8][size - 8 + i] = bits_15[7 - i]

    def penalty(mat: list[list[int]]) -> int:
        score = 0
        # Rule 1: runs >= 5
        for r in range(size):
            run_val, run_len = mat[r][0], 1
            for c in range(1, size):
                if mat[r][c] == run_val:
                    run_len += 1
                else:
                    if run_len >= 5:
                        score += 3 + (run_len - 5)
                    run_val, run_len = mat[r][c], 1
            if run_len >= 5:
                score += 3 + (run_len - 5)
        for c in range(size):
            run_val, run_len = mat[0][c], 1
            for r in range(1, size):
                if mat[r][c] == run_val:
                    run_len += 1
                else:
                    if run_len >= 5:
                        score += 3 + (run_len - 5)
                    run_val, run_len = mat[r][c], 1
            if run_len >= 5:
                score += 3 + (run_len - 5)
        # Rule 2: 2x2 blocks
        for r in range(size - 1):
            for c in range(size - 1):
                v = mat[r][c]
                if mat[r][c + 1] == v and mat[r + 1][c] == v and mat[r + 1][c + 1] == v:
                    score += 3
        return score

    best_mat: list[list[int]] | None = None
    best_score = 10**9
    for m_id in range(8):
        cand = [row[:] for row in grid]
        for r in range(size):
            for c in range(size):
                if not is_func[r][c] and mask_fn(m_id, r, c):
                    cand[r][c] ^= 1
        write_format(cand, m_id)
        sc = penalty(cand)
        if sc < best_score:
            best_score = sc
            best_mat = cand

    assert best_mat is not None
    full_sz = size + quiet_zone * 2
    out: list[list[bool]] = [[False] * full_sz for _ in range(full_sz)]
    for r in range(size):
        for c in range(size):
            out[r + quiet_zone][c + quiet_zone] = bool(best_mat[r][c])
    return out


# ==============================================================================
# 2. Pure-Python UDP mDNS Fallback Listener (224.0.0.251:5353)
#    Supplements `adb mdns services` so QR pairing works even if adb openscreen
#    daemon is unavailable on a user's machine.
# ==============================================================================

class LightweightMdnsScanner:
    """Queries and parses _adb-tls-pairing._tcp.local. and _adb-tls-connect._tcp.local. over UDP 5353."""

    MCAST_GRP = "224.0.0.251"
    MCAST_PORT = 5353

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._lock = threading.Lock()
        # key: (instance, service_type) -> (ip, port, updated_at)
        self._services: dict[tuple[str, str], tuple[str, int, float]] = {}
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def get_services(self) -> list[dict]:
        now = time.time()
        out: list[dict] = []
        with self._lock:
            stale = [k for k, v in self._services.items() if now - v[2] > 90.0]
            for k in stale:
                self._services.pop(k, None)
            for (inst, stype), (ip, port, _ts) in self._services.items():
                out.append({"instance": inst, "type": stype, "ip": ip, "port": port})
        return out

    @staticmethod
    def _encode_dns_name(name: str) -> bytes:
        parts = [p for p in name.strip(".").split(".") if p]
        return b"".join(bytes([len(p)]) + p.encode("utf-8") for p in parts) + b"\x00"

    @classmethod
    def _build_ptr_query(cls) -> bytes:
        # Transaction ID 0, standard query, 2 questions
        hdr = struct.pack("!HHHHHH", 0, 0, 2, 0, 0, 0)
        q1 = cls._encode_dns_name("_adb-tls-pairing._tcp.local") + struct.pack("!HH", 12, 0x0001)
        q2 = cls._encode_dns_name("_adb-tls-connect._tcp.local") + struct.pack("!HH", 12, 0x0001)
        return hdr + q1 + q2

    @staticmethod
    def _read_name(buf: bytes, offset: int) -> tuple[str, int]:
        labels: list[str] = []
        jumped = False
        orig_next = offset
        hops = 0
        while offset < len(buf) and hops < 24:
            hops += 1
            length = buf[offset]
            if length == 0:
                offset += 1
                if not jumped:
                    orig_next = offset
                break
            if (length & 0xC0) == 0xC0:
                if offset + 1 >= len(buf):
                    break
                ptr = ((length & 0x3F) << 8) | buf[offset + 1]
                if not jumped:
                    orig_next = offset + 2
                    jumped = True
                offset = ptr
            else:
                end = offset + 1 + length
                if end > len(buf):
                    break
                labels.append(buf[offset + 1 : end].decode("utf-8", errors="replace"))
                offset = end
                if not jumped:
                    orig_next = offset
        return ".".join(labels), orig_next

    def _parse_packet(self, buf: bytes, sender_ip: str) -> None:
        if len(buf) < 12:
            return
        _tid, _flags, qdcount, ancount, nscount, arcount = struct.unpack("!HHHHHH", buf[:12])
        off = 12
        for _ in range(qdcount):
            _, off = self._read_name(buf, off)
            off += 4
            if off > len(buf):
                return

        srv_records: list[tuple[str, int, str]] = []  # (full_srv_name, port, target_host)
        a_records: dict[str, str] = {}

        total_rr = ancount + nscount + arcount
        for _ in range(total_rr):
            if off >= len(buf):
                break
            name, off = self._read_name(buf, off)
            if off + 10 > len(buf):
                break
            rtype, _rclass, ttl, rdlen = struct.unpack("!HHIH", buf[off : off + 10])
            off += 10
            rdata_end = off + rdlen
            if rdata_end > len(buf):
                break
            if ttl > 0:
                if rtype == 1 and rdlen == 4:  # A record
                    ip_str = socket.inet_ntoa(buf[off:rdata_end])
                    a_records[name.lower()] = ip_str
                elif rtype == 33 and rdlen >= 7:  # SRV record
                    _prio, _weight, port = struct.unpack("!HHH", buf[off : off + 6])
                    target, _ = self._read_name(buf, off + 6)
                    srv_records.append((name, port, target))
            off = rdata_end

        for full_name, port, target in srv_records:
            low = full_name.lower()
            for svc_tag in ("_adb-tls-pairing._tcp", "_adb-tls-connect._tcp"):
                marker = f".{svc_tag}."
                if marker in low and port > 0:
                    idx = low.index(marker)
                    inst = full_name[:idx]
                    ip = a_records.get(target.lower(), sender_ip)
                    if ip and not ip.startswith("127."):
                        with self._lock:
                            self._services[(inst, svc_tag)] = (ip, port, time.time())

    def _loop(self) -> None:
        sock: socket.socket | None = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                except OSError:
                    pass
            try:
                sock.bind(("", self.MCAST_PORT))
            except OSError:
                sock.bind(("", 0))
            mreq = struct.pack("4s4s", socket.inet_aton(self.MCAST_GRP), socket.inet_aton("0.0.0.0"))
            try:
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
            except OSError:
                pass
            sock.settimeout(0.8)

            query_pkt = self._build_ptr_query()
            last_q = 0.0
            while not self._stop.is_set():
                now = time.time()
                if now - last_q >= 2.0:
                    last_q = now
                    try:
                        sock.sendto(query_pkt, (self.MCAST_GRP, self.MCAST_PORT))
                    except OSError:
                        pass
                try:
                    data, addr = sock.recvfrom(4096)
                    self._parse_packet(data, addr[0])
                except socket.timeout:
                    continue
                except OSError:
                    break
        except Exception:
            pass
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass


# ==============================================================================
# 3. Scrcpy v5.x + ADB Runtime Manager (Auto-Download & SHA-256 Verify)
# ==============================================================================

class ScrcpyRuntimeManager:
    """Finds or provisions a modern scrcpy (>= 2.4, Android 14/15/16 + audio ready) and adb."""

    @staticmethod
    def runtime_scrcpy_dir() -> str:
        return os.path.join(_runtime_base_dir(), "scrcpy")

    @staticmethod
    def parse_scrcpy_version(scrcpy_bin: str) -> tuple[int, int, str]:
        try:
            res = subprocess.run(
                [scrcpy_bin, "--version"],
                capture_output=True,
                text=True,
                timeout=4,
                **_subproc_kwargs(),
            )
            out = (res.stdout or "") + "\n" + (res.stderr or "")
            m = re.search(r"scrcpy\s+v?(\d+)\.(\d+)(?:\.(\d+))?", out, re.IGNORECASE)
            if m:
                maj, minor = int(m.group(1)), int(m.group(2))
                raw = f"{maj}.{minor}" + (f".{m.group(3)}" if m.group(3) else "")
                return maj, minor, raw
        except Exception:
            pass
        return 0, 0, ""

    @classmethod
    def find_adb(cls) -> str:
        exe = "adb.exe" if sys.platform == "win32" else "adb"
        rt_adb = os.path.join(cls.runtime_scrcpy_dir(), exe)
        if os.path.isfile(rt_adb) and os.access(rt_adb, os.X_OK):
            return rt_adb

        # Prefer Android SDK platform-tools (newer mDNS support than distro apt)
        sdk_candidates: list[str] = []
        for env_key in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
            val = os.environ.get(env_key, "").strip()
            if val:
                sdk_candidates.append(os.path.join(val, "platform-tools", exe))
        home = os.path.expanduser("~")
        homes = [home]
        if hasattr(os, "getuid"):
            try:
                import pwd
                pw_home = pwd.getpwuid(os.getuid()).pw_dir
                if pw_home and pw_home not in homes:
                    homes.append(pw_home)
            except Exception:
                pass
        for h in homes:
            sdk_candidates.extend([
                os.path.join(h, "Android", "Sdk", "platform-tools", exe),
                os.path.join(h, "Library", "Android", "sdk", "platform-tools", exe),
                os.path.join(os.environ.get("LOCALAPPDATA", h), "Android", "Sdk", "platform-tools", exe),
            ])
        for cand in sdk_candidates:
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                return cand

        sys_adb = shutil.which("adb")
        return sys_adb or ""

    @classmethod
    def find_scrcpy(cls) -> tuple[str, str, bool]:
        """Returns (scrcpy_path, version_str, is_modern_enough)."""
        exe = "scrcpy.exe" if sys.platform == "win32" else "scrcpy"
        rt_bin = os.path.join(cls.runtime_scrcpy_dir(), exe)
        if os.path.isfile(rt_bin) and os.access(rt_bin, os.X_OK):
            maj, minor, ver_s = cls.parse_scrcpy_version(rt_bin)
            if (maj, minor) >= MIN_SCRCPY_MAJOR_MINOR:
                return rt_bin, ver_s, True

        sys_bin = shutil.which("scrcpy")
        if sys_bin:
            maj, minor, ver_s = cls.parse_scrcpy_version(sys_bin)
            return sys_bin, ver_s, (maj, minor) >= MIN_SCRCPY_MAJOR_MINOR

        return "", "", False

    @staticmethod
    def _select_scrcpy_asset(assets: list[dict]) -> tuple[str, str, str]:
        mach = platform.machine().lower()
        is_arm = mach in ("aarch64", "arm64")
        if sys.platform == "win32":
            prefix = "scrcpy-winarm64-" if is_arm else "scrcpy-win64-"
        elif sys.platform == "darwin":
            prefix = "scrcpy-macos-aarch64-" if is_arm else "scrcpy-macos-x86_64-"
        else:
            prefix = "scrcpy-linux-aarch64-" if is_arm else "scrcpy-linux-x86_64-"

        asset_name = ""
        asset_url = ""
        sha_url = ""
        for a in assets:
            if not isinstance(a, dict):
                continue
            name = str(a.get("name", ""))
            url = str(a.get("browser_download_url", ""))
            if name == "SHA256SUMS.txt":
                sha_url = url
            elif name.startswith(prefix) and (name.endswith(".tar.gz") or name.endswith(".zip")):
                asset_name = name
                asset_url = url
        return asset_name, asset_url, sha_url

    @classmethod
    def download_modern_scrcpy(cls, status_cb: Callable[[str, int], None] | None = None) -> tuple[bool, str]:
        def report(msg: str, pct: int) -> None:
            if status_cb is not None:
                status_cb(msg, pct)

        work_dir = tempfile.mkdtemp(prefix="mausmirror_scrcpy_")
        try:
            report("Đang kiểm tra bản scrcpy mới nhất từ GitHub...", 5)
            req = urllib.request.Request(
                SCRCPY_RELEASES_API,
                headers={"User-Agent": "MausShot-Mirror/1.5", "Accept": "application/vnd.github+json"},
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                rel = json.loads(resp.read().decode("utf-8", errors="replace"))

            tag = str(rel.get("tag_name", "")).strip()
            asset_name, asset_url, sha_url = cls._select_scrcpy_asset(rel.get("assets") or [])
            if not asset_url or not asset_name:
                return False, f"Không tìm thấy bản scrcpy đóng gói sẵn cho máy này ({sys.platform}/{platform.machine()})."

            pkg_path = os.path.join(work_dir, asset_name)
            report(f"Đang tải {asset_name} ({tag})...", 12)

            dl_req = urllib.request.Request(asset_url, headers={"User-Agent": "MausShot-Mirror/1.5"})
            with urllib.request.urlopen(dl_req, timeout=180) as resp:
                total = int(resp.headers.get("Content-Length") or 0)
                done = 0
                with open(pkg_path, "wb") as out:
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        out.write(chunk)
                        done += len(chunk)
                        if total > 0:
                            pct = int(12 + min(62, (done * 62) / total))
                            report(
                                f"Đang tải scrcpy {tag} ({done / 1048576:.1f}/{total / 1048576:.1f} MB)...",
                                pct,
                            )

            if sha_url:
                report("Đang kiểm tra mã toàn vẹn SHA-256...", 78)
                s_req = urllib.request.Request(sha_url, headers={"User-Agent": "MausShot-Mirror/1.5"})
                with urllib.request.urlopen(s_req, timeout=20) as s_resp:
                    sums_txt = s_resp.read().decode("utf-8", errors="replace")
                expected = ""
                for line in sums_txt.splitlines():
                    parts = line.strip().split(None, 1)
                    if len(parts) == 2 and os.path.basename(parts[1].strip().lstrip("*")) == asset_name:
                        expected = parts[0].strip().lower()
                        break
                if not expected:
                    return False, f"Không tìm thấy mã SHA-256 cho {asset_name}."
                h = hashlib.sha256()
                with open(pkg_path, "rb") as f:
                    for ch in iter(lambda: f.read(65536), b""):
                        h.update(ch)
                if h.hexdigest().lower() != expected:
                    return False, "Sai mã SHA-256 gói scrcpy tải về!"

            report("Đang giải nén runtime scrcpy...", 88)
            ext_dir = os.path.join(work_dir, "ext")
            os.makedirs(ext_dir, exist_ok=True)
            if asset_name.endswith(".zip"):
                with zipfile.ZipFile(pkg_path, "r") as zf:
                    zf.extractall(ext_dir)
            else:
                abs_ext = os.path.abspath(ext_dir)
                with tarfile.open(pkg_path, "r:gz") as tf:
                    for m in tf.getmembers():
                        dst = os.path.abspath(os.path.join(abs_ext, m.name))
                        if not (dst == abs_ext or dst.startswith(abs_ext + os.sep)):
                            raise RuntimeError(f"Đường dẫn tar không hợp lệ: {m.name}")
                    tf.extractall(abs_ext)

            exe_name = "scrcpy.exe" if sys.platform == "win32" else "scrcpy"
            src_root = ""
            for root_d, _dirs, files in os.walk(ext_dir):
                if exe_name in files:
                    src_root = root_d
                    break
            if not src_root:
                return False, "Gói tải về không chứa file thực thi scrcpy."

            target_dir = cls.runtime_scrcpy_dir()
            parent_dir = os.path.dirname(target_dir)
            os.makedirs(parent_dir, exist_ok=True)
            staging_dir = f"{target_dir}.staging.{os.getpid()}"
            if os.path.exists(staging_dir):
                shutil.rmtree(staging_dir, ignore_errors=True)
            shutil.copytree(src_root, staging_dir)
            for fn in ("scrcpy", "adb"):
                fp = os.path.join(staging_dir, fn)
                if os.path.isfile(fp):
                    os.chmod(fp, 0o755)

            old_dir = f"{target_dir}.old.{os.getpid()}"
            if os.path.exists(target_dir):
                os.replace(target_dir, old_dir)
            os.replace(staging_dir, target_dir)
            shutil.rmtree(old_dir, ignore_errors=True)

            sc_bin, ver_s, ok_mod = cls.find_scrcpy()
            if not ok_mod or not sc_bin:
                return False, "Đã tải scrcpy nhưng không khởi chạy được trên hệ điều hành này."
            report(f"Sẵn sàng scrcpy v{ver_s}!", 100)
            return True, f"Đã cài đặt scrcpy v{ver_s} (hỗ trợ Android 14–16 & âm thanh)."
        except Exception as e:
            return False, f"Lỗi tải scrcpy: {e}"
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)


# ==============================================================================
# 4. ADB Wireless QR Pairing, Device Discovery & Dev Helpers
# ==============================================================================

def _load_known_devices() -> dict:
    try:
        if os.path.exists(KNOWN_DEVICES_PATH):
            with open(KNOWN_DEVICES_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
    except Exception:
        pass
    return {}


def _save_known_device(endpoint: str, model: str = "") -> None:
    if not endpoint:
        return
    try:
        data = _load_known_devices()
        devices = data.get("endpoints") if isinstance(data.get("endpoints"), dict) else {}
        devices[endpoint] = {"model": model, "updated_at": time.time()}
        data["endpoints"] = devices
        os.makedirs(os.path.dirname(KNOWN_DEVICES_PATH), exist_ok=True)
        with open(KNOWN_DEVICES_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


class AdbDeviceManager:
    """Wraps ADB CLI for QR pairing, mDNS discovery, USB->Wi-Fi switch, screencap, Clear Data & Logcat Crash."""

    def __init__(self) -> None:
        self.mdns_fallback = LightweightMdnsScanner()
        self._mdns_autoconnect_cooldown: dict[str, float] = {}

    def adb_bin(self) -> str:
        return ScrcpyRuntimeManager.find_adb()

    def run_adb(self, args: list[str], timeout: float = 10.0) -> tuple[int, str, str]:
        adb = self.adb_bin()
        if not adb:
            return 127, "", "Chưa tìm thấy adb (bấm 'Tải scrcpy + adb' để tự cài)."
        try:
            res = subprocess.run(
                [adb] + args,
                capture_output=True,
                text=True,
                timeout=timeout,
                **_subproc_kwargs(),
            )
            return res.returncode, (res.stdout or "").strip(), (res.stderr or "").strip()
        except subprocess.TimeoutExpired:
            return 124, "", "Hết thời gian chờ lệnh ADB."
        except Exception as e:
            return 1, "", str(e)

    def run_adb_bytes(self, args: list[str], timeout: float = 12.0) -> tuple[int, bytes, str]:
        adb = self.adb_bin()
        if not adb:
            return 127, b"", "Chưa tìm thấy adb."
        try:
            res = subprocess.run(
                [adb] + args,
                capture_output=True,
                timeout=timeout,
                **_subproc_kwargs(),
            )
            return res.returncode, res.stdout or b"", (res.stderr or b"").decode("utf-8", errors="replace").strip()
        except Exception as e:
            return 1, b"", str(e)

    def ensure_server(self) -> None:
        self.run_adb(["start-server"], timeout=6.0)

    def list_mdns_services(self) -> list[dict]:
        """Combine `adb mdns services` and pure-Python UDP mDNS scanner."""
        merged: dict[tuple[str, str], dict] = {}
        rc, out, _err = self.run_adb(["mdns", "services"], timeout=3.5)
        if rc == 0 and out:
            for line in out.splitlines():
                if "_adb-tls-" not in line:
                    continue
                parts = line.strip().split()
                if len(parts) >= 3 and ":" in parts[-1]:
                    addr = parts[-1]
                    stype = parts[-2].rstrip(".")
                    inst = " ".join(parts[:-2]).rstrip(".")
                    ip, port_s = addr.rsplit(":", 1)
                    if port_s.isdigit():
                        merged[(inst, stype)] = {
                            "instance": inst,
                            "type": stype,
                            "ip": ip,
                            "port": int(port_s),
                        }
        for item in self.mdns_fallback.get_services():
            inst = str(item["instance"]).rstrip(".")
            stype = str(item["type"]).rstrip(".")
            key = (inst, stype)
            if key not in merged:
                merged[key] = {**item, "instance": inst, "type": stype}
        return list(merged.values())

    def auto_connect_mdns_devices(self) -> list[str]:
        """Automatically `adb connect` already-paired _adb-tls-connect._tcp devices on LAN (with 25s retry cooldown)."""
        connected_now: list[str] = []
        now = time.time()
        current_serials = {d["serial"] for d in self.list_devices()}
        for svc in self.list_mdns_services():
            if svc["type"] != "_adb-tls-connect._tcp":
                continue
            endpoint = f"{svc['ip']}:{svc['port']}"
            if endpoint in current_serials or svc["instance"] in current_serials:
                continue
            last_try = self._mdns_autoconnect_cooldown.get(endpoint, 0.0)
            if now - last_try < 25.0:
                continue
            self._mdns_autoconnect_cooldown[endpoint] = now
            rc, out, _ = self.run_adb(["connect", endpoint], timeout=2.2)
            if rc == 0 and ("connected to" in out.lower() or "already connected" in out.lower()):
                connected_now.append(endpoint)
                _save_known_device(endpoint)
        return connected_now

    def list_devices(self) -> list[dict]:
        rc, out, _err = self.run_adb(["devices", "-l"], timeout=4.0)
        if rc != 0:
            return []
        devices: list[dict] = []
        for line in out.splitlines()[1:]:
            line = line.strip()
            if not line or line.startswith("*"):
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            serial, state = parts[0], parts[1]
            meta: dict[str, str] = {}
            for tok in parts[2:]:
                if ":" in tok:
                    k, v = tok.split(":", 1)
                    meta[k] = v
            is_wireless = (
                ":" in serial
                or serial.startswith("adb-")
                or "._adb-tls-connect._tcp" in serial
            )
            model = meta.get("model", "").replace("_", " ").strip() or meta.get("device", "") or serial
            android_ver = ""
            if state == "device":
                _rc2, ver_out, _ = self.run_adb(["-s", serial, "shell", "getprop", "ro.build.version.release"], timeout=2.0)
                android_ver = ver_out.strip()
            devices.append({
                "serial": serial,
                "state": state,
                "model": model,
                "android": android_ver,
                "is_wireless": is_wireless,
                "transport": "Wi-Fi" if is_wireless else "USB",
            })
        return devices

    @staticmethod
    def generate_qr_credentials() -> tuple[str, str, str]:
        """Generate Android Studio-compatible Wireless Debugging QR payload."""
        rand_id = "".join(random.choices(string.ascii_lowercase + string.digits, k=8))
        service_name = f"studio-{rand_id}"
        password = "".join(random.choices(string.ascii_letters + string.digits, k=10))
        qr_payload = f"WIFI:T:ADB;S:{service_name};P:{password};;"
        return service_name, password, qr_payload

    def pair_with_code(self, pair_ep: str, code: str) -> tuple[bool, str, str]:
        """Direct `adb pair IP:PAIR_PORT CODE` without requiring mDNS multicast."""
        pair_ep = pair_ep.strip()
        code = re.sub(r"\s+", "", code.strip())
        if ":" not in pair_ep or not code:
            return False, "", "Hãy nhập đúng IP:Port ghép đôi và mã 6 số."
        rc, out, err = self.run_adb(["pair", pair_ep, code], timeout=12.0)
        combined = f"{out} {err}".strip()
        if rc != 0 or "successfully paired" not in combined.lower():
            return False, "", combined or f"Ghép đôi thất bại tại {pair_ep}."

        paired_ip = pair_ep.rsplit(":", 1)[0]
        # Try to discover the connect port automatically via mDNS if available
        deadline = time.time() + 4.0
        while time.time() < deadline:
            for cm in self.list_mdns_services():
                if cm["type"] == "_adb-tls-connect._tcp" and cm["ip"] == paired_ip:
                    conn_ep = f"{cm['ip']}:{cm['port']}"
                    rc2, out2, _ = self.run_adb(["connect", conn_ep], timeout=5.0)
                    if rc2 == 0 and ("connected to" in out2.lower() or "already connected" in out2.lower()):
                        _save_known_device(conn_ep)
                        return True, conn_ep, f"Đã ghép đôi & kết nối luôn tới {conn_ep}!"
            time.sleep(0.45)
        return True, "", f"Đã ghép đôi {paired_ip}! Giờ nhập IP:Port ở màn Gỡ lỗi không dây vào ô Kết nối nhanh bên dưới."

    def try_pair_and_connect(self, service_name: str, password: str) -> tuple[str, str]:
        """Poll step for active QR session.

        Returns (status, detail):
          - ("waiting", "") -> keep polling
          - ("paired_connecting", ip) -> paired, waiting for connect service
          - ("connected", serial) -> ready to mirror!
          - ("error", message) -> pairing failed
        """
        services = self.list_mdns_services()
        svc_low = service_name.lower()
        pairing_matches = [
            s for s in services
            if s["type"] == "_adb-tls-pairing._tcp"
            and (s["instance"].lower() == svc_low or svc_low in s["instance"].lower())
        ]
        if not pairing_matches:
            other_pair = [s for s in services if s["type"] == "_adb-tls-pairing._tcp"]
            if other_pair:
                op = other_pair[0]
                return "waiting_other", f"{op['ip']}:{op['port']} ({op['instance']})"
            return "waiting", ""

        target = pairing_matches[0]
        pair_ep = f"{target['ip']}:{target['port']}"
        rc, out, err = self.run_adb(["pair", pair_ep, password], timeout=10.0)
        combined = f"{out} {err}".strip()
        if rc != 0 or "successfully paired" not in combined.lower():
            return "error", combined or f"Ghép đôi thất bại tại {pair_ep}"

        # Wait up to 6s for _adb-tls-connect._tcp on the same IP
        paired_ip = target["ip"]
        deadline = time.time() + 6.5
        while time.time() < deadline:
            svcs = self.list_mdns_services()
            conn_matches = [
                s for s in svcs
                if s["type"] == "_adb-tls-connect._tcp" and s["ip"] == paired_ip
            ]
            for cm in conn_matches:
                conn_ep = f"{cm['ip']}:{cm['port']}"
                rc2, out2, _ = self.run_adb(["connect", conn_ep], timeout=5.0)
                if rc2 == 0 and ("connected to" in out2.lower() or "already connected" in out2.lower()):
                    _save_known_device(conn_ep)
                    # Wait briefly for device state == 'device'
                    time.sleep(0.4)
                    for d in self.list_devices():
                        if d["state"] == "device" and (d["serial"] == conn_ep or paired_ip in d["serial"] or cm["instance"] in d["serial"]):
                            return "connected", d["serial"]
                    return "connected", conn_ep
            time.sleep(0.45)

        # Check if adb auto-connected via mDNS transport name (e.g. adb-SERIAL-xxx._adb-tls-connect._tcp)
        for d in self.list_devices():
            if d["state"] == "device" and d["is_wireless"]:
                return "connected", d["serial"]
        return "paired_connecting", paired_ip

    def get_device_wifi_ip(self, serial: str) -> str:
        for cmd in (
            ["-s", serial, "shell", "ip", "-f", "inet", "addr", "show", "wlan0"],
            ["-s", serial, "shell", "ip", "route"],
        ):
            rc, out, _ = self.run_adb(cmd, timeout=3.0)
            if rc == 0 and out:
                m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)", out)
                if m and not m.group(1).startswith("127."):
                    return m.group(1)
                m2 = re.search(r"src\s+(\d+\.\d+\.\d+\.\d+)", out)
                if m2 and not m2.group(1).startswith("127."):
                    return m2.group(1)
        return ""

    def switch_usb_to_wifi(self, serial: str) -> tuple[bool, str, str]:
        """Switch a USB-connected phone to wireless ADB and return (ok, wireless_serial, message)."""
        ip = self.get_device_wifi_ip(serial)
        if not ip:
            return False, "", "Điện thoại chưa bật Wi-Fi hoặc không cùng mạng LAN với máy tính."

        # Check if Android 11+ Wireless Debugging mDNS is already active for this IP
        for svc in self.list_mdns_services():
            if svc["type"] == "_adb-tls-connect._tcp" and svc["ip"] == ip:
                ep = f"{ip}:{svc['port']}"
                rc, out, err = self.run_adb(["connect", ep], timeout=5.0)
                if rc == 0 and ("connected" in out.lower()):
                    _save_known_device(ep)
                    return True, ep, f"Đã nối không dây qua {ep} — rút cáp USB được rồi!"

        rc, out, err = self.run_adb(["-s", serial, "tcpip", "5555"], timeout=6.0)
        if rc != 0:
            return False, "", f"Không bật được cổng TCP/IP 5555: {err or out}"
        time.sleep(1.3)
        ep = f"{ip}:5555"
        rc2, out2, err2 = self.run_adb(["connect", ep], timeout=6.0)
        if rc2 == 0 and ("connected to" in out2.lower() or "already connected" in out2.lower()):
            _save_known_device(ep)
            return True, ep, f"Đã chuyển sang không dây ({ep}) — mày rút cáp USB ra được luôn!"
        return False, "", f"Đã mở cổng 5555 nhưng không kết nối được {ep} ({err2 or out2}). Kiểm tra PC & điện thoại cùng Wi-Fi."

    def capture_screencap_png(self, serial: str) -> tuple[bool, bytes, str]:
        rc, raw, err = self.run_adb_bytes(["-s", serial, "exec-out", "screencap", "-p"], timeout=10.0)
        if rc == 0 and raw.startswith(b"\x89PNG\r\n\x1a\n"):
            return True, raw, ""
        return False, b"", err or "Không chụp được màn hình thiết bị qua ADB."

    def send_keyevent(self, serial: str, keycode: int) -> None:
        threading.Thread(
            target=lambda: self.run_adb(["-s", serial, "shell", "input", "keyevent", str(keycode)], timeout=3.0),
            daemon=True,
        ).start()

    def rotate_device(self, serial: str) -> tuple[bool, str]:
        # Disable auto-rotate temporarily and step user_rotation (0 -> 1 -> 0)
        _rc, cur, _ = self.run_adb(["-s", serial, "shell", "settings", "get", "system", "user_rotation"], timeout=3.0)
        cur_val = int(cur.strip()) if cur.strip().isdigit() else 0
        nxt_val = 1 if cur_val == 0 else 0
        self.run_adb(["-s", serial, "shell", "settings", "put", "system", "accelerometer_rotation", "0"], timeout=3.0)
        rc, _, err = self.run_adb(["-s", serial, "shell", "settings", "put", "system", "user_rotation", str(nxt_val)], timeout=3.0)
        if rc == 0:
            label = "Ngang (Landscape)" if nxt_val == 1 else "Dọc (Portrait)"
            return True, f"Đã xoay màn hình: {label}"
        return False, err or "Không xoay được màn hình."

    def install_apk(self, serial: str, apk_path: str) -> tuple[bool, str]:
        rc, out, err = self.run_adb(["-s", serial, "install", "-r", "-t", apk_path], timeout=120.0)
        if rc == 0 and "success" in out.lower():
            return True, f"Đã cài đặt thành công {os.path.basename(apk_path)}!"
        return False, (err or out or "Cài APK thất bại.")[:220]

    def get_foreground_package(self, serial: str) -> str:
        rc, out, _ = self.run_adb(["-s", serial, "shell", "dumpsys", "activity", "activities"], timeout=4.0)
        if rc == 0 and out:
            for pat in (
                r"topResumedActivity=ActivityRecord\{[^\s]+\s+[^\s]+\s+([a-zA-Z0-9_.]+)/",
                r"mResumedActivity:\s+ActivityRecord\{[^\s]+\s+[^\s]+\s+([a-zA-Z0-9_.]+)/",
                r"ResumedActivity:\s+ActivityRecord\{[^\s]+\s+[^\s]+\s+([a-zA-Z0-9_.]+)/",
            ):
                m = re.search(pat, out)
                if m:
                    return m.group(1)
        rc2, out2, _ = self.run_adb(["-s", serial, "shell", "dumpsys", "window"], timeout=4.0)
        if rc2 == 0 and out2:
            m = re.search(r"mCurrentFocus=Window\{[^\}]+\s+([a-zA-Z0-9_.]+)/", out2)
            if m:
                return m.group(1)
        return ""

    def clear_package_data(self, serial: str, package_name: str, relaunch: bool = True) -> tuple[bool, str]:
        rc, out, err = self.run_adb(["-s", serial, "shell", "pm", "clear", package_name], timeout=8.0)
        if rc != 0 or "success" not in out.lower():
            return False, f"Không xoá được data {package_name}: {err or out}"
        if relaunch:
            self.run_adb(
                ["-s", serial, "shell", "monkey", "-p", package_name, "-c", "android.intent.category.LAUNCHER", "1"],
                timeout=5.0,
            )
            return True, f"Đã xoá sạch data & mở lại {package_name}!"
        return True, f"Đã xoá sạch data của {package_name}!"

    def fetch_crash_logcat(self, serial: str, fg_pkg: str = "") -> str:
        rc_c, crash_out, _ = self.run_adb(["-s", serial, "logcat", "-d", "-b", "crash", "-v", "time"], timeout=6.0)
        rc_e, err_out, _ = self.run_adb(["-s", serial, "logcat", "-d", "-t", "250", "-v", "time", "*:E"], timeout=6.0)

        sections: list[str] = []
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        hdr = f"=== MausMirror Crash & Error Log ({ts}) | Device: {serial}"
        if fg_pkg:
            hdr += f" | Foreground App: {fg_pkg}"
        hdr += " ==="
        sections.append(hdr)

        crash_clean = (crash_out or "").strip()
        if rc_c == 0 and crash_clean and len(crash_clean.splitlines()) > 1:
            tail_crash = "\n".join(crash_clean.splitlines()[-160:])
            sections.append("--- [CRASH BUFFER (FATAL EXCEPTION / NATIVE CRASH)] ---\n" + tail_crash)
        else:
            sections.append("--- [CRASH BUFFER] ---\n(Chưa ghi nhận FATAL EXCEPTION mới trong crash buffer.)")

        if rc_e == 0 and err_out:
            lines = err_out.splitlines()
            if fg_pkg:
                pkg_lines = [ln for ln in lines if fg_pkg in ln or "AndroidRuntime" in ln or "FATAL" in ln]
                if pkg_lines:
                    sections.append(f"--- [LỖI LIÊN QUAN TỚI {fg_pkg} / AndroidRuntime] ---\n" + "\n".join(pkg_lines[-100:]))
            sections.append("--- [100 DÒNG ERROR (*:E) MỚI NHẤT TOÀN HỆ THỐNG] ---\n" + "\n".join(lines[-100:]))

        return "\n\n".join(sections)

    def clear_logcat(self, serial: str) -> tuple[bool, str]:
        rc, _, err = self.run_adb(["-s", serial, "logcat", "-c"], timeout=4.0)
        return (rc == 0), ("Đã dọn sạch bộ đệm Logcat." if rc == 0 else (err or "Không xoá được Logcat."))


# ==============================================================================
# 5. Cross-Platform Window Geometry Tracker (Snaps MausMirrorDock to scrcpy)
# ==============================================================================

def find_window_rect_by_title(exact_title: str) -> tuple[int, int, int, int] | None:
    """Locate (x, y, width, height) of an OS window by its title (Linux X11 & Windows Win32)."""
    if not exact_title:
        return None
    if sys.platform == "win32":
        try:
            user32 = ctypes.windll.user32
            hwnd = user32.FindWindowW(None, exact_title)
            if not hwnd or not user32.IsWindowVisible(hwnd):
                return None

            class _RECT(ctypes.Structure):
                _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

            rect = _RECT()
            if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                w = rect.right - rect.left
                h = rect.bottom - rect.top
                if w > 40 and h > 40:
                    return int(rect.left), int(rect.top), int(w), int(h)
        except Exception:
            pass
        return None

    if sys.platform.startswith("linux") and os.environ.get("DISPLAY") and shutil.which("xwininfo"):
        try:
            res = subprocess.run(
                ["xwininfo", "-name", exact_title],
                capture_output=True,
                text=True,
                timeout=0.35,
            )
            if res.returncode != 0 or "IsUnMapped" in (res.stdout or ""):
                return None
            out = res.stdout or ""
            mx = re.search(r"Absolute upper-left X:\s+(-?\d+)", out)
            my = re.search(r"Absolute upper-left Y:\s+(-?\d+)", out)
            mw = re.search(r"Width:\s+(\d+)", out)
            mh = re.search(r"Height:\s+(\d+)", out)
            if mx and my and mw and mh:
                w, h = int(mw.group(1)), int(mh.group(1))
                if w > 40 and h > 40:
                    return int(mx.group(1)), int(my.group(1)), w, h
        except Exception:
            pass
    return None


# ==============================================================================
# 6. PyQt5 UI: QR Hub, Floating MausMirror Dock, Record Card & Dev Tools
# ==============================================================================

from PyQt5.QtCore import QPoint, QRect, QRectF, Qt, QTimer, QUrl, pyqtSignal
from PyQt5.QtGui import (
    QColor,
    QDesktopServices,
    QFont,
    QGuiApplication,
    QImage,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PyQt5.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)


def render_qr_pixmap(text: str, size_px: int = 236) -> QPixmap:
    """Render an ISO/IEC 18004 QR matrix (quiet_zone=4, pixel-crisp modules) without external packages."""
    mat = encode_qr_matrix(text, quiet_zone=4)
    n = len(mat)
    pm = QPixmap(size_px, size_px)
    pm.fill(Qt.transparent)

    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    bg_path = QPainterPath()
    bg_path.addRoundedRect(QRectF(0, 0, size_px, size_px), 12.0, 12.0)
    p.fillPath(bg_path, QColor("#ffffff"))

    # Disable AA for razor-sharp black/white boundaries so Android ZXing scans instantly
    p.setRenderHint(QPainter.Antialiasing, False)
    cell = max(1, int((size_px - 8) // n))
    grid_px = cell * n
    ox = (size_px - grid_px) // 2
    oy = (size_px - grid_px) // 2

    p.setPen(Qt.NoPen)
    p.setBrush(QColor("#000000"))
    for r in range(n):
        for c in range(n):
            if mat[r][c]:
                p.drawRect(ox + c * cell, oy + r * cell, cell, cell)
    p.end()
    return pm


def _copy_text_cross_platform(text: str, mausshot_mod) -> None:
    if sys.platform.startswith("linux") and hasattr(mausshot_mod, "copy_text_linux"):
        mausshot_mod.copy_text_linux(text)
    else:
        QApplication.clipboard().setText(text)


def _extract_media_thumb(path: str, max_h: int = 92) -> QPixmap:
    if not os.path.exists(path):
        return QPixmap()
    if path.lower().endswith(".gif"):
        pm = QPixmap(path)
        if not pm.isNull():
            return pm.scaledToHeight(max_h, Qt.SmoothTransformation)
    ff = shutil.which("ffmpeg")
    if not ff:
        return QPixmap()
    tmp_png = os.path.join(tempfile.gettempdir(), f"mm_thumb_{uuid.uuid4().hex[:8]}.png")
    try:
        subprocess.run(
            [ff, "-y", "-ss", "0.1", "-i", path, "-frames:v", "1", tmp_png],
            capture_output=True,
            timeout=6,
            **_subproc_kwargs(),
        )
        if os.path.exists(tmp_png):
            pm = QPixmap(tmp_png)
            if not pm.isNull():
                return pm.scaledToHeight(max_h, Qt.SmoothTransformation)
    except Exception:
        pass
    finally:
        try:
            if os.path.exists(tmp_png):
                os.remove(tmp_png)
        except OSError:
            pass
    return QPixmap()


DARK_DIALOG_STYLE = """
QWidget#RootCard {
    background-color: #16161c;
    border: 1px solid #30303d;
    border-radius: 14px;
}
QLabel {
    color: #f4f4f6;
    font-family: 'Inter', 'Segoe UI', 'Ubuntu', sans-serif;
}
QPushButton {
    background-color: #262632;
    color: #f4f4f6;
    border: 1px solid #3a3a4c;
    border-radius: 8px;
    padding: 6px 12px;
    font-weight: 600;
    font-size: 12px;
}
QPushButton:hover {
    background-color: #323242;
    border-color: #52526b;
}
QPushButton:disabled {
    background-color: #1d1d24;
    color: #6b6b7b;
    border-color: #292935;
}
QPushButton#PrimaryBtn {
    background-color: #9333ea;
    border-color: #a855f7;
    color: #ffffff;
}
QPushButton#PrimaryBtn:hover {
    background-color: #a855f7;
}
QPushButton#DangerBtn {
    background-color: #dc2626;
    border-color: #ef4444;
    color: #ffffff;
}
QPushButton#DangerBtn:hover {
    background-color: #ef4444;
}
QPushButton#GreenBtn {
    background-color: #16a34a;
    border-color: #22c55e;
    color: #ffffff;
}
QPushButton#GreenBtn:hover {
    background-color: #22c55e;
}
QPushButton#IconCloseBtn {
    padding: 0px;
    font-size: 13px;
    font-weight: 700;
}
QLineEdit, QComboBox {
    background-color: #1e1e28;
    color: #f4f4f6;
    border: 1px solid #363648;
    border-radius: 7px;
    padding: 5px 10px;
    font-size: 12px;
}
QCheckBox {
    color: #d4d4dc;
    font-size: 12px;
    spacing: 6px;
}
QProgressBar {
    background-color: #23232f;
    border: 1px solid #343446;
    border-radius: 6px;
    text-align: center;
    color: #ffffff;
    font-size: 11px;
    height: 16px;
}
QProgressBar::chunk {
    background-color: #9333ea;
    border-radius: 5px;
}
QTabWidget::pane {
    border: 1px solid #2e2e3e;
    border-radius: 12px;
    background-color: #181822;
    top: -1px;
}
QTabBar::tab {
    background-color: #1f1f2b;
    color: #a1a1b5;
    border: 1px solid #2e2e3e;
    border-bottom: none;
    border-top-left-radius: 9px;
    border-top-right-radius: 9px;
    padding: 8px 16px;
    margin-right: 4px;
    font-size: 12px;
    font-weight: 700;
}
QTabBar::tab:selected {
    background-color: #9333ea;
    border-color: #a855f7;
    color: #ffffff;
}
QTabBar::tab:hover:!selected {
    background-color: #292938;
    color: #ffffff;
}
"""


class ClearAppDataDialog(QWidget):
    """1-click confirmation card to wipe foreground Android app data (& optionally relaunch)."""

    done_signal = pyqtSignal(bool, str)

    def __init__(self, adb_mgr: AdbDeviceManager, serial: str, pkg: str, mausshot_mod) -> None:
        super().__init__()
        self.adb_mgr = adb_mgr
        self.serial = serial
        self.pkg = pkg
        self.mausshot_mod = mausshot_mod
        self._drag = QPoint()

        self.setWindowTitle("Clear App Data")
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setStyleSheet(DARK_DIALOG_STYLE)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        card = QFrame()
        card.setObjectName("RootCard")
        outer.addWidget(card)

        lay = QVBoxLayout(card)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        title = QLabel("🧹 Xoá dữ liệu ứng dụng đang mở")
        title.setStyleSheet("font-size: 14px; font-weight: 700; color: #ffffff;")
        lay.addWidget(title)

        pkg_row = QHBoxLayout()
        lbl_p = QLabel("Package:")
        lbl_p.setStyleSheet("color: #a1a1b5; font-size: 12px;")
        self.pkg_edit = QLineEdit(pkg)
        self.pkg_edit.setPlaceholderText("com.example.app")
        pkg_row.addWidget(lbl_p)
        pkg_row.addWidget(self.pkg_edit, 1)
        lay.addLayout(pkg_row)

        is_sys = any(
            pkg.startswith(px)
            for px in ("com.android.launcher", "com.miui.home", "com.sec.android.app.launcher", "com.android.settings", "com.android.systemui")
        )
        if is_sys or not pkg:
            warn_txt = (
                "⚠ Đang ở màn hình chính / cài đặt hệ thống! Kiểm tra kỹ package trước khi xoá."
                if is_sys
                else "⚠ Không nhận diện tự động được package — hãy mở app cần xoá hoặc gõ tên package."
            )
            warn = QLabel(warn_txt)
            warn.setWordWrap(True)
            warn.setStyleSheet("color: #fbbf24; font-size: 11px; background: #2c2210; padding: 6px 8px; border-radius: 6px;")
            lay.addWidget(warn)

        self.chk_relaunch = QCheckBox("Tự mở lại ứng dụng ngay sau khi xoá data")
        self.chk_relaunch.setChecked(not is_sys)
        lay.addWidget(self.chk_relaunch)

        self.lbl_status = QLabel("")
        self.lbl_status.setWordWrap(True)
        self.lbl_status.setStyleSheet("color: #c084fc; font-size: 11px;")
        self.lbl_status.setVisible(False)
        lay.addWidget(self.lbl_status)

        btns = QHBoxLayout()
        btns.addStretch(1)
        self.btn_cancel = QPushButton("Huỷ")
        self.btn_cancel.clicked.connect(self.close)
        self.btn_run = QPushButton("🧹 Xoá Data")
        self.btn_run.setObjectName("DangerBtn")
        self.btn_run.clicked.connect(self._on_confirm)
        btns.addWidget(self.btn_cancel)
        btns.addWidget(self.btn_run)
        lay.addLayout(btns)

        self.done_signal.connect(self._on_done)
        self.setFixedWidth(380)

    def _on_confirm(self) -> None:
        target_pkg = self.pkg_edit.text().strip()
        if not target_pkg or "." not in target_pkg:
            self.lbl_status.setText("Tên package không hợp lệ.")
            self.lbl_status.setVisible(True)
            return
        relaunch = self.chk_relaunch.isChecked()
        self.btn_run.setEnabled(False)
        self.lbl_status.setText(f"Đang xoá data {target_pkg}...")
        self.lbl_status.setVisible(True)

        def worker() -> None:
            ok, msg = self.adb_mgr.clear_package_data(self.serial, target_pkg, relaunch=relaunch)
            self.done_signal.emit(ok, msg)

        threading.Thread(target=worker, daemon=True).start()

    def _on_done(self, ok: bool, msg: str) -> None:
        self.btn_run.setEnabled(True)
        self.mausshot_mod.notify("MausMirror", msg)
        if ok:
            self.close()
        else:
            self.lbl_status.setStyleSheet("color: #f87171; font-size: 11px;")
            self.lbl_status.setText(msg)

    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.LeftButton:
            self._drag = e.globalPos() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, e) -> None:
        if (e.buttons() & Qt.LeftButton) and not self._drag.isNull():
            self.move(e.globalPos() - self._drag)


class LogcatCrashDialog(QWidget):
    """Floating dark Logcat Crash & Error inspector with 1-click Copy, Upload link & Clear buffer."""

    loaded_signal = pyqtSignal(str, str)
    uploaded_signal = pyqtSignal(bool, str, str)

    def __init__(self, adb_mgr: AdbDeviceManager, serial: str, model: str, mausshot_mod) -> None:
        super().__init__()
        self.adb_mgr = adb_mgr
        self.serial = serial
        self.model = model
        self.mausshot_mod = mausshot_mod
        self._drag = QPoint()

        self.setWindowTitle(f"Logcat Crash • {model}")
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setStyleSheet(DARK_DIALOG_STYLE)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        card = QFrame()
        card.setObjectName("RootCard")
        outer.addWidget(card)

        lay = QVBoxLayout(card)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        hdr = QHBoxLayout()
        self.lbl_title = QLabel(f"🐞 Logcat Crash & Error — {model}")
        self.lbl_title.setStyleSheet("font-size: 14px; font-weight: 700; color: #ffffff;")
        btn_close = QPushButton("✕")
        btn_close.setObjectName("IconCloseBtn")
        btn_close.setFixedSize(28, 28)
        btn_close.clicked.connect(self.close)
        hdr.addWidget(self.lbl_title)
        hdr.addStretch(1)
        hdr.addWidget(btn_close)
        lay.addLayout(hdr)

        self.lbl_sub = QLabel("Đang trích xuất crash buffer & lỗi AndroidRuntime...")
        self.lbl_sub.setStyleSheet("color: #a1a1b5; font-size: 11px;")
        lay.addWidget(self.lbl_sub)

        self.editor = QPlainTextEdit()
        self.editor.setReadOnly(True)
        self.editor.setStyleSheet(
            "QPlainTextEdit { background-color: #0e0e13; color: #e4e4ef; border: 1px solid #2b2b39; "
            "border-radius: 8px; padding: 8px; font-family: 'JetBrains Mono', 'Consolas', monospace; font-size: 11px; }"
        )
        lay.addWidget(self.editor, 1)

        actions = QHBoxLayout()
        self.btn_refresh = QPushButton("🔄 Làm mới")
        self.btn_refresh.clicked.connect(self.refresh_logs)

        self.btn_clear = QPushButton("🗑 Xoá đệm (logcat -c)")
        self.btn_clear.clicked.connect(self._clear_buffer)

        actions.addWidget(self.btn_refresh)
        actions.addWidget(self.btn_clear)
        actions.addStretch(1)

        self.btn_copy = QPushButton("📋 Copy Log")
        self.btn_copy.clicked.connect(self._copy_log)

        self.btn_upload = QPushButton("☁ Up lấy link .txt")
        self.btn_upload.setObjectName("PrimaryBtn")
        self.btn_upload.clicked.connect(self._upload_log)

        actions.addWidget(self.btn_copy)
        actions.addWidget(self.btn_upload)
        lay.addLayout(actions)

        self.loaded_signal.connect(self._on_loaded)
        self.uploaded_signal.connect(self._on_uploaded)
        self.resize(720, 480)
        self.refresh_logs()

    def refresh_logs(self) -> None:
        self.btn_refresh.setEnabled(False)
        self.lbl_sub.setText("Đang đọc logcat từ thiết bị...")

        def worker() -> None:
            fg = self.adb_mgr.get_foreground_package(self.serial)
            txt = self.adb_mgr.fetch_crash_logcat(self.serial, fg_pkg=fg)
            self.loaded_signal.emit(fg, txt)

        threading.Thread(target=worker, daemon=True).start()

    def _on_loaded(self, fg: str, txt: str) -> None:
        self.btn_refresh.setEnabled(True)
        self.editor.setPlainText(txt)
        sb = self.editor.verticalScrollBar()
        if sb:
            sb.setValue(sb.maximum())
        fg_note = f"App đang mở: {fg}" if fg else "Toàn hệ thống"
        self.lbl_sub.setText(f"{fg_note} • {len(txt.splitlines())} dòng")

    def _clear_buffer(self) -> None:
        ok, msg = self.adb_mgr.clear_logcat(self.serial)
        self.mausshot_mod.notify("MausMirror", msg)
        if ok:
            self.refresh_logs()

    def _copy_log(self) -> None:
        txt = self.editor.toPlainText().strip()
        if not txt:
            return
        _copy_text_cross_platform(txt, self.mausshot_mod)
        self.mausshot_mod.notify("MausMirror", "Đã copy Logcat Crash vào clipboard!")

    def _upload_log(self) -> None:
        txt = self.editor.toPlainText().strip()
        if not txt:
            return
        self.btn_upload.setEnabled(False)
        self.btn_upload.setText("Đang upload...")

        def worker() -> None:
            tmp_txt = os.path.join(
                tempfile.gettempdir(),
                f"crash_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}.txt",
            )
            try:
                with open(tmp_txt, "w", encoding="utf-8") as f:
                    f.write(txt + "\n")
                ok, res, host = self.mausshot_mod.upload_file_with_fallback(tmp_txt, is_video=False)
            finally:
                try:
                    os.remove(tmp_txt)
                except OSError:
                    pass
            self.uploaded_signal.emit(ok, res, host)

        threading.Thread(target=worker, daemon=True).start()

    def _on_uploaded(self, ok: bool, res: str, host: str) -> None:
        self.btn_upload.setEnabled(True)
        if ok:
            _copy_text_cross_platform(res, self.mausshot_mod)
            self.btn_upload.setText("✅ Đã copy link!")
            self.lbl_sub.setText(f"Đã upload ({host}): {res}")
            self.mausshot_mod.notify("MausMirror", f"Đã copy link Logcat: {res}")
        else:
            self.btn_upload.setText("☁ Up lấy link .txt")
            self.mausshot_mod.notify("MausMirror", f"Upload thất bại: {res[:120]}")

    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.LeftButton:
            self._drag = e.globalPos() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, e) -> None:
        if (e.buttons() & Qt.LeftButton) and not self._drag.isNull():
            self.move(e.globalPos() - self._drag)


class PhoneRecordResultCard(QWidget):
    """MausShot-style post-recording card for Android MP4 recordings: 1-click GIF conversion & Catbox upload."""

    gif_finished = pyqtSignal(bool, str)
    upload_finished = pyqtSignal(bool, str, str)

    def __init__(self, mp4_path: str, duration_sec: float, model: str, mausshot_mod) -> None:
        super().__init__()
        self.current_path = mp4_path
        self.mp4_path = mp4_path
        self.gif_path = ""
        self.duration_sec = duration_sec
        self.model = model
        self.mausshot_mod = mausshot_mod
        self.upload_url = ""
        self._drag = QPoint()

        self.setWindowTitle("MausMirror • Video đã lưu")
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setStyleSheet(DARK_DIALOG_STYLE)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        card = QFrame()
        card.setObjectName("RootCard")
        outer.addWidget(card)

        lay = QVBoxLayout(card)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        hdr = QHBoxLayout()
        lbl_t = QLabel(f"🎬 Đã quay màn hình {model}")
        lbl_t.setStyleSheet("font-size: 13px; font-weight: 700; color: #ffffff;")
        btn_x = QPushButton("✕")
        btn_x.setObjectName("IconCloseBtn")
        btn_x.setFixedSize(28, 28)
        btn_x.clicked.connect(self.close)
        hdr.addWidget(lbl_t)
        hdr.addStretch(1)
        hdr.addWidget(btn_x)
        lay.addLayout(hdr)

        info_row = QHBoxLayout()
        self.lbl_thumb = QLabel()
        self.lbl_thumb.setFixedSize(64, 92)
        self.lbl_thumb.setAlignment(Qt.AlignCenter)
        self.lbl_thumb.setStyleSheet("background: #0d0d12; border: 1px solid #2b2b39; border-radius: 6px;")
        thumb = _extract_media_thumb(mp4_path, max_h=90)
        if not thumb.isNull():
            self.lbl_thumb.setPixmap(thumb.scaled(62, 90, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        else:
            self.lbl_thumb.setText("MP4")
        info_row.addWidget(self.lbl_thumb)

        meta_col = QVBoxLayout()
        self.lbl_fname = QLabel(os.path.basename(mp4_path))
        self.lbl_fname.setStyleSheet("font-size: 12px; font-weight: 600; color: #e4e4ef;")
        self.lbl_meta = QLabel(self._format_meta(mp4_path))
        self.lbl_meta.setWordWrap(True)
        self.lbl_meta.setStyleSheet("font-size: 11px; color: #a1a1b5;")
        self.lbl_link = QLabel("")
        self.lbl_link.setWordWrap(True)
        self.lbl_link.setStyleSheet("font-size: 11px; color: #4ade80;")
        self.lbl_link.setVisible(False)
        meta_col.addWidget(self.lbl_fname)
        meta_col.addWidget(self.lbl_meta)
        meta_col.addWidget(self.lbl_link)
        meta_col.addStretch(1)
        info_row.addLayout(meta_col, 1)
        lay.addLayout(info_row)

        row1 = QHBoxLayout()
        self.btn_upload = QPushButton("☁ Up lấy link")
        self.btn_upload.setObjectName("PrimaryBtn")
        self.btn_upload.clicked.connect(self._start_upload)

        self.btn_gif = QPushButton("🎞 Xuất GIF báo bug")
        self.btn_gif.clicked.connect(self._convert_to_gif)

        row1.addWidget(self.btn_upload, 1)
        row1.addWidget(self.btn_gif, 1)
        lay.addLayout(row1)

        row2 = QHBoxLayout()
        btn_folder = QPushButton("📂 Mở thư mục")
        btn_folder.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(self.current_path))))
        btn_copy_p = QPushButton("📋 Copy đường dẫn")
        btn_copy_p.clicked.connect(self._copy_path)
        row2.addWidget(btn_folder, 1)
        row2.addWidget(btn_copy_p, 1)
        lay.addLayout(row2)

        self.gif_finished.connect(self._on_gif_done)
        self.upload_finished.connect(self._on_upload_done)
        self.setFixedWidth(416)

    def _format_meta(self, path: str) -> str:
        sz_mb = (os.path.getsize(path) / 1048576.0) if os.path.exists(path) else 0.0
        ext = os.path.splitext(path)[1].lstrip(".").upper()
        return f"Định dạng: {ext} • Thời lượng: {self.duration_sec:.1f}s • Dung lượng: {sz_mb:.2f} MB"

    def _copy_path(self) -> None:
        target = self.upload_url or self.current_path
        _copy_text_cross_platform(target, self.mausshot_mod)
        self.mausshot_mod.notify("MausMirror", f"Đã copy: {target}")

    def _convert_to_gif(self) -> None:
        ff = shutil.which("ffmpeg")
        if not ff:
            self.mausshot_mod.notify("MausMirror", "Chưa cài ffmpeg để nén GIF.")
            return
        self.btn_gif.setEnabled(False)
        self.btn_gif.setText("Đang nén GIF...")
        out_gif = os.path.splitext(self.mp4_path)[0] + ".gif"

        def worker() -> None:
            vf = "fps=14,scale='min(480,iw)':-1:flags=lanczos,split[s0][s1];[s0]palettegen=max_colors=128[p];[s1][p]paletteuse=dither=bayer"
            res = subprocess.run(
                [ff, "-y", "-i", self.mp4_path, "-vf", vf, out_gif],
                capture_output=True,
                text=True,
                timeout=180,
                **_subproc_kwargs(),
            )
            ok = res.returncode == 0 and os.path.exists(out_gif) and os.path.getsize(out_gif) > 0
            self.gif_finished.emit(ok, out_gif if ok else (res.stderr or "Lỗi ffmpeg")[-160:])

        threading.Thread(target=worker, daemon=True).start()

    def _on_gif_done(self, ok: bool, result: str) -> None:
        if ok:
            self.gif_path = result
            self.current_path = result
            self.upload_url = ""
            self.lbl_fname.setText(os.path.basename(result))
            self.lbl_meta.setText(self._format_meta(result))
            self.btn_gif.setText("✅ Đã chuyển GIF")
            self.btn_upload.setText("☁ Up GIF lấy link")
            self.btn_upload.setEnabled(True)
            self.mausshot_mod.notify("MausMirror", f"Đã xuất GIF: {result}")
        else:
            self.btn_gif.setEnabled(True)
            self.btn_gif.setText("🎞 Xuất GIF báo bug")
            self.mausshot_mod.notify("MausMirror", f"Xuất GIF lỗi: {result}")

    def _start_upload(self) -> None:
        if self.upload_url:
            _copy_text_cross_platform(self.upload_url, self.mausshot_mod)
            self.mausshot_mod.notify("MausMirror", f"Đã copy lại link: {self.upload_url}")
            return
        if not os.path.exists(self.current_path):
            return
        self.btn_upload.setEnabled(False)
        self.btn_upload.setText("Đang upload...")
        target = self.current_path

        def worker() -> None:
            ok, res, host = self.mausshot_mod.upload_file_with_fallback(target, is_video=True)
            self.upload_finished.emit(ok, res, host)

        threading.Thread(target=worker, daemon=True).start()

    def _on_upload_done(self, ok: bool, res: str, host: str) -> None:
        self.btn_upload.setEnabled(True)
        if ok:
            self.upload_url = res
            _copy_text_cross_platform(res, self.mausshot_mod)
            self.btn_upload.setText("📋 Copy lại link")
            self.lbl_link.setText(f"🔗 {res} ({host})")
            self.lbl_link.setVisible(True)
            self.mausshot_mod.notify("MausMirror", f"Upload xong ({host}) & đã copy link: {res}")
        else:
            self.btn_upload.setText("☁ Thử upload lại")
            self.mausshot_mod.notify("MausMirror", f"Upload thất bại: {res[:120]}")

    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.LeftButton:
            self._drag = e.globalPos() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, e) -> None:
        if (e.buttons() & Qt.LeftButton) and not self._drag.isNull():
            self.move(e.globalPos() - self._drag)


class MausMirrorDock(QWidget):
    """Floating vertical toolbar docked right alongside the scrcpy device window."""

    screencap_ready = pyqtSignal(bool, bytes, str, str)  # ok, png_bytes, mode ("annotate"|"pin"), err
    apk_done = pyqtSignal(bool, str)
    fg_pkg_ready = pyqtSignal(str)
    session_closed = pyqtSignal(str)

    def __init__(
        self,
        adb_mgr: AdbDeviceManager,
        scrcpy_bin: str,
        serial: str,
        model: str,
        scrcpy_proc: subprocess.Popen,
        window_title: str,
        audio_on: bool,
        mausshot_mod,
    ) -> None:
        super().__init__()
        self.adb_mgr = adb_mgr
        self.scrcpy_bin = scrcpy_bin
        self.serial = serial
        self.model = model
        self.scrcpy_proc = scrcpy_proc
        self.window_title = window_title
        self.audio_on = audio_on
        self.mausshot_mod = mausshot_mod

        self._snapped = True
        self._drag_offset = QPoint()
        self._rec_proc: subprocess.Popen | None = None
        self._rec_path = ""
        self._rec_started_at = 0.0
        self._child_windows: list[QWidget] = []
        self._active_overlay = None

        self.setAcceptDrops(True)
        self.setWindowTitle(f"Dock • {model}")
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, True)

        self._build_ui()

        self.screencap_ready.connect(self._on_screencap_ready)
        self.apk_done.connect(lambda _ok, msg: self.mausshot_mod.notify("MausMirror", msg))
        self.fg_pkg_ready.connect(self._open_clear_data_dialog)

        self.track_timer = QTimer(self)
        self.track_timer.timeout.connect(self._tick_watcher)
        self.track_timer.start(140)

        # Initial fallback position on right side of primary screen until scrcpy window maps
        scr = QGuiApplication.primaryScreen()
        if scr is not None:
            ag = scr.availableGeometry()
            self.move(ag.right() - self.width() - 28, ag.center().y() - self.height() // 2)

    def _build_ui(self) -> None:
        self.setStyleSheet(
            """
            QFrame#DockPill {
                background-color: rgba(20, 20, 27, 242);
                border: 1px solid #38384a;
                border-radius: 13px;
            }
            QPushButton {
                background-color: #252532;
                color: #f4f4f7;
                border: 1px solid #363649;
                border-radius: 8px;
                font-size: 13px;
                font-weight: 600;
                padding: 5px 4px;
            }
            QPushButton:hover {
                background-color: #9333ea;
                border-color: #a855f7;
                color: #ffffff;
            }
            QPushButton#RecIdleBtn {
                color: #f87171;
                border-color: #5c2831;
                font-size: 15px;
            }
            QPushButton#RecIdleBtn:hover {
                background-color: #dc2626;
                border-color: #f87171;
                color: #ffffff;
            }
            QPushButton#RecActiveBtn {
                background-color: #dc2626;
                border-color: #f87171;
                color: #ffffff;
                font-size: 11px;
            }
            QPushButton#CloseDockBtn:hover {
                background-color: #dc2626;
                border-color: #ef4444;
            }
            """
        )
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        pill = QFrame()
        pill.setObjectName("DockPill")
        outer.addWidget(pill)

        lay = QVBoxLayout(pill)
        lay.setContentsMargins(6, 8, 6, 8)
        lay.setSpacing(5)

        self.lbl_grip = QLabel("⠿")
        self.lbl_grip.setAlignment(Qt.AlignCenter)
        self.lbl_grip.setToolTip(f"{self.model} ({self.serial})\nKéo để tách rời • Nhấp đúp để bám lại cạnh điện thoại")
        self.lbl_grip.setStyleSheet("color: #8b8ba3; font-size: 13px; font-weight: bold;")
        lay.addWidget(self.lbl_grip)

        def add_btn(label: str, tip: str, cb, obj_name: str = "") -> QPushButton:
            b = QPushButton(label)
            b.setFixedSize(44, 34)
            b.setToolTip(tip)
            if obj_name:
                b.setObjectName(obj_name)
            b.clicked.connect(cb)
            lay.addWidget(b)
            return b

        def add_sep() -> None:
            line = QFrame()
            line.setFrameShape(QFrame.HLine)
            line.setStyleSheet("background-color: #2f2f3f; max-height: 1px; border: none;")
            lay.addWidget(line)

        # MausShot Capture & Record Weapons
        self.btn_copy = add_btn("📋", "Copy nhanh ảnh gốc điện thoại vào clipboard (1 bấm, giữ 100% độ nét)", lambda: self._capture_device("copy"))
        self.btn_shot = add_btn("✏️", "Chụp màn điện thoại sạch & mở công cụ Vẽ / Khoanh lỗi / Up link (MausShot)", lambda: self._capture_device("annotate"))
        self.btn_pin = add_btn("📌", "Chụp & Ghim nổi màn điện thoại lên màn hình PC (so sánh UI)", lambda: self._capture_device("pin"))
        self.btn_rec = add_btn("●", "Quay video MP4 / xuất GIF màn điện thoại + Up lấy link 1 bấm", self._toggle_recording, obj_name="RecIdleBtn")
        self.btn_rec.setFixedSize(44, 40)

        add_sep()

        # Android Hardware & Display Controls
        add_btn("◀", "Back (Quay lại)", lambda: self.adb_mgr.send_keyevent(self.serial, 4))
        add_btn("●", "Home (Màn hình chính)", lambda: self.adb_mgr.send_keyevent(self.serial, 3))
        add_btn("■", "Recents (Đa nhiệm)", lambda: self.adb_mgr.send_keyevent(self.serial, 187))
        add_btn("🔄", "Xoay dọc / ngang màn hình điện thoại", self._on_rotate)
        add_btn("📦", "Cài đặt file .APK (hoặc kéo-thả .apk thẳng vào thanh Dock này)", self._pick_and_install_apk)

        add_sep()

        # Android Dev & QA Tools
        add_btn("🧹", "Clear App Data — Xoá nhanh dữ liệu app đang mở trên màn hình", self._request_clear_app_data)
        add_btn("🐞", "Logcat Crash — Xem/Copy/Up link lỗi FATAL EXCEPTION & AndroidRuntime", self._open_logcat_crash)

        add_sep()
        add_btn("✕", "Đóng cửa sổ phản chiếu thiết bị này", self.close_session, obj_name="CloseDockBtn")

        self.adjustSize()

    def _tick_watcher(self) -> None:
        # 1. Check if main scrcpy window exited
        if self.scrcpy_proc.poll() is not None:
            self.track_timer.stop()
            if self._rec_proc is not None and self._rec_proc.poll() is None:
                self._stop_recording(show_card=True)
            self.hide()
            self.session_closed.emit(self.serial)
            return

        # 2. Update recording timer badge if active
        if self._rec_proc is not None:
            if self._rec_proc.poll() is not None:
                self._stop_recording(show_card=True)
            else:
                secs = int(max(0.0, time.monotonic() - self._rec_started_at))
                mm, ss = divmod(secs, 60)
                self.btn_rec.setText(f"⏹\n{mm:01d}:{ss:02d}")

        # 3. Snap alongside scrcpy window on X11 / Windows
        if self._snapped:
            rect = find_window_rect_by_title(self.window_title)
            if rect is not None:
                wx, wy, ww, _wh = rect
                target_x = wx + ww + 6
                target_y = wy
                scr = QGuiApplication.screenAt(QPoint(wx + ww // 2, wy + 20)) or QGuiApplication.primaryScreen()
                if scr is not None:
                    ag = scr.availableGeometry()
                    if target_x + self.width() > ag.right():
                        target_x = max(ag.left(), wx - self.width() - 6)
                    target_y = max(ag.top(), min(target_y, ag.bottom() - self.height()))
                if abs(self.x() - target_x) > 2 or abs(self.y() - target_y) > 2:
                    self.move(target_x, target_y)

    def _capture_device(self, mode: str) -> None:
        self.btn_copy.setEnabled(False)
        self.btn_shot.setEnabled(False)
        self.btn_pin.setEnabled(False)

        def worker() -> None:
            ok, png_bytes, err = self.adb_mgr.capture_screencap_png(self.serial)
            self.screencap_ready.emit(ok, png_bytes, mode, err)

        threading.Thread(target=worker, daemon=True).start()

    def _on_screencap_ready(self, ok: bool, png_bytes: bytes, mode: str, err: str) -> None:
        self.btn_copy.setEnabled(True)
        self.btn_shot.setEnabled(True)
        self.btn_pin.setEnabled(True)
        if not ok or not png_bytes:
            self.mausshot_mod.notify("MausMirror", err or "Không chụp được màn hình điện thoại.")
            return

        img = QImage.fromData(png_bytes, "PNG")
        if img.isNull():
            self.mausshot_mod.notify("MausMirror", "Dữ liệu ảnh chụp từ ADB bị lỗi.")
            return
        phone_pm = QPixmap.fromImage(img)

        if mode == "copy":
            if sys.platform.startswith("linux") and hasattr(self.mausshot_mod, "copy_pixmap_linux"):
                self.mausshot_mod.copy_pixmap_linux(phone_pm)
            else:
                QApplication.clipboard().setPixmap(phone_pm)
            self.mausshot_mod.notify("MausMirror", f"Đã copy ảnh gốc ({phone_pm.width()}×{phone_pm.height()}) vào clipboard!")
            return

        if mode == "pin":
            scr = QGuiApplication.screenAt(self.frameGeometry().center()) or QGuiApplication.primaryScreen()
            max_h = int(scr.availableGeometry().height() * 0.72) if scr else 720
            if phone_pm.height() > max_h:
                phone_pm = phone_pm.scaledToHeight(max_h, Qt.SmoothTransformation)
            pin_win = self.mausshot_mod.PinWindow(phone_pm)
            pin_win.mousePressEvent = lambda ev, w=pin_win: self._pin_mouse_press(w, ev)
            pin_win.mouseDoubleClickEvent = lambda _ev, w=pin_win: w.close()
            pin_win.show()
            self._child_windows.append(pin_win)
            self.mausshot_mod.notify("MausMirror", "Đã ghim màn điện thoại (chuột phải / nhấp đúp để đóng).")
            return

        # mode == "annotate": clean multi-monitor MausShotOverlay
        self._open_in_mausshot_overlay(phone_pm)

    @staticmethod
    def _pin_mouse_press(win, event) -> None:
        if event.button() == Qt.LeftButton:
            win.drag_offset = event.globalPos() - win.frameGeometry().topLeft()
        elif event.button() == Qt.RightButton:
            win.close()

    def _open_in_mausshot_overlay(self, phone_pm: QPixmap) -> None:
        try:
            import maus_companion
            self._active_overlay = maus_companion.open_phone_in_mausshot_overlay(
                phone_pm=phone_pm,
                anchor_widget=self,
                mausshot_mod=self.mausshot_mod,
                on_done=self._on_overlay_finished,
                hide_widgets=[self],
            )
        except Exception as e:
            self.mausshot_mod.notify("MausMirror", f"Không mở được khung vẽ MausShot: {e}")

    def _on_overlay_finished(self) -> None:
        self._active_overlay = None

    def _toggle_recording(self) -> None:
        if self._rec_proc is not None and self._rec_proc.poll() is None:
            self._stop_recording(show_card=True)
        else:
            self._start_recording()

    def _start_recording(self) -> None:
        save_dir = getattr(self.mausshot_mod, "SAVE_VIDEO_DIR", os.path.expanduser("~/Videos/MausShot"))
        os.makedirs(save_dir, exist_ok=True)
        ts = datetime.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        safe_model = re.sub(r"[^a-zA-Z0-9_-]", "_", self.model)[:24] or "Android"
        out_mp4 = os.path.join(save_dir, f"Phone_{safe_model}_{ts}.mp4")

        cmd = [
            self.scrcpy_bin,
            "-s",
            self.serial,
            "--no-window",
            "--no-control",
            "--record",
            out_mp4,
        ]
        if not self.audio_on:
            cmd.append("--no-audio")

        env = os.environ.copy()
        adb_path = self.adb_mgr.adb_bin()
        if adb_path:
            env["ADB"] = adb_path

        try:
            self._rec_proc = subprocess.Popen(
                cmd,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                **_subproc_kwargs(),
            )
            self._rec_path = out_mp4
            self._rec_started_at = time.monotonic()
            self.btn_rec.setObjectName("RecActiveBtn")
            self.btn_rec.style().unpolish(self.btn_rec)
            self.btn_rec.style().polish(self.btn_rec)
            self.btn_rec.setText("⏹\n0:00")
            self.mausshot_mod.notify("MausMirror", "Đang quay video màn hình điện thoại (bấm ⏹ để dừng)...")
        except Exception as e:
            self._rec_proc = None
            self.mausshot_mod.notify("MausMirror", f"Không mở được luồng quay scrcpy: {e}")

    def _stop_recording(self, show_card: bool = True) -> None:
        proc = self._rec_proc
        self._rec_proc = None
        dur = max(0.5, time.monotonic() - self._rec_started_at)

        self.btn_rec.setObjectName("RecIdleBtn")
        self.btn_rec.style().unpolish(self.btn_rec)
        self.btn_rec.style().polish(self.btn_rec)
        self.btn_rec.setText("●")

        if proc is not None and proc.poll() is None:
            try:
                if sys.platform == "win32":
                    proc.terminate()
                else:
                    import signal as _sig
                    proc.send_signal(_sig.SIGINT)
                proc.wait(timeout=6.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

        if show_card and self._rec_path and os.path.exists(self._rec_path) and os.path.getsize(self._rec_path) > 0:
            card = PhoneRecordResultCard(self._rec_path, dur, self.model, self.mausshot_mod)
            card.move(max(40, self.x() - card.width() - 16), max(40, self.y()))
            card.show()
            card.raise_()
            self._child_windows.append(card)
        elif show_card:
            self.mausshot_mod.notify("MausMirror", "Phiên quay quá ngắn hoặc chưa ghi được frame MP4.")

    def _on_rotate(self) -> None:
        def worker() -> None:
            _ok, msg = self.adb_mgr.rotate_device(self.serial)
            self.apk_done.emit(_ok, msg)

        threading.Thread(target=worker, daemon=True).start()

    def _pick_and_install_apk(self) -> None:
        apk_path, _ = QFileDialog.getOpenFileName(
            self,
            f"Chọn file APK cài lên {self.model}",
            os.path.expanduser("~"),
            "Android Package (*.apk)",
        )
        if apk_path:
            self._install_apk_file(apk_path)

    def _install_apk_file(self, apk_path: str) -> None:
        self.mausshot_mod.notify("MausMirror", f"Đang cài {os.path.basename(apk_path)} lên {self.model}...")

        def worker() -> None:
            ok, msg = self.adb_mgr.install_apk(self.serial, apk_path)
            self.apk_done.emit(ok, msg)

        threading.Thread(target=worker, daemon=True).start()

    def _request_clear_app_data(self) -> None:
        def worker() -> None:
            pkg = self.adb_mgr.get_foreground_package(self.serial)
            self.fg_pkg_ready.emit(pkg)

        threading.Thread(target=worker, daemon=True).start()

    def _open_clear_data_dialog(self, pkg: str) -> None:
        dlg = ClearAppDataDialog(self.adb_mgr, self.serial, pkg, self.mausshot_mod)
        dlg.move(max(30, self.x() - dlg.width() - 12), max(40, self.y() + 40))
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()
        self._child_windows.append(dlg)

    def _open_logcat_crash(self) -> None:
        dlg = LogcatCrashDialog(self.adb_mgr, self.serial, self.model, self.mausshot_mod)
        dlg.move(max(30, self.x() - dlg.width() - 16), max(40, self.y()))
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()
        self._child_windows.append(dlg)

    def dragEnterEvent(self, event) -> None:
        if event.mimeData().hasUrls():
            for u in event.mimeData().urls():
                if u.toLocalFile().lower().endswith(".apk"):
                    event.acceptProposedAction()
                    return

    def dropEvent(self, event) -> None:
        for u in event.mimeData().urls():
            fp = u.toLocalFile()
            if fp.lower().endswith(".apk") and os.path.isfile(fp):
                self._install_apk_file(fp)
                break

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.LeftButton:
            self._drag_offset = event.globalPos() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, event) -> None:
        if (event.buttons() & Qt.LeftButton) and not self._drag_offset.isNull():
            self._snapped = False
            self.move(event.globalPos() - self._drag_offset)

    def mouseDoubleClickEvent(self, _event) -> None:
        self._snapped = True
        self.mausshot_mod.notify("MausMirror", "Đã ghim thanh Dock bám lại cạnh cửa sổ điện thoại.")

    def close_session(self) -> None:
        self.track_timer.stop()
        if self._rec_proc is not None and self._rec_proc.poll() is None:
            self._stop_recording(show_card=True)
        if self.scrcpy_proc.poll() is None:
            try:
                self.scrcpy_proc.terminate()
            except Exception:
                pass
        self.close()
        self.session_closed.emit(self.serial)


class MausMirrorHubDialog(QWidget):
    """Main Android QR Pairing Hub with 2 parallel modes: External Camera QR (Companion APK) & Dev ADB (scrcpy)."""

    devices_polled = pyqtSignal(list, str, str)  # devices, qr_status, qr_detail
    runtime_dl_progress = pyqtSignal(str, int)
    runtime_dl_done = pyqtSignal(bool, str, str)  # ok, msg, auto_launch_serial
    usb_wifi_done = pyqtSignal(bool, str, str)
    companion_connected = pyqtSignal(object, object, dict)  # sock, addr, hello

    def __init__(self, mausshot_mod, standalone: bool = False, auto_serial: str = "") -> None:
        super().__init__()
        self.mausshot_mod = mausshot_mod
        self.standalone = standalone
        self.auto_serial = auto_serial
        self.adb_mgr = AdbDeviceManager()
        self.active_docks: dict[str, MausMirrorDock] = {}
        self.active_companions: dict[str, QWidget] = {}
        self._companion_mod = None
        self._companion_srv = None
        self._drag = QPoint()
        self._polling_busy = False
        self._downloading_rt = False
        self._qr_paired_lock = False

        self.svc_name, self.svc_pass, self.qr_payload = self.adb_mgr.generate_qr_credentials()

        self.setWindowTitle("MausMirror • Phản chiếu Android")
        self.setWindowFlags(Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setStyleSheet(DARK_DIALOG_STYLE)

        self._build_ui()

        self.devices_polled.connect(self._on_poll_result)
        self.runtime_dl_progress.connect(self._on_rt_progress)
        self.runtime_dl_done.connect(self._on_rt_done)
        self.usb_wifi_done.connect(self._on_usb_wifi_done)
        self.companion_connected.connect(self._on_companion_client)

        self._start_companion_server()

        self.adb_mgr.mdns_fallback.start()
        threading.Thread(target=self.adb_mgr.ensure_server, daemon=True).start()

        self.poll_timer = QTimer(self)
        self.poll_timer.timeout.connect(self._trigger_poll)
        self.poll_timer.start(1800)
        QTimer.singleShot(150, self._trigger_poll)

        self._refresh_runtime_banner()
        self._center_on_screen()

    def _center_on_screen(self) -> None:
        scr = QGuiApplication.primaryScreen()
        if scr is not None:
            ag = scr.availableGeometry()
            self.move(ag.center().x() - self.width() // 2, ag.center().y() - self.height() // 2)

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        card = QFrame()
        card.setObjectName("RootCard")
        outer.addWidget(card)

        root = QVBoxLayout(card)
        root.setContentsMargins(20, 14, 20, 14)
        root.setSpacing(10)

        # Top Header (clean & compact)
        hdr = QHBoxLayout()
        lbl_h = QLabel("📱 MausMirror")
        lbl_h.setStyleSheet("font-size: 16px; font-weight: 800; color: #ffffff;")
        lbl_sub = QLabel("Phản chiếu Android + Chụp/Vẽ/Ghim/Quay MausShot")
        lbl_sub.setStyleSheet("font-size: 11px; color: #8b8ba3; margin-left: 6px;")
        hdr.addWidget(lbl_h)
        hdr.addWidget(lbl_sub)
        hdr.addStretch(1)

        btn_close = QPushButton("✕")
        btn_close.setObjectName("IconCloseBtn")
        btn_close.setFixedSize(28, 28)
        btn_close.clicked.connect(self._on_close_hub)
        hdr.addWidget(btn_close)
        root.addLayout(hdr)

        # 2 Parallel Mode Tabs
        self.tabs = QTabWidget()
        self.tab_cam = QWidget()
        self.tab_adb = QWidget()
        self._build_companion_tab(self.tab_cam)
        self._build_adb_tab(self.tab_adb)
        self.tabs.addTab(self.tab_cam, "📷 QR Camera thường")
        self.tabs.addTab(self.tab_adb, "⚡ Dev / ADB (scrcpy)")
        if self.auto_serial:
            self.tabs.setCurrentIndex(1)
        root.addWidget(self.tabs, 1)

        # Compact Shared Resolution Footer
        foot = QHBoxLayout()
        lbl_tip = QLabel("Tự ẩn Hub khi kết nối thành công • Bấm dấu + trên cửa sổ điện thoại để mở lại")
        lbl_tip.setStyleSheet("font-size: 11px; color: #717186;")
        lbl_res = QLabel("Độ phân giải:")
        lbl_res.setStyleSheet("font-size: 12px; color: #a1a1b5;")
        self.cmb_res = QComboBox()
        self.cmb_res.setMinimumWidth(195)
        self.cmb_res.addItem("Nét gốc (Full)", 0)
        self.cmb_res.addItem("Mượt 1280px (Khuyên dùng)", 1280)
        self.cmb_res.addItem("Siêu nhẹ 960px (Wi-Fi yếu)", 960)
        self.cmb_res.setCurrentIndex(1)

        foot.addWidget(lbl_tip)
        foot.addStretch(1)
        foot.addWidget(lbl_res)
        foot.addWidget(self.cmb_res)
        root.addLayout(foot)

        self.resize(796, 524)

    def _build_companion_tab(self, parent_tab: QWidget) -> None:
        tab_lay = QVBoxLayout(parent_tab)
        tab_lay.setContentsMargins(12, 12, 12, 12)
        tab_lay.setSpacing(10)

        cols = QHBoxLayout()
        cols.setSpacing(14)

        # LEFT: Clean External Camera QR Card
        qr_box = QFrame()
        qr_box.setFixedWidth(268)
        qr_box.setStyleSheet("QFrame { background: #1c1c25; border: 1px solid #2e2e3e; border-radius: 12px; }")
        ql = QVBoxLayout(qr_box)
        ql.setContentsMargins(14, 12, 14, 12)
        ql.setSpacing(8)

        lbl_qt = QLabel("📷 Quét bằng Camera thường / Zalo")
        lbl_qt.setAlignment(Qt.AlignCenter)
        lbl_qt.setStyleSheet("font-size: 12px; font-weight: 700; color: #ffffff; border: none;")
        ql.addWidget(lbl_qt)

        self.lbl_cam_qr = QLabel()
        self.lbl_cam_qr.setAlignment(Qt.AlignCenter)
        self.lbl_cam_qr.setStyleSheet("border: none;")
        ql.addWidget(self.lbl_cam_qr, 0, Qt.AlignCenter)

        self.lbl_cam_url = QLabel("Đang khởi động server LAN...")
        self.lbl_cam_url.setWordWrap(True)
        self.lbl_cam_url.setAlignment(Qt.AlignCenter)
        self.lbl_cam_url.setStyleSheet("font-size: 11px; font-weight: 600; color: #4ade80; border: none;")
        ql.addWidget(self.lbl_cam_url)

        btn_row = QHBoxLayout()
        btn_copy_url = QPushButton("📋 Copy link")
        btn_copy_url.clicked.connect(self._copy_companion_url)
        btn_new_tok = QPushButton("↻ Đổi mã")
        btn_new_tok.clicked.connect(self._regen_companion_token)
        btn_row.addWidget(btn_copy_url, 1)
        btn_row.addWidget(btn_new_tok, 1)
        ql.addLayout(btn_row)
        cols.addWidget(qr_box)

        # RIGHT: Network Selector, 2-line Guide & Active Companion Sessions
        right_box = QFrame()
        right_box.setStyleSheet("QFrame { background: #1c1c25; border: 1px solid #2e2e3e; border-radius: 12px; }")
        rl = QVBoxLayout(right_box)
        rl.setContentsMargins(14, 12, 14, 12)
        rl.setSpacing(10)

        ip_row = QHBoxLayout()
        lbl_ip = QLabel("🌐 Mạng PC:")
        lbl_ip.setStyleSheet("font-size: 12px; font-weight: 700; color: #ffffff; border: none;")
        self.cmb_cam_ip = QComboBox()
        self.cmb_cam_ip.currentIndexChanged.connect(self._on_companion_ip_changed)
        ip_row.addWidget(lbl_ip)
        ip_row.addWidget(self.cmb_cam_ip, 1)
        rl.addLayout(ip_row)

        guide_box = QFrame()
        guide_box.setStyleSheet("QFrame { background: #222230; border: 1px solid #323246; border-radius: 9px; }")
        gl = QVBoxLayout(guide_box)
        gl.setContentsMargins(12, 9, 12, 9)
        self.lbl_cam_guide = QLabel(
            "<b>Không cần bật Gỡ lỗi USB:</b> Giơ Camera thường / Zalo quét QR → tải bản <b>Lite (29 KB)</b> 1 lần duy nhất → mở app bấm <b>Chiếu ngay</b>.<br>"
            "<span style='color:#9ca3af;'>Đã cài rồi? Quét QR là tự nhảy thẳng vào app (hoặc mở app tự nhận PC trên LAN).</span>"
        )
        self.lbl_cam_guide.setWordWrap(True)
        self.lbl_cam_guide.setStyleSheet("font-size: 11px; color: #d4d4dc; line-height: 1.45; border: none;")
        gl.addWidget(self.lbl_cam_guide)
        rl.addWidget(guide_box)

        sess_hdr = QHBoxLayout()
        lbl_st = QLabel("📺 Đang phản chiếu")
        lbl_st.setStyleSheet("font-size: 12px; font-weight: 700; color: #ffffff; border: none;")
        self.btn_usb_install_apk = QPushButton("📥 Cài bản Full qua USB")
        self.btn_usb_install_apk.setToolTip("Cài bản Full (có điều khiển chuột/phím) qua cáp USB không dính Play Protect")
        self.btn_usb_install_apk.clicked.connect(self._push_companion_apk_usb)
        sess_hdr.addWidget(lbl_st)
        sess_hdr.addStretch(1)
        sess_hdr.addWidget(self.btn_usb_install_apk)
        rl.addLayout(sess_hdr)

        self.cam_scroll = QScrollArea()
        self.cam_scroll.setWidgetResizable(True)
        self.cam_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.cam_scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self.cam_list_w = QWidget()
        self.cam_list_w.setStyleSheet("background: transparent;")
        self.cam_list_lay = QVBoxLayout(self.cam_list_w)
        self.cam_list_lay.setContentsMargins(0, 0, 0, 0)
        self.cam_list_lay.setSpacing(8)
        self.cam_scroll.setWidget(self.cam_list_w)
        rl.addWidget(self.cam_scroll, 1)

        cols.addWidget(right_box, 1)
        tab_lay.addLayout(cols, 1)
        self._rebuild_companion_rows()

    def _build_adb_tab(self, parent_tab: QWidget) -> None:
        tab_lay = QVBoxLayout(parent_tab)
        tab_lay.setContentsMargins(12, 10, 12, 10)
        tab_lay.setSpacing(10)

        # Runtime Status Banner
        self.rt_frame = QFrame()
        self.rt_frame.setStyleSheet("QFrame { background: #1e1e28; border: 1px solid #323244; border-radius: 10px; }")
        rt_lay = QHBoxLayout(self.rt_frame)
        rt_lay.setContentsMargins(12, 7, 12, 7)
        self.lbl_rt = QLabel("Đang kiểm tra scrcpy & adb...")
        self.lbl_rt.setStyleSheet("font-size: 12px; border: none;")
        self.btn_dl_rt = QPushButton("⬇ Tải scrcpy v5.x (1 bấm)")
        self.btn_dl_rt.setObjectName("PrimaryBtn")
        self.btn_dl_rt.clicked.connect(lambda: self._start_runtime_download(""))
        rt_lay.addWidget(self.lbl_rt, 1)
        rt_lay.addWidget(self.btn_dl_rt)
        tab_lay.addWidget(self.rt_frame)

        self.rt_progress = QProgressBar()
        self.rt_progress.setRange(0, 100)
        self.rt_progress.setVisible(False)
        tab_lay.addWidget(self.rt_progress)

        # Main 2-column content: Left = QR Wireless Pairing | Right = Live Devices
        cols = QHBoxLayout()
        cols.setSpacing(14)

        # --- LEFT: QR CARD ---
        qr_box = QFrame()
        qr_box.setFixedWidth(286)
        qr_box.setStyleSheet("QFrame { background: #1c1c25; border: 1px solid #2e2e3e; border-radius: 12px; }")
        qr_lay = QVBoxLayout(qr_box)
        qr_lay.setContentsMargins(14, 10, 14, 10)
        qr_lay.setSpacing(7)

        lbl_qt = QLabel("⚡ Quét QR Gỡ lỗi không dây (ADB)")
        lbl_qt.setStyleSheet("font-size: 13px; font-weight: 700; color: #ffffff; border: none;")
        qr_lay.addWidget(lbl_qt)

        self.lbl_qr_img = QLabel()
        self.lbl_qr_img.setAlignment(Qt.AlignCenter)
        self.lbl_qr_img.setStyleSheet("border: none;")
        self.lbl_qr_img.setPixmap(render_qr_pixmap(self.qr_payload, 212))
        qr_lay.addWidget(self.lbl_qr_img, 0, Qt.AlignCenter)

        self.lbl_qr_status = QLabel("● Đang chờ điện thoại quét mã QR...")
        self.lbl_qr_status.setWordWrap(True)
        self.lbl_qr_status.setAlignment(Qt.AlignCenter)
        self.lbl_qr_status.setStyleSheet("font-size: 11px; font-weight: 600; color: #c084fc; border: none;")
        qr_lay.addWidget(self.lbl_qr_status)

        guide = QLabel(
            "1. Bắt Wi-Fi cùng Router/LAN với PC\n"
            "2. Cài đặt nhà phát triển → Gỡ lỗi không dây\n"
            "3. Bấm 'Ghép nối bằng mã QR' (Zero-APK, full 60fps + âm thanh)"
        )
        guide.setWordWrap(True)
        guide.setStyleSheet("font-size: 11px; color: #9ca3af; line-height: 1.3; border: none;")
        qr_lay.addWidget(guide)

        btn_regen = QPushButton("↻ Tạo mã QR mới")
        btn_regen.clicked.connect(self._regenerate_qr)
        qr_lay.addWidget(btn_regen)
        cols.addWidget(qr_box)

        # --- RIGHT: DEVICE LIST + MANUAL IP ---
        right_box = QFrame()
        right_box.setStyleSheet("QFrame { background: #1c1c25; border: 1px solid #2e2e3e; border-radius: 12px; }")
        r_lay = QVBoxLayout(right_box)
        r_lay.setContentsMargins(14, 10, 14, 10)
        r_lay.setSpacing(8)

        dev_hdr = QHBoxLayout()
        lbl_dt = QLabel("📲 Thiết bị sẵn sàng (USB & Wi-Fi)")
        lbl_dt.setStyleSheet("font-size: 13px; font-weight: 700; color: #ffffff; border: none;")
        btn_scan = QPushButton("🔄 Quét lại")
        btn_scan.clicked.connect(self._trigger_poll)
        dev_hdr.addWidget(lbl_dt)
        dev_hdr.addStretch(1)
        dev_hdr.addWidget(btn_scan)
        r_lay.addLayout(dev_hdr)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self.dev_container = QWidget()
        self.dev_container.setStyleSheet("background: transparent;")
        self.dev_list_lay = QVBoxLayout(self.dev_container)
        self.dev_list_lay.setContentsMargins(0, 0, 0, 0)
        self.dev_list_lay.setSpacing(8)
        self.dev_list_lay.addStretch(1)
        self.scroll.setWidget(self.dev_container)
        r_lay.addWidget(self.scroll, 1)

        pair_lbl = QLabel("Ghép đôi bằng mã 6 số (khi router chặn mDNS):")
        pair_lbl.setStyleSheet("font-size: 11px; color: #fbbf24; font-weight: 600; border: none;")
        r_lay.addWidget(pair_lbl)

        pair_row = QHBoxLayout()
        self.inp_pair_ip = QLineEdit()
        self.inp_pair_ip.setPlaceholderText("IP:Port ghép đôi (VD: 192.168.100.80:37481)")
        self.inp_pair_code = QLineEdit()
        self.inp_pair_code.setPlaceholderText("Mã 6 số")
        self.inp_pair_code.setFixedWidth(92)
        self.btn_pair_code = QPushButton("Ghép đôi")
        self.btn_pair_code.setObjectName("PrimaryBtn")
        self.btn_pair_code.clicked.connect(self._manual_pair_code)
        pair_row.addWidget(self.inp_pair_ip, 1)
        pair_row.addWidget(self.inp_pair_code)
        pair_row.addWidget(self.btn_pair_code)
        r_lay.addLayout(pair_row)

        man_lbl = QLabel("Kết nối nhanh bằng IP:Port (máy đã ghép đôi / Tailscale):")
        man_lbl.setStyleSheet("font-size: 11px; color: #9ca3af; border: none;")
        r_lay.addWidget(man_lbl)

        man_row = QHBoxLayout()
        self.inp_ip = QLineEdit()
        self.inp_ip.setPlaceholderText("VD: 192.168.100.80:41234 hoặc IP:5555")
        btn_conn_ip = QPushButton("Kết nối")
        btn_conn_ip.clicked.connect(self._manual_connect_ip)
        man_row.addWidget(self.inp_ip, 1)
        man_row.addWidget(btn_conn_ip)
        r_lay.addLayout(man_row)

        cols.addWidget(right_box, 1)
        tab_lay.addLayout(cols, 1)

        # ADB-only options row (kept cleanly inside ADB tab)
        adb_opts = QHBoxLayout()
        self.chk_awake = QCheckBox("Giữ sáng màn hình (Stay awake)")
        self.chk_awake.setChecked(True)
        self.chk_audio = QCheckBox("Truyền âm thanh Android")
        self.chk_audio.setChecked(True)
        adb_opts.addWidget(self.chk_awake)
        adb_opts.addSpacing(14)
        adb_opts.addWidget(self.chk_audio)
        adb_opts.addStretch(1)
        tab_lay.addLayout(adb_opts)

    def _start_companion_server(self) -> None:
        try:
            here = os.path.dirname(os.path.abspath(__file__))
            if here not in sys.path:
                sys.path.insert(0, here)
            import maus_companion
            self._companion_mod = maus_companion
        except Exception as e:
            self.lbl_cam_url.setStyleSheet("font-size: 11px; color: #f87171; border: none;")
            self.lbl_cam_url.setText(f"⚠ Không nạp được maus_companion.py: {e}")
            return

        ips = self._companion_mod.detect_local_ipv4_addresses()
        self.cmb_cam_ip.blockSignals(True)
        self.cmb_cam_ip.clear()
        for ip, label in ips:
            self.cmb_cam_ip.addItem(label, ip)
        self.cmb_cam_ip.blockSignals(False)

        self._companion_srv = self._companion_mod.CompanionServer(
            on_client_connected=lambda sock, addr, hello: self.companion_connected.emit(sock, addr, hello),
            max_size_getter=lambda: int(self.cmb_res.currentData() or 1280),
        )
        if ips:
            self._companion_srv.set_host_ip(ips[0][0])
        ok, msg = self._companion_srv.start()
        if not ok:
            self.lbl_cam_url.setStyleSheet("font-size: 11px; color: #f87171; border: none;")
            self.lbl_cam_url.setText(f"⚠ {msg}")
            return
        self._refresh_companion_qr()

    def _refresh_companion_qr(self) -> None:
        if self._companion_srv is None:
            return
        url = self._companion_srv.qr_url()
        self.lbl_cam_qr.setPixmap(render_qr_pixmap(url, 212))
        apk = self._companion_mod.find_lite_apk() if self._companion_mod else None
        apk_tag = f" • Lite {max(1, os.path.getsize(apk) // 1024)} KB" if apk else " • ⚠ Thiếu APK"
        self.lbl_cam_url.setStyleSheet(
            f"font-size: 11px; font-weight: 600; color: {'#4ade80' if apk else '#fbbf24'}; border: none;"
        )
        self.lbl_cam_url.setText(f"● Sẵn sàng{apk_tag}\n{url}")

    def _on_companion_ip_changed(self, _idx: int) -> None:
        if self._companion_srv is None:
            return
        ip = self.cmb_cam_ip.currentData()
        if ip:
            self._companion_srv.set_host_ip(str(ip))
            self._refresh_companion_qr()

    def _regen_companion_token(self) -> None:
        if self._companion_srv is None:
            return
        self._companion_srv.regenerate_token()
        self._refresh_companion_qr()
        self.mausshot_mod.notify("MausMirror", "Đã tạo mã phiên QR mới.")

    def _copy_companion_url(self) -> None:
        if self._companion_srv is None:
            return
        url = self._companion_srv.qr_url()
        _copy_text_cross_platform(url, self.mausshot_mod)
        self.mausshot_mod.notify("MausMirror", f"Đã copy link kết nối: {url}")

    def _push_companion_apk_usb(self) -> None:
        apk = self._companion_mod.find_companion_apk() if self._companion_mod else None
        if not apk:
            self.mausshot_mod.notify("MausMirror", "Không tìm thấy mausmirror-companion.apk trên PC.")
            return
        self.btn_usb_install_apk.setEnabled(False)
        self.btn_usb_install_apk.setText("Đang cài...")

        def worker() -> None:
            devs = [d for d in self.adb_mgr.list_devices() if d.get("state") == "device"]
            if not devs:
                self.usb_wifi_done.emit(False, "", "Không thấy máy Android nào đang cắm USB/ADB.")
                return
            msgs = []
            ok_any = False
            for d in devs:
                ok, m = self.adb_mgr.install_apk(d["serial"], apk)
                ok_any = ok_any or ok
                msgs.append(f"{d['model']}: {'OK' if ok else m}")
            self.usb_wifi_done.emit(ok_any, "", "Cài MausMirror.apk → " + " | ".join(msgs))

        threading.Thread(target=worker, daemon=True).start()

    def _show_hub_again(self) -> None:
        self.show()
        self.raise_()
        self.activateWindow()

    def _on_companion_client(self, sock, addr, hello: dict) -> None:
        if self._companion_mod is None:
            try:
                sock.close()
            except Exception:
                pass
            return
        sid = f"cam_{uuid.uuid4().hex[:8]}"
        win = self._companion_mod.CompanionMirrorWindow(
            session_id=sid,
            sock=sock,
            addr=addr,
            hello=hello,
            mausshot_mod=self.mausshot_mod,
            record_card_cls=PhoneRecordResultCard,
            on_open_hub=self._show_hub_again,
            hub_widget=self,
        )
        win.session_closed.connect(self._on_companion_closed)
        win.show()
        win.raise_()
        win.activateWindow()
        self.active_companions[sid] = win
        self._rebuild_companion_rows()
        # Auto-hide QR Hub so it never blocks the live phone mirror window
        self.hide()
        self.mausshot_mod.notify("MausMirror", f"Đã kết nối {hello.get('model') or addr[0]}! (Bấm + trên cửa sổ để mở lại Hub)")

    def _on_companion_closed(self, sid: str) -> None:
        w = self.active_companions.pop(sid, None)
        if w is not None:
            w.deleteLater()
        self._rebuild_companion_rows()
        if self.standalone and not self.isVisible() and not self.active_docks and not self.active_companions:
            self.cleanup()
            QApplication.quit()

    def _rebuild_companion_rows(self) -> None:
        while self.cam_list_lay.count() > 0:
            item = self.cam_list_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

        if not self.active_companions:
            empty = QLabel("Chưa có máy nào đang chiếu qua QR Camera thường.\nQuét mã QR bên trái để bắt đầu ngay!")
            empty.setWordWrap(True)
            empty.setAlignment(Qt.AlignCenter)
            empty.setStyleSheet("color: #717186; font-size: 12px; padding: 18px 8px; border: none;")
            self.cam_list_lay.addWidget(empty)
            self.cam_list_lay.addStretch(1)
            return

        for sid, win in list(self.active_companions.items()):
            card = QFrame()
            card.setStyleSheet("QFrame { background: #232330; border: 1px solid #353548; border-radius: 9px; }")
            cl = QHBoxLayout(card)
            cl.setContentsMargins(10, 7, 10, 7)
            lbl = QLabel(f"🟢 {win.model} ({win.addr[0]}) • {win.enc_w}×{win.enc_h}")
            lbl.setStyleSheet("font-size: 12px; font-weight: 700; color: #f4f4f6; border: none;")
            btn_show = QPushButton("Hiện")
            btn_show.clicked.connect(lambda _c=False, w=win: (w.showNormal(), w.raise_(), w.activateWindow()))
            btn_stop = QPushButton("Ngắt")
            btn_stop.setObjectName("DangerBtn")
            btn_stop.clicked.connect(lambda _c=False, w=win: w.close())
            cl.addWidget(lbl, 1)
            cl.addWidget(btn_show)
            cl.addWidget(btn_stop)
            self.cam_list_lay.addWidget(card)
        self.cam_list_lay.addStretch(1)

    def _refresh_runtime_banner(self) -> None:
        sc_bin, ver_s, ok_mod = ScrcpyRuntimeManager.find_scrcpy()
        adb_bin = self.adb_mgr.adb_bin()
        if ok_mod and sc_bin and adb_bin:
            self.lbl_rt.setText(f"✅ Sẵn sàng: scrcpy v{ver_s} + ADB (hỗ trợ Android 12–16, điều khiển 60fps & âm thanh)")
            self.lbl_rt.setStyleSheet("font-size: 12px; color: #4ade80; font-weight: 600; border: none;")
            self.btn_dl_rt.setVisible(False)
        elif sc_bin and not ok_mod:
            self.lbl_rt.setText(
                f"⚠ Bản scrcpy hệ thống quá cũ (v{ver_s} — lỗi trên Android 14+ & thiếu âm thanh). Bấm tải bản mới 1 lần:"
            )
            self.lbl_rt.setStyleSheet("font-size: 12px; color: #fbbf24; font-weight: 600; border: none;")
            self.btn_dl_rt.setVisible(True)
        else:
            self.lbl_rt.setText("⚠ Chưa có scrcpy mới trên máy — Bấm nút bên phải để tự tải scrcpy + adb (không cần sudo):")
            self.lbl_rt.setStyleSheet("font-size: 12px; color: #fbbf24; font-weight: 600; border: none;")
            self.btn_dl_rt.setVisible(True)

    def _regenerate_qr(self) -> None:
        self._qr_paired_lock = False
        self.svc_name, self.svc_pass, self.qr_payload = self.adb_mgr.generate_qr_credentials()
        self.lbl_qr_img.setPixmap(render_qr_pixmap(self.qr_payload, 232))
        self.lbl_qr_status.setStyleSheet("font-size: 11px; font-weight: 600; color: #c084fc; border: none;")
        self.lbl_qr_status.setText("● Đã tạo mã QR mới — sẵn sàng quét...")

    def _trigger_poll(self) -> None:
        if self._polling_busy:
            return
        self._polling_busy = True
        svc_name = self.svc_name
        svc_pass = self.svc_pass
        check_qr = not self._qr_paired_lock

        def worker() -> None:
            qr_st, qr_det = ("waiting", "")
            try:
                devs = self.adb_mgr.list_devices()
                if check_qr:
                    qr_st, qr_det = self.adb_mgr.try_pair_and_connect(svc_name, svc_pass)
                if self.adb_mgr.auto_connect_mdns_devices():
                    devs = self.adb_mgr.list_devices()
            except Exception as e:
                devs = []
                qr_st, qr_det = ("error", str(e))
            self.devices_polled.emit(devs, qr_st, qr_det)

        threading.Thread(target=worker, daemon=True).start()

    def _on_poll_result(self, devs: list, qr_st: str, qr_det: str) -> None:
        self._polling_busy = False
        if qr_st == "connected" and qr_det:
            self._qr_paired_lock = True
            self.lbl_qr_status.setStyleSheet("font-size: 11px; font-weight: 700; color: #4ade80; border: none;")
            self.lbl_qr_status.setText(f"✅ Đã ghép nối {qr_det}! Đang mở màn hình...")
            self.mausshot_mod.notify("MausMirror", f"Đã kết nối không dây {qr_det} qua QR!")
            self._launch_mirror_for_serial(qr_det, devs)
        elif qr_st == "paired_connecting":
            self.lbl_qr_status.setStyleSheet("font-size: 11px; font-weight: 600; color: #38bdf8; border: none;")
            self.lbl_qr_status.setText(f"🔗 Đã ghép đôi {qr_det}, đang đợi cổng kết nối...")
        elif qr_st == "waiting_other":
            self.lbl_qr_status.setStyleSheet("font-size: 11px; font-weight: 600; color: #fbbf24; border: none;")
            self.lbl_qr_status.setText(f"📡 Thấy máy đang mở ghép đôi ({qr_det}) nhưng khác phiên QR — bấm Tạo mã QR mới hoặc dùng mã 6 số.")
        elif qr_st == "error" and qr_det:
            self.lbl_qr_status.setStyleSheet("font-size: 11px; font-weight: 600; color: #f87171; border: none;")
            self.lbl_qr_status.setText(f"⚠ {qr_det[:90]}")

        self._rebuild_device_rows(devs)

        if self.auto_serial:
            target_s = self.auto_serial
            self.auto_serial = ""
            self._launch_mirror_for_serial(target_s, devs)

    def _rebuild_device_rows(self, devs: list[dict]) -> None:
        while self.dev_list_lay.count() > 0:
            item = self.dev_list_lay.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

        if not devs:
            empty = QLabel(
                "Chưa thấy thiết bị nào.\n\n"
                "• Quét mã QR bên trái (Android 11+ bật Gỡ lỗi không dây)\n"
                "• Hoặc cắm cáp USB bật USB Debugging để chuyển qua Wi-Fi 1 bấm."
            )
            empty.setWordWrap(True)
            empty.setAlignment(Qt.AlignCenter)
            empty.setStyleSheet("color: #717186; font-size: 12px; padding: 26px 10px; border: none;")
            self.dev_list_lay.addWidget(empty)
            self.dev_list_lay.addStretch(1)
            return

        for d in devs:
            row_card = QFrame()
            row_card.setStyleSheet(
                "QFrame { background: #232330; border: 1px solid #353548; border-radius: 9px; }"
            )
            rl = QHBoxLayout(row_card)
            rl.setContentsMargins(10, 8, 10, 8)
            rl.setSpacing(8)

            badge = "📶 Wi-Fi" if d["is_wireless"] else "🔌 USB"
            ver_tag = f" • Android {d['android']}" if d.get("android") else ""
            state = d["state"]
            is_mirroring = d["serial"] in self.active_docks

            info_col = QVBoxLayout()
            info_col.setSpacing(2)
            lbl_m = QLabel(f"{d['model']}{ver_tag}  [{badge}]")
            lbl_m.setStyleSheet("font-size: 12px; font-weight: 700; color: #f4f4f6; border: none;")
            sub_txt = d["serial"] if state == "device" else f"{d['serial']} — ⚠ Hãy bấm 'Cho phép USB Debugging' trên điện thoại"
            lbl_s = QLabel(sub_txt)
            lbl_s.setStyleSheet(
                f"font-size: 11px; color: {'#fbbf24' if state != 'device' else '#9ca3af'}; border: none;"
            )
            info_col.addWidget(lbl_m)
            info_col.addWidget(lbl_s)
            rl.addLayout(info_col, 1)

            if state == "device" and not d["is_wireless"]:
                btn_wifi = QPushButton("📶 Rút cáp")
                btn_wifi.setToolTip("Bật ADB không dây cho máy này để rút cáp USB dùng tiếp qua Wi-Fi")
                btn_wifi.clicked.connect(lambda _c=False, s=d["serial"]: self._switch_to_wifi(s))
                rl.addWidget(btn_wifi)

            btn_play = QPushButton("🟢 Đang chiếu" if is_mirroring else "▶ Chiếu ngay")
            btn_play.setObjectName("GreenBtn" if is_mirroring else "PrimaryBtn")
            btn_play.setEnabled(state == "device" and not is_mirroring)
            btn_play.clicked.connect(lambda _c=False, dev=d: self._on_click_mirror(dev))
            rl.addWidget(btn_play)

            self.dev_list_lay.addWidget(row_card)

        self.dev_list_lay.addStretch(1)

    def _switch_to_wifi(self, serial: str) -> None:
        self.mausshot_mod.notify("MausMirror", f"Đang chuyển {serial} sang kết nối Wi-Fi...")

        def worker() -> None:
            ok, ep, msg = self.adb_mgr.switch_usb_to_wifi(serial)
            self.usb_wifi_done.emit(ok, ep, msg)

        threading.Thread(target=worker, daemon=True).start()

    def _manual_pair_code(self) -> None:
        ep = self.inp_pair_ip.text().strip()
        code = self.inp_pair_code.text().strip()
        if not ep or not code:
            self.mausshot_mod.notify("MausMirror", "Hãy nhập đủ IP:Port ghép đôi và mã 6 số trên điện thoại.")
            return
        self.btn_pair_code.setEnabled(False)
        self.btn_pair_code.setText("Đang ghép...")

        def worker() -> None:
            ok, conn_ep, msg = self.adb_mgr.pair_with_code(ep, code)
            self.usb_wifi_done.emit(ok, conn_ep, msg)

        threading.Thread(target=worker, daemon=True).start()

    def _on_usb_wifi_done(self, ok: bool, conn_ep: str, msg: str) -> None:
        if hasattr(self, "btn_pair_code"):
            self.btn_pair_code.setEnabled(True)
            self.btn_pair_code.setText("Ghép đôi")
        if hasattr(self, "btn_usb_install_apk"):
            self.btn_usb_install_apk.setEnabled(True)
            self.btn_usb_install_apk.setText("📥 Cài bản Full qua USB")
        if ok and conn_ep:
            self.inp_pair_ip.clear()
            self.inp_pair_code.clear()
        self.mausshot_mod.notify("MausMirror", msg)
        self._trigger_poll()

    def _manual_connect_ip(self) -> None:
        ep = self.inp_ip.text().strip()
        if not ep:
            return
        if ":" not in ep:
            ep += ":5555"

        def worker() -> None:
            rc, out, err = self.adb_mgr.run_adb(["connect", ep], timeout=6.0)
            ok = rc == 0 and ("connected to" in out.lower() or "already connected" in out.lower())
            if ok:
                _save_known_device(ep)
            msg = f"Đã kết nối {ep}!" if ok else f"Không kết nối được {ep}: {err or out}"
            self.usb_wifi_done.emit(ok, ep, msg)

        threading.Thread(target=worker, daemon=True).start()

    def _start_runtime_download(self, auto_launch_serial: str = "") -> None:
        if self._downloading_rt:
            return
        self._downloading_rt = True
        self.btn_dl_rt.setEnabled(False)
        self.rt_progress.setValue(0)
        self.rt_progress.setVisible(True)

        def worker() -> None:
            ok, msg = ScrcpyRuntimeManager.download_modern_scrcpy(
                status_cb=lambda m, p: self.runtime_dl_progress.emit(m, p)
            )
            self.runtime_dl_done.emit(ok, msg, auto_launch_serial)

        threading.Thread(target=worker, daemon=True).start()

    def _on_rt_progress(self, msg: str, pct: int) -> None:
        self.lbl_rt.setText(msg)
        self.rt_progress.setValue(pct)

    def _on_rt_done(self, ok: bool, msg: str, auto_launch_serial: str) -> None:
        self._downloading_rt = False
        self.btn_dl_rt.setEnabled(True)
        self.rt_progress.setVisible(False)
        self._refresh_runtime_banner()
        self.mausshot_mod.notify("MausMirror", msg)
        if ok and auto_launch_serial:
            devs = self.adb_mgr.list_devices()
            self._launch_mirror_for_serial(auto_launch_serial, devs)

    def _launch_mirror_for_serial(self, serial: str, devs: list[dict]) -> None:
        for d in devs:
            if d["serial"] == serial and d["state"] == "device":
                self._on_click_mirror(d)
                return
        self._on_click_mirror({"serial": serial, "model": serial, "state": "device", "is_wireless": ":" in serial})

    def _on_click_mirror(self, dev: dict) -> None:
        serial = dev["serial"]
        if serial in self.active_docks:
            return

        sc_bin, _ver_s, ok_mod = ScrcpyRuntimeManager.find_scrcpy()
        if not sc_bin or not ok_mod:
            # Automatically download modern scrcpy v5.x first, then auto-launch!
            self._start_runtime_download(auto_launch_serial=serial)
            return

        model = dev.get("model") or serial
        win_title = f"MausMirror • {model} ({serial})"
        max_res = int(self.cmb_res.currentData() or 0)
        stay_awake = self.chk_awake.isChecked()
        audio_on = self.chk_audio.isChecked()

        cmd = [sc_bin, "-s", serial, "--window-title", win_title]
        if max_res > 0:
            cmd.extend(["--max-size", str(max_res)])
        if stay_awake and not dev.get("is_wireless", False):
            # --stay-awake works over USB and wireless on Android; guard gently
            cmd.append("--stay-awake")
        elif stay_awake:
            cmd.append("--stay-awake")
        if not audio_on:
            cmd.append("--no-audio")

        env = os.environ.copy()
        adb_path = self.adb_mgr.adb_bin()
        if adb_path:
            env["ADB"] = adb_path

        try:
            proc = subprocess.Popen(
                cmd,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                **_subproc_kwargs(),
            )
        except Exception as e:
            self.mausshot_mod.notify("MausMirror", f"Không khởi chạy được scrcpy: {e}")
            return

        dock = MausMirrorDock(
            adb_mgr=self.adb_mgr,
            scrcpy_bin=sc_bin,
            serial=serial,
            model=model,
            scrcpy_proc=proc,
            window_title=win_title,
            audio_on=audio_on,
            mausshot_mod=self.mausshot_mod,
        )
        dock.session_closed.connect(self._on_dock_closed)
        dock.show()
        self.active_docks[serial] = dock
        self._trigger_poll()

    def _on_dock_closed(self, serial: str) -> None:
        dock = self.active_docks.pop(serial, None)
        if dock is not None:
            dock.deleteLater()
        self._trigger_poll()
        if self.standalone and not self.isVisible() and not self.active_docks and not self.active_companions:
            self.cleanup()
            QApplication.quit()

    def _on_close_hub(self) -> None:
        self.hide()
        if self.standalone and not self.active_docks and not self.active_companions:
            self.cleanup()
            QApplication.quit()

    def cleanup(self) -> None:
        self.poll_timer.stop()
        self.adb_mgr.mdns_fallback.stop()
        if self._companion_srv is not None:
            self._companion_srv.stop()

    def closeEvent(self, event) -> None:
        if not self.active_docks and not self.active_companions:
            self.cleanup()
        super().closeEvent(event)

    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.LeftButton:
            self._drag = e.globalPos() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, e) -> None:
        if (e.buttons() & Qt.LeftButton) and not self._drag.isNull():
            self.move(e.globalPos() - self._drag)


def run_mirror_standalone(mausshot_mod, auto_serial: str = "") -> None:
    """Entrypoint for `mausshot --mirror` CLI invocation."""
    import signal

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    if hasattr(mausshot_mod, "build_app_icon"):
        app.setWindowIcon(mausshot_mod.build_app_icon())

    hub = MausMirrorHubDialog(mausshot_mod, standalone=True, auto_serial=auto_serial)
    hub.show()
    hub.raise_()
    hub.activateWindow()

    def handle_sig(_signum, _frame) -> None:
        for d in list(hub.active_docks.values()):
            d.close_session()
        for c in list(hub.active_companions.values()):
            c.close()
        hub.cleanup()
        app.quit()

    signal.signal(signal.SIGINT, handle_sig)
    signal.signal(signal.SIGTERM, handle_sig)
    pump = QTimer()
    pump.timeout.connect(lambda: None)
    pump.start(200)

    app.exec_()
