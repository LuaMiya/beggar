#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""dstopup — DeepSeek 平台自动充值：登录 / 余额 / 充值二维码 / 支付轮询。

零第三方依赖：只用标准库，内置 QR 码编码器（ISO/IEC 18004）与 PNG 写出器。

    dstopup login --email you@x.com --password '***' --save-creds
    dstopup qr --amount 10 --png qr.png
    dstopup poll --order <payment_order_id>
    dstopup balance
    dstopup devices

凭据默认存在 ~/.config/dstopup/token.json（权限 0600）。
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import uuid
import urllib.error
import urllib.request
import zlib

__version__ = "1.1.0"

BASE = "https://platform.deepseek.com"
CFG_DIR = os.path.join(os.path.expanduser("~"), ".config", "dstopup")
TOKEN_FILE = os.path.join(CFG_DIR, "token.json")
UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
)
TERMINAL_STATES = {"SUCCESS", "FAILED", "REFUNDED", "CHARGEBACK"}


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
def _headers(token: str | None = None, *, json_body: bool = True) -> dict:
    h = {
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Origin": BASE,
        "Referer": BASE + "/top_up",
        "x-client-platform": "web",
        "x-client-version": "1.0.1",
        "x-client-bundle-id": "com.deepseek.chat",
        "x-client-locale": "zh_CN",
        "x-client-timezone-offset": "480",
    }
    if json_body:
        h["Content-Type"] = "application/json"
    if token:
        h["Authorization"] = "Bearer " + token
    return h


def call(method: str, path: str, body=None, token: str | None = None, timeout: int = 30):
    """发一个请求，返回 (http_status, json_dict)。非 JSON 也尽量不炸。"""
    url = path if path.startswith("http") else BASE + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=_headers(token), method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            status = r.status
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        status = e.code
    except Exception as e:  # 网络层
        return -1, {"_error": repr(e)}
    try:
        return status, json.loads(raw) if raw.strip() else {}
    except ValueError:
        return status, {"_raw": raw[:800]}


# --------------------------------------------------------------------------
# 本地状态（token / 账密）
# --------------------------------------------------------------------------
# token.json 是读-改-写：下单线程（asyncio.to_thread）、盯单协程、登录流程会同时动它。
# 同一进程内用这把可重入锁串起来；跨进程（起了两个 bot）没辙，那是文件格式本身的问题。
_STATE_LOCK = threading.RLock()


def state_read() -> dict:
    with _STATE_LOCK:
        try:
            with open(TOKEN_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}


def state_write(**kw) -> dict:
    with _STATE_LOCK:
        os.makedirs(CFG_DIR, exist_ok=True)
        st = state_read()
        st.update(kw)
        tmp = TOKEN_FILE + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=2)
        os.replace(tmp, TOKEN_FILE)
        return st


LOGIN_HINT = {
    2: "密码错误或账户不存在",
    10: "账号被封禁",
    11: "设备风控（换一个 --device-id 重试）",
    12: "手机号受限",
    13: "需要受信设备签名验证（MFA/ES256）",
    14: "需要短信/邮箱验证码",
}


# --------------------------------------------------------------------------
# QR 码编码器（ISO/IEC 18004，字节模式，版本 1-40，纠错级别 L/M/Q/H）
# 实现在这里是为了不依赖 qrencode / pillow / qrcode 之类的第三方包。
# --------------------------------------------------------------------------
_ECC_CODEWORDS_PER_BLOCK = (
    # ver: 0(占位) 1  2  3  4  5  6  7  8  9 10 11 12 13 14 15 16 17 18 19 20 21 22 23 24 25 26 27 28 29 30 31 32 33 34 35 36 37 38 39 40
    (-1,  7, 10, 15, 20, 26, 18, 20, 24, 30, 18, 20, 24, 26, 30, 22, 24, 28, 30, 28, 28, 28, 28, 30, 30, 26, 28, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30),  # L
    (-1, 10, 16, 26, 18, 24, 16, 18, 22, 22, 26, 30, 22, 22, 24, 24, 28, 28, 26, 26, 26, 26, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28, 28),  # M
    (-1, 13, 22, 18, 26, 18, 24, 18, 22, 20, 24, 28, 26, 24, 20, 30, 24, 28, 28, 26, 30, 28, 30, 30, 30, 30, 28, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30),  # Q
    (-1, 17, 28, 22, 16, 22, 28, 26, 26, 24, 28, 24, 28, 22, 24, 24, 30, 28, 28, 26, 28, 30, 24, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30, 30),  # H
)
_NUM_ECC_BLOCKS = (
    (-1, 1, 1, 1, 1, 1, 2, 2, 2, 2, 4,  4,  4,  4,  4,  6,  6,  6,  6,  7,  8,  8,  9,  9, 10, 12, 12, 12, 13, 14, 15, 16, 17, 18, 19, 19, 20, 21, 22, 24, 25),  # L
    (-1, 1, 1, 1, 2, 2, 4, 4, 4, 5, 5,  5,  8,  9,  9, 10, 10, 11, 13, 14, 16, 17, 17, 18, 20, 21, 23, 25, 26, 28, 29, 31, 33, 35, 37, 38, 40, 43, 45, 47, 49),  # M
    (-1, 1, 1, 2, 2, 4, 4, 6, 6, 8, 8,  8, 10, 12, 16, 12, 17, 16, 18, 21, 20, 23, 23, 25, 27, 29, 34, 34, 35, 38, 40, 43, 45, 48, 51, 53, 56, 59, 62, 65, 68),  # Q
    (-1, 1, 1, 2, 4, 4, 4, 5, 6, 8, 8, 11, 11, 16, 16, 18, 16, 19, 21, 25, 25, 25, 34, 30, 32, 35, 37, 40, 42, 45, 48, 51, 54, 57, 60, 63, 66, 70, 74, 77, 81),  # H
)
_ECL_INDEX = {"L": 0, "M": 1, "Q": 2, "H": 3}
# 纠错级别在格式信息里的编码
_ECL_FORMAT_BITS = {"L": 1, "M": 0, "Q": 3, "H": 2}

_PENALTY_N1, _PENALTY_N2, _PENALTY_N3, _PENALTY_N4 = 3, 3, 40, 10


def _gf_mul(x: int, y: int) -> int:
    """GF(2^8) 乘法，本原多项式 0x11D。"""
    z = 0
    for i in range(7, -1, -1):
        z = (z << 1) ^ ((z >> 7) * 0x11D)
        z ^= ((y >> i) & 1) * x
    return z & 0xFF


def _rs_divisor(degree: int) -> list:
    """生成多项式 (x - a^0)(x - a^1)...(x - a^(degree-1)) 的系数。"""
    result = [0] * degree
    result[-1] = 1
    root = 1
    for _ in range(degree):
        for j in range(degree):
            result[j] = _gf_mul(result[j], root)
            if j + 1 < degree:
                result[j] ^= result[j + 1]
        root = _gf_mul(root, 0x02)
    return result


def _rs_remainder(data: list, divisor: list) -> list:
    """Reed-Solomon 余数（即纠错码字）。"""
    result = [0] * len(divisor)
    for b in data:
        factor = b ^ result.pop(0)
        result.append(0)
        for i, coef in enumerate(divisor):
            result[i] ^= _gf_mul(coef, factor)
    return result


def _num_raw_data_modules(ver: int) -> int:
    """某版本矩阵里可用于数据的模块总数（未扣除功能图案）。"""
    result = (16 * ver + 128) * ver + 64
    if ver >= 2:
        numalign = ver // 7 + 2
        result -= (25 * numalign - 10) * numalign - 55
        if ver >= 7:
            result -= 36
    return result


def _num_data_codewords(ver: int, ecl: str) -> int:
    e = _ECL_INDEX[ecl]
    return (_num_raw_data_modules(ver) // 8
            - _ECC_CODEWORDS_PER_BLOCK[e][ver] * _NUM_ECC_BLOCKS[e][ver])


class QRCode:
    """一个已编码的 QR 符号。modules[y][x] 为 True 表示深色。"""

    def __init__(self, text: str, ecl: str = "M"):
        data = text.encode("utf-8")
        for ver in range(1, 41):
            cap = _num_data_codewords(ver, ecl) * 8
            cc_bits = 8 if ver <= 9 else 16
            need = 4 + cc_bits + len(data) * 8
            if need <= cap:
                break
        else:
            raise ValueError("内容太长，超过二维码版本 40 的容量")

        self.version = ver
        self.ecl = ecl
        self.size = ver * 4 + 17
        self.modules = [[False] * self.size for _ in range(self.size)]
        self.is_function = [[False] * self.size for _ in range(self.size)]

        self._draw_function_patterns()
        codewords = self._encode_data(data, ver, ecl)
        self._draw_codewords(self._add_ecc_and_interleave(codewords, ver, ecl))

        best_mask, best_pen = 0, None
        for m in range(8):
            self._apply_mask(m)
            self._draw_format_bits(m)
            pen = self._penalty()
            if best_pen is None or pen < best_pen:
                best_mask, best_pen = m, pen
            self._apply_mask(m)          # 撤销
        self._apply_mask(best_mask)
        self._draw_format_bits(best_mask)
        self.mask = best_mask

    # ---- 数据编码 ----
    def _encode_data(self, data: bytes, ver: int, ecl: str) -> list:
        bits = []

        def put(value: int, length: int):
            for i in range(length - 1, -1, -1):
                bits.append((value >> i) & 1)

        put(0b0100, 4)                       # 字节模式
        put(len(data), 8 if ver <= 9 else 16)
        for b in data:
            put(b, 8)

        cap = _num_data_codewords(ver, ecl) * 8
        put(0, min(4, cap - len(bits)))      # 终止符
        put(0, (-len(bits)) % 8)             # 补齐到字节边界

        codewords = []
        for i in range(0, len(bits), 8):
            v = 0
            for b in bits[i:i + 8]:
                v = (v << 1) | b
            codewords.append(v)
        pad = (0xEC, 0x11)
        while len(codewords) < _num_data_codewords(ver, ecl):
            codewords.append(pad[len(codewords) % 2])
        return codewords

    def _add_ecc_and_interleave(self, data: list, ver: int, ecl: str) -> list:
        e = _ECL_INDEX[ecl]
        numblocks = _NUM_ECC_BLOCKS[e][ver]
        ecclen = _ECC_CODEWORDS_PER_BLOCK[e][ver]
        raw = _num_raw_data_modules(ver) // 8
        numshort = numblocks - raw % numblocks
        shortlen = raw // numblocks
        divisor = _rs_divisor(ecclen)

        blocks = []
        k = 0
        for i in range(numblocks):
            datlen = shortlen - ecclen + (0 if i < numshort else 1)
            dat = data[k:k + datlen]
            k += datlen
            ecc = _rs_remainder(dat, divisor)
            if i < numshort:
                dat = dat + [0]
            blocks.append(dat + ecc)

        result = []
        for i in range(len(blocks[0])):
            for j, blk in enumerate(blocks):
                if i != shortlen - ecclen or j >= numshort:
                    result.append(blk[i])
        return result

    # ---- 矩阵绘制 ----
    def _set_fn(self, x: int, y: int, dark: bool):
        if 0 <= x < self.size and 0 <= y < self.size:
            self.modules[y][x] = dark
            self.is_function[y][x] = True

    def _draw_function_patterns(self):
        size = self.size
        for i in range(size):                       # 定位（timing）图案
            self._set_fn(6, i, i % 2 == 0)
            self._set_fn(i, 6, i % 2 == 0)

        for cx, cy in ((3, 3), (size - 4, 3), (3, size - 4)):
            for dy in range(-4, 5):
                for dx in range(-4, 5):
                    dist = max(abs(dx), abs(dy))
                    self._set_fn(cx + dx, cy + dy, dist != 2 and dist != 4)

        pos = self._alignment_positions()
        n = len(pos)
        skip = {(0, 0), (0, n - 1), (n - 1, 0)}
        for i in range(n):
            for j in range(n):
                if (i, j) in skip:
                    continue
                for dy in range(-2, 3):
                    for dx in range(-2, 3):
                        self._set_fn(pos[i] + dx, pos[j] + dy,
                                     max(abs(dx), abs(dy)) != 1)

        self._draw_version_bits()
        # 预先占位格式信息区（含固定深色模块），否则码字会被写进格式位
        self._draw_format_bits(0)

    def _alignment_positions(self) -> list:
        if self.version == 1:
            return []
        n = self.version // 7 + 2
        step = 26 if self.version == 32 else \
            (self.version * 4 + n * 2 + 1) // (n * 2 - 2) * 2
        result = [self.size - 7 - i * step for i in range(n - 1)] + [6]
        return list(reversed(result))

    def _draw_version_bits(self):
        if self.version < 7:
            return
        rem = self.version
        for _ in range(12):
            rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
        bits = self.version << 12 | rem
        for i in range(18):
            bit = (bits >> i) & 1
            a = self.size - 11 + i % 3
            b = i // 3
            self._set_fn(a, b, bit)
            self._set_fn(b, a, bit)

    def _draw_format_bits(self, mask: int):
        data = _ECL_FORMAT_BITS[self.ecl] << 3 | mask
        rem = data
        for _ in range(10):
            rem = (rem << 1) ^ ((rem >> 9) * 0x537)
        bits = (data << 10 | rem) ^ 0x5412

        def bit(i):
            return (bits >> i) & 1 == 1

        for i in range(6):
            self._set_fn(8, i, bit(i))
        self._set_fn(8, 7, bit(6))
        self._set_fn(8, 8, bit(7))
        self._set_fn(7, 8, bit(8))
        for i in range(9, 15):
            self._set_fn(14 - i, 8, bit(i))
        for i in range(8):
            self._set_fn(self.size - 1 - i, 8, bit(i))
        for i in range(8, 15):
            self._set_fn(8, self.size - 15 + i, bit(i))
        self._set_fn(8, self.size - 8, True)        # 固定的深色模块

    def _draw_codewords(self, data: list):
        size = self.size
        i = 0
        right = size - 1
        while right >= 1:
            if right == 6:
                right = 5
            for vert in range(size):
                for j in range(2):
                    x = right - j
                    upward = ((right + 1) & 2) == 0
                    y = (size - 1 - vert) if upward else vert
                    if not self.is_function[y][x] and i < len(data) * 8:
                        self.modules[y][x] = bool(
                            (data[i >> 3] >> (7 - (i & 7))) & 1)
                        i += 1
            right -= 2

    def _apply_mask(self, mask: int):
        for y in range(self.size):
            for x in range(self.size):
                if self.is_function[y][x]:
                    continue
                if mask == 0:
                    inv = (x + y) % 2 == 0
                elif mask == 1:
                    inv = y % 2 == 0
                elif mask == 2:
                    inv = x % 3 == 0
                elif mask == 3:
                    inv = (x + y) % 3 == 0
                elif mask == 4:
                    inv = (x // 3 + y // 2) % 2 == 0
                elif mask == 5:
                    inv = (x * y) % 2 + (x * y) % 3 == 0
                elif mask == 6:
                    inv = ((x * y) % 2 + (x * y) % 3) % 2 == 0
                else:
                    inv = ((x + y) % 2 + (x * y) % 3) % 2 == 0
                if inv:
                    self.modules[y][x] = not self.modules[y][x]

    # ---- 掩码评估（N1/N2/N3/N4 惩罚分）----
    def _penalty(self) -> int:
        size = self.size
        mods = self.modules
        score = 0

        for y in range(size):                        # 行
            run = 1
            for x in range(1, size):
                if mods[y][x] == mods[y][x - 1]:
                    run += 1
                else:
                    if run >= 5:
                        score += _PENALTY_N1 + (run - 5)
                    run = 1
            if run >= 5:
                score += _PENALTY_N1 + (run - 5)

        for x in range(size):                        # 列
            run = 1
            for y in range(1, size):
                if mods[y][x] == mods[y - 1][x]:
                    run += 1
                else:
                    if run >= 5:
                        score += _PENALTY_N1 + (run - 5)
                    run = 1
            if run >= 5:
                score += _PENALTY_N1 + (run - 5)

        for y in range(size - 1):                    # 2x2 同色块
            for x in range(size - 1):
                c = mods[y][x]
                if c == mods[y][x + 1] == mods[y + 1][x] == mods[y + 1][x + 1]:
                    score += _PENALTY_N2

        pat_a = [1, 0, 1, 1, 1, 0, 1, 0, 0, 0, 0]   # 类似定位图案
        pat_b = list(reversed(pat_a))

        def count_run(cells, pat):
            n = len(pat)
            hits = 0
            for i in range(len(cells) - n + 1):
                if all(cells[i + k] == pat[k] for k in range(n)):
                    hits += 1
            return hits

        for y in range(size):                        # N3
            row = [1 if v else 0 for v in mods[y]]
            score += (count_run(row, pat_a) + count_run(row, pat_b)) * _PENALTY_N3
        for x in range(size):
            col = [1 if mods[y][x] else 0 for y in range(size)]
            score += (count_run(col, pat_a) + count_run(col, pat_b)) * _PENALTY_N3

        dark = sum(1 for row in mods for v in row if v)      # N4
        total = size * size
        k = (abs(dark * 20 - total * 10) + total - 1) // total - 1
        score += max(0, k) * _PENALTY_N4
        return score


# --------------------------------------------------------------------------
# PNG 写出（8 位灰度，无第三方库）
# --------------------------------------------------------------------------
def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return (struct.pack(">I", len(data)) + tag + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))


def qr_png(qr: QRCode, path: str, scale: int = 8, border: int = 4) -> str:
    """把 QRCode 渲染成 PNG 并写入 path。"""
    dim = qr.size + border * 2
    px = dim * scale
    rows = []
    for y in range(dim):
        line = bytearray(b"\x00")          # 每行的 filter 类型：0 = None
        inside_y = border <= y < border + qr.size
        for x in range(dim):
            inside = inside_y and border <= x < border + qr.size
            dark = inside and qr.modules[y - border][x - border]
            line += b"\x00" * scale if dark else b"\xff" * scale
        # 每一像素行纵向重复 scale 次
        rows.extend([bytes(line)] * scale)
    raw = b"".join(rows)

    png = (b"\x89PNG\r\n\x1a\n"
           + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", px, px, 8, 0, 0, 0, 0))
           + _png_chunk(b"IDAT", zlib.compress(raw, 9))
           + _png_chunk(b"IEND", b""))
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(png)
    os.replace(tmp, path)
    return os.path.abspath(path)


def qr_ascii(qr: QRCode, border: int = 2) -> str:
    """终端里用半块字符画出二维码（浅色背景更易扫）。"""
    dim = qr.size + border * 2

    def dark(x, y):
        if not (border <= x < border + qr.size and border <= y < border + qr.size):
            return False
        return qr.modules[y - border][x - border]

    out = []
    for y in range(0, dim, 2):
        line = []
        for x in range(dim):
            top = dark(x, y)
            bot = dark(x, y + 1) if y + 1 < dim else False
            line.append("█" if top and bot else
                        "▀" if top else
                        "▄" if bot else " ")
        out.append("".join(line))
    return "\n".join(out)



# --------------------------------------------------------------------------
# 业务命令
# --------------------------------------------------------------------------
def _biz(status: int, payload: dict) -> tuple:
    """把 (status, json) 归一成 (ok, biz_code, biz_data, msg)。

    平台常见返回：{code, msg, data:{biz_code, biz_msg, biz_data}}
    """
    if status == -1:
        return False, -1, None, payload.get("_error", "网络错误")
    if not isinstance(payload, dict):
        return False, -1, None, "非 JSON 响应"
    code = payload.get("code")
    if code not in (0, None):
        return False, code, None, payload.get("msg") or str(code)
    data = payload.get("data") or {}
    bc = data.get("biz_code")
    return (bc == 0), bc, data.get("biz_data"), data.get("biz_msg") or ""


def cmd_login(args) -> int:
    st = state_read()
    email = args.email or st.get("email")
    password = args.password or st.get("password")
    if args.password_stdin:
        password = sys.stdin.readline().rstrip("\n")
    if not email or not password:
        print(json.dumps({"ok": False, "error": "缺少邮箱或密码"}, ensure_ascii=False))
        return 2

    device_id = args.device_id or st.get("device_id") or str(uuid.uuid4())
    body = {
        "email": email,
        "mobile": "",
        "area_code": "",
        "password": password,
        "device_id": device_id,
        "os": "web",
        "credential_id": "",          # 必须存在，空串即可
    }
    status, payload = call("POST", "/auth-api/v0/users/login", body)
    ok, bc, bd, msg = _biz(status, payload)
    if not ok or not isinstance(bd, dict):
        print(json.dumps({
            "ok": False, "http": status, "biz_code": bc,
            "error": LOGIN_HINT.get(bc, msg or "登录失败"),
        }, ensure_ascii=False))
        return 1

    user = bd.get("user") or {}
    token = user.get("token")
    if not token:
        print(json.dumps({"ok": False, "error": "响应里没有 token",
                          "_keys": sorted(bd.keys())}, ensure_ascii=False))
        return 1

    save = {"token": token, "device_id": device_id, "email": email,
            "user_id": user.get("id"), "logged_in_at": int(time.time())}
    if args.save_creds:
        save["password"] = password
    state_write(**save)
    print(json.dumps({
        "ok": True, "user_id": user.get("id"), "email": email,
        "saved": TOKEN_FILE, "creds_saved": bool(args.save_creds),
    }, ensure_ascii=False))
    return 0


# token 失效的返回码：40002 Missing Token / 40003 Authorization Failed
TOKEN_DEAD_CODES = {40002, 40003}


def _relogin(st: dict) -> str | None:
    """用已保存的账密换一个新 token。失败返回 None。"""
    email, password = st.get("email"), st.get("password")
    if not (email and password):
        return None
    body = {
        "email": email, "mobile": "", "area_code": "", "password": password,
        "device_id": st.get("device_id") or str(uuid.uuid4()),
        "os": "web", "credential_id": "",
    }
    status, payload = call("POST", "/auth-api/v0/users/login", body)
    ok, _, bd, _ = _biz(status, payload)
    token = ((bd or {}).get("user") or {}).get("token") if ok else None
    if token:
        state_write(token=token, logged_in_at=int(time.time()))
        print("（token 已过期，用保存的账密自动重登成功）", file=sys.stderr)
    return token


def call_auth(method: str, path: str, body=None, timeout: int = 30):
    """带 token 的请求；token 失效时用保存的账密自动重登一次再重试。"""
    st = state_read()
    tok = st.get("token")
    status, payload = call(method, path, body, token=tok, timeout=timeout)
    code = payload.get("code") if isinstance(payload, dict) else None
    if code in TOKEN_DEAD_CODES:
        new = _relogin(st)
        if new:
            status, payload = call(method, path, body, token=new, timeout=timeout)
    return status, payload


def _need_token() -> str | None:
    st = state_read()
    tok = st.get("token")
    if not tok:
        print(json.dumps({"ok": False,
                          "error": "未登录，先跑 dstopup login 或 export 账密"},
                         ensure_ascii=False))
    return tok


def cmd_balance(args) -> int:
    tok = _need_token()
    if not tok:
        return 2
    status, payload = call_auth("GET", "/api/v0/users/get_user_summary")
    ok, bc, bd, msg = _biz(status, payload)
    if not ok:
        print(json.dumps({"ok": False, "http": status, "biz_code": bc,
                          "error": msg or "取余额失败"}, ensure_ascii=False))
        return 1
    bd = bd or {}
    print(json.dumps({
        "ok": True,
        "balance": bd.get("balance"),
        "currency": bd.get("currency"),
        "raw": {k: bd.get(k) for k in
                ("balance", "currency", "email", "mobile", "name")
                if k in bd},
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_devices(args) -> int:
    tok = _need_token()
    if not tok:
        return 2
    status, payload = call_auth("GET", "/auth_token/list")
    ok, bc, bd, msg = _biz(status, payload)
    if not ok:
        print(json.dumps({"ok": False, "http": status, "biz_code": bc,
                          "error": msg or "取设备列表失败"}, ensure_ascii=False))
        return 1
    items = []
    for t in ((bd or {}).get("auth_tokens") or []):
        items.append({k: t.get(k) for k in
                      ("id", "device_id", "device_model", "created_at",
                       "last_used_at", "current") if k in t})
    print(json.dumps({"ok": True, "count": len(items), "devices": items},
                     ensure_ascii=False, indent=2))
    return 0


ALLOWED_AMOUNTS = {"0.01", "1", "10", "50", "100", "200", "500", "1000"}


def cmd_qr(args) -> int:
    tok = _need_token()
    if not tok:
        return 2

    amount = str(args.amount).strip()
    if args.strict and amount not in ALLOWED_AMOUNTS:
        print(json.dumps({"ok": False,
                          "error": f"金额 {amount} 不在白名单 {sorted(ALLOWED_AMOUNTS)}"},
                         ensure_ascii=False))
        return 2

    body = {
        "order_info": {
            "payment_method_type": (args.method or "WECHAT").upper(),
            "fallback_method_type": (args.fallback or "ALIPAY").upper(),
            "amount": amount,          # 必须是字符串
            "currency": "CNY",
            "wechat_auth_code": None,
            "request_id": uuid.uuid4().hex,
        },
        "terminal_type": "WEB",
        "os_type": None,
        "shumei_device_id": None,
    }
    status, payload = call_auth("POST", "/api/v1/payments", body)
    ok, bc, bd, msg = _biz(status, payload)
    if not ok or not isinstance(bd, dict):
        print(json.dumps({"ok": False, "http": status, "biz_code": bc,
                          "error": msg or "下单失败", "raw": payload},
                         ensure_ascii=False))
        return 1

    url = bd.get("url")
    order_id = bd.get("payment_order_id")
    if not url:
        print(json.dumps({"ok": False, "error": "响应里没有支付 URL", "raw": bd},
                         ensure_ascii=False))
        return 1

    out = {"ok": True, "amount": amount, "url": url, "order_id": order_id,
           "payment_method": body["order_info"]["payment_method_type"]}

    if args.ascii:
        out["ascii"] = qr_ascii(QRCode(url, args.ecl), border=2)
    png = args.png
    if png and not args.no_png:
        out["png"] = qr_png(QRCode(url, args.ecl), png, scale=args.scale, border=4)
    if not png and not args.ascii and not args.no_png:
        png = args.out or os.path.join(os.getcwd(), f"dsqr_{order_id or int(time.time())}.png")
        out["png"] = qr_png(QRCode(url, args.ecl), png, scale=args.scale, border=4)

    st = state_read()
    orders = st.get("orders") or []
    orders.append({"order_id": order_id, "amount": amount,
                   "created_at": int(time.time()), "status": "CREATED"})
    state_write(orders=orders[-50:])

    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_poll(args) -> int:
    tok = _need_token()
    if not tok:
        return 2

    order_id = args.order
    if not order_id:
        orders = state_read().get("orders") or []
        if not orders:
            print(json.dumps({"ok": False, "error": "没有订单，先跑 dstopup qr"},
                             ensure_ascii=False))
            return 2
        order_id = orders[-1]["order_id"]

    deadline = time.time() + args.timeout
    last = None
    while True:
        status, payload = call_auth("POST", f"/api/v1/payments/{order_id}/capture")
        ok, bc, bd, msg = _biz(status, payload)
        if ok and isinstance(bd, dict):
            order = bd.get("order") or {}
            last = order.get("status")
            if args.verbose:
                print(f"[{time.strftime('%H:%M:%S')}] {last}", file=sys.stderr)
            if last in TERMINAL_STATES:
                print(json.dumps({
                    "ok": last == "SUCCESS", "order_id": order_id,
                    "status": last, "paid_at": order.get("paid_at"),
                    "amount": order.get("amount"),
                }, ensure_ascii=False, indent=2))
                st = state_read()
                for o in (st.get("orders") or []):
                    if o.get("order_id") == order_id:
                        o["status"] = last
                state_write(orders=st.get("orders") or [])
                return 0 if last == "SUCCESS" else 1
        elif args.verbose:
            print(f"[{time.strftime('%H:%M:%S')}] 查询失败 http={status} {msg}",
                  file=sys.stderr)

        if time.time() >= deadline:
            print(json.dumps({"ok": False, "order_id": order_id,
                              "status": last, "error": "轮询超时"},
                             ensure_ascii=False))
            return 3
        time.sleep(args.interval)


# --------------------------------------------------------------------------
# 短信验证码登录
#
# 平台对「密码登录」做了设备风控：/auth-api/v0/users/login 在无头环境下面
# 永远返回 biz_code 11 RISK_DEVICE_DETECTED。短信登录这条路反而只要求一个
# guest PoW 头（x-ds-guest-pow-response），过了就能登录。
#
# 唯一门槛是发短信时的数美 spatial_select 图形验证码——它必须在真实浏览器
# 里点。这里用 CDP 远程控制 headless Chromium：截图 -> 纯 Python 解 PNG ->
# 颜色连通域找目标物体 -> dispatchMouseEvent 点击。整条链路零第三方依赖。
# --------------------------------------------------------------------------

# --- DeepSeekHashV1：keccak-f[1600]，但只跑 1..23 轮（JS 实现跳过了第 0 轮） ---
_RC = (
    0x0000000000000001, 0x0000000000008082, 0x800000000000808A, 0x8000000080008000,
    0x000000000000808B, 0x0000000080000001, 0x8000000080008081, 0x8000000000008009,
    0x000000000000008A, 0x0000000000000088, 0x0000000080008009, 0x000000008000000A,
    0x000000008000808B, 0x800000000000008B, 0x8000000000008089, 0x8000000000008003,
    0x8000000000008002, 0x8000000000000080, 0x000000000000800A, 0x800000008000000A,
    0x8000000080008081, 0x8000000000008080, 0x0000000080000001, 0x8000000080008008,
)
_ROT = ((0, 36, 3, 41, 18), (1, 44, 10, 45, 2), (62, 6, 43, 15, 61),
        (28, 55, 25, 21, 56), (27, 20, 39, 8, 14))
_M64 = (1 << 64) - 1
_POW_RATE = 136


def _keccak_f(a):
    for rnd in range(1, 24):
        c = [a[x][0] ^ a[x][1] ^ a[x][2] ^ a[x][3] ^ a[x][4] for x in range(5)]
        d = [c[(x - 1) % 5] ^ (((c[(x + 1) % 5] << 1) | (c[(x + 1) % 5] >> 63)) & _M64)
             for x in range(5)]
        for x in range(5):
            ax, dx = a[x], d[x]
            for y in range(5):
                ax[y] ^= dx
        b = [[0] * 5 for _ in range(5)]
        for x in range(5):
            for y in range(5):
                v = a[x][y]
                r = _ROT[x][y]
                b[y][(2 * x + 3 * y) % 5] = ((v << r) | (v >> (64 - r))) & _M64 if r else v
        for x in range(5):
            bx, bx1, bx2, ax = b[x], b[(x + 1) % 5], b[(x + 2) % 5], a[x]
            for y in range(5):
                ax[y] = bx[y] ^ ((~bx1[y]) & _M64 & bx2[y])
        a[0][0] ^= _RC[rnd]
    return a


def _pow_digest(prefix, suffix):
    msg = bytearray(prefix + suffix)
    msg.append(0x06)
    while len(msg) % _POW_RATE:
        msg.append(0)
    msg[-1] |= 0x80
    a = [[0] * 5 for _ in range(5)]
    for off in range(0, len(msg), _POW_RATE):
        blk = msg[off:off + _POW_RATE]
        for i in range(_POW_RATE // 8):
            a[i % 5][i // 5] ^= int.from_bytes(blk[i * 8:i * 8 + 8], "little")
        a = _keccak_f(a)
    out = bytearray()
    for i in range(4):
        out += a[i % 5][i // 5].to_bytes(8, "little")
    return out.hex()


def pow_solve(salt: str, expire_at: int, challenge: str, difficulty: int = 80000):
    prefix = (salt + "_" + str(expire_at) + "_").encode()
    for n in range(int(difficulty)):
        if _pow_digest(prefix, str(n).encode()) == challenge:
            return n
    return None


def pow_header(difficulty: int = 80000) -> str:
    """向平台要一个 challenge，解出 x-ds-guest-pow-response 头。"""
    status, payload = call("POST", "/auth-api/v0/users/create_guest_challenge",
                           {"target_path": "/v0/users/login_by_mobile_sms"})
    ok, bc, bd, msg = _biz(status, payload)
    gc = ((bd or {}).get("guest_challenge") or {}) if ok else None
    if not gc:
        raise RuntimeError("create_guest_challenge 失败: %s" % (msg or payload))
    answer = pow_solve(gc["salt"], gc["expire_at"], gc["challenge"],
                       gc.get("difficulty", difficulty))
    if answer is None:
        raise RuntimeError("PoW 无解")
    raw = json.dumps({"salt": gc["salt"], "answer": answer}, separators=(",", ":")).encode()
    return base64.b64encode(raw).decode()


# --- 纯 Python PNG 解码（CDP 截图是 PNG，不能指望 PIL） ---
def _png_decode(data: bytes):
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a png")
    pos, w, h, depth, ctype, idat, palette = 8, 0, 0, 0, 0, [], None
    while pos < len(data):
        ln = struct.unpack(">I", data[pos:pos + 4])[0]
        typ = data[pos + 4:pos + 8]
        chunk = data[pos + 8:pos + 8 + ln]
        pos += 12 + ln
        if typ == b"IHDR":
            w, h, depth, ctype = struct.unpack(">IIBB", chunk[:10])
        elif typ == b"PLTE":
            palette = chunk
        elif typ == b"IDAT":
            idat.append(chunk)
        elif typ == b"IEND":
            break
    raw = zlib.decompress(b"".join(idat))
    if depth != 8:
        raise ValueError("unsupported bit depth %s" % depth)
    nch = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[ctype]
    stride = w * nch
    out = bytearray(h * stride)
    prev = bytearray(stride)
    p = 0
    for y in range(h):
        ft = raw[p]
        p += 1
        line = bytearray(raw[p:p + stride])
        p += stride
        if ft == 1:
            for i in range(nch, stride):
                line[i] = (line[i] + line[i - nch]) & 0xFF
        elif ft == 2:
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 0xFF
        elif ft == 3:
            for i in range(stride):
                a = line[i - nch] if i >= nch else 0
                line[i] = (line[i] + ((a + prev[i]) >> 1)) & 0xFF
        elif ft == 4:
            for i in range(stride):
                a = line[i - nch] if i >= nch else 0
                b = prev[i]
                c = prev[i - nch] if i >= nch else 0
                pp = a + b - c
                pa, pb, pc = abs(pp - a), abs(pp - b), abs(pp - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                line[i] = (line[i] + pr) & 0xFF
        out[y * stride:(y + 1) * stride] = line
        prev = line
    if ctype == 3:
        idx = [palette[i * 3:i * 3 + 3] for i in range(len(palette) // 3)]
        px = [tuple(idx[v]) for v in out]
    elif ctype == 2:
        px = [tuple(out[i:i + 3]) for i in range(0, len(out), 3)]
    elif ctype == 6:
        px = [tuple(out[i:i + 3]) for i in range(0, len(out), 4)]
    else:
        px = [(v, v, v) for v in out]
    return w, h, px


# --- 数美 spatial_select 求解：按提示里的颜色找连通域，按面积挑最小/最大 ---
_CAP_COLORS = (
    ("红", lambda r, g, b: r > 95 and r - g > 45 and r - b > 45),
    ("绿", lambda r, g, b: g > 75 and g - r > 35 and g - b > 20),
    ("蓝", lambda r, g, b: b > 85 and b - r > 35 and b - g > 20),
    ("橙", lambda r, g, b: r > 140 and 40 < g < 150 and b < 90 and r - b > 80 and g - b > 15),
    ("黄", lambda r, g, b: r > 150 and g > 130 and b < 110 and abs(r - g) < 70),
    ("紫", lambda r, g, b: r > 75 and b > 85 and r - g > 25 and b - g > 25),
)


def _blobs(w, h, px, fn, minarea=200):
    mask = bytearray(w * h)
    for i, (r, g, b) in enumerate(px):
        if fn(r, g, b):
            mask[i] = 1
    seen = bytearray(w * h)
    out = []
    for start in range(w * h):
        if not mask[start] or seen[start]:
            continue
        stack = [start]
        seen[start] = 1
        n = sx = sy = 0
        x0 = y0 = 1 << 30
        x1 = y1 = -1
        while stack:
            cur = stack.pop()
            cy, cx = divmod(cur, w)
            n += 1
            sx += cx
            sy += cy
            if cx < x0:
                x0 = cx
            if cx > x1:
                x1 = cx
            if cy < y0:
                y0 = cy
            if cy > y1:
                y1 = cy
            for dy in (-1, 0, 1):
                ny = cy + dy
                if ny < 0 or ny >= h:
                    continue
                base = ny * w
                for dx in (-1, 0, 1):
                    nx = cx + dx
                    if nx < 0 or nx >= w:
                        continue
                    j = base + nx
                    if mask[j] and not seen[j]:
                        seen[j] = 1
                        stack.append(j)
        if n >= minarea:
            bw = x1 - x0 + 1
            bh = y1 - y0 + 1
            out.append(dict(n=n, cx=sx / n, cy=sy / n, w=bw, h=bh,
                            fill=n / float(bw * bh)))
    return out


def captcha_solve(png_bytes: bytes, tip: str, scale: float = 4.0):
    w, h, px = _png_decode(png_bytes)
    color = None
    for name, _fn in _CAP_COLORS:
        if name in tip:
            color = name
            break
    if color is None:
        return dict(err="提示里没有颜色词", tip=tip)
    fn = dict(_CAP_COLORS)[color]
    bl = _blobs(w, h, px, fn)
    if not bl:
        return dict(err="没找到色块", tip=tip, color=color)
    bl.sort(key=lambda d: d["n"])
    pick = bl[-1] if "最大" in tip else bl[0]
    return dict(tip=tip, color=color, n=len(bl), pick=pick,
                x=pick["cx"] / scale, y=pick["cy"] / scale,
                blobs=[[int(b["n"]), round(b["cx"]), round(b["cy"]),
                        round(b["fill"], 2)] for b in bl])


# --- 最小 CDP 客户端（WebSocket 手写，零依赖） ---
class _WS:
    def __init__(self, url, timeout=60):
        if not url.startswith("ws://"):
            raise ValueError("only ws:// supported")
        hostport, _, path = url[5:].partition("/")
        host, _, port = hostport.partition(":")
        self.sock = socket.create_connection((host, int(port or 80)), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = ("GET /%s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\n"
               "Connection: Upgrade\r\nSec-WebSocket-Key: %s\r\n"
               "Sec-WebSocket-Version: 13\r\n\r\n" % (path, hostport, key))
        self.sock.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("websocket handshake failed")
            buf += chunk
        if b" 101 " not in buf.split(b"\r\n")[0]:
            raise RuntimeError("websocket handshake rejected")
        self.buf = buf.split(b"\r\n\r\n", 1)[1]

    def _read(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise RuntimeError("websocket closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def send(self, text):
        data = text.encode()
        header = bytearray([0x81])
        n = len(data)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", n)
        mask = os.urandom(4)
        header += mask
        self.sock.sendall(bytes(header) + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def recv(self):
        parts = []
        while True:
            b1, b2 = self._read(2)
            fin, op, ln = b1 & 0x80, b1 & 0x0F, b2 & 0x7F
            if ln == 126:
                ln = struct.unpack(">H", self._read(2))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", self._read(8))[0]
            payload = self._read(ln) if ln else b""
            if op == 0x8:
                raise RuntimeError("websocket closed by peer")
            if op == 0x9:
                continue
            parts.append(payload)
            if fin:
                return b"".join(parts).decode("utf-8", "replace")

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


class Chrome:
    """一个 CDP 页面会话。"""

    def __init__(self, ws_url, timeout=60):
        self.ws = _WS(ws_url, timeout)
        self.id = 0
        self.timeout = timeout

    def call(self, method, params=None, timeout=None):
        self.id += 1
        mid = self.id
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        self.ws.sock.settimeout(timeout or self.timeout)
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError("%s: %s" % (method, msg["error"]))
                return msg.get("result", {})

    def eval(self, expr, timeout=None):
        r = self.call("Runtime.evaluate",
                      {"expression": expr, "returnByValue": True,
                       "awaitPromise": True, "userGesture": True}, timeout)
        if r.get("exceptionDetails"):
            raise RuntimeError("js: %s" % json.dumps(r["exceptionDetails"])[:300])
        return r.get("result", {}).get("value")

    def click(self, x, y):
        for t in ("mouseMoved", "mousePressed", "mouseReleased"):
            self.call("Input.dispatchMouseEvent",
                      {"type": t, "x": x, "y": y,
                       "button": "none" if t == "mouseMoved" else "left",
                       "clickCount": 1})

    def insert(self, text):
        self.call("Input.insertText", {"text": text})

    def shot(self, clip, scale=4.0):
        r = self.call("Page.captureScreenshot",
                      {"format": "png",
                       "clip": {"x": clip["x"], "y": clip["y"],
                                "width": clip["w"], "height": clip["h"],
                                "scale": scale}}, timeout=120)
        return base64.b64decode(r["data"])

    def close(self):
        self.ws.close()


CHROME_CANDIDATES = (
    ("chromium", ["chromium"]),
    ("google-chrome-stable", ["google-chrome-stable"]),
    ("google-chrome", ["google-chrome"]),
    ("microsoft-edge-stable", ["microsoft-edge-stable"]),
    ("microsoft-edge", ["microsoft-edge"]),
    ("flatpak:com.microsoft.Edge", ["flatpak", "run", "com.microsoft.Edge"]),
    ("flatpak:com.google.Chrome", ["flatpak", "run", "com.google.Chrome"]),
    ("flatpak:org.chromium.Chromium", ["flatpak", "run", "org.chromium.Chromium"]),
)


def _chrome_argv():
    for name, argv in CHROME_CANDIDATES:
        if name.startswith("flatpak:"):
            if shutil.which("flatpak") and subprocess.call(
                    ["flatpak", "info", name.split(":", 1)[1]],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0:
                return name, argv
        elif shutil.which(argv[0]):
            return name, argv
    return None, None


def _http_json(url, timeout=5):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return None


def chrome_ensure(port=9222, profile=None, quiet=True):
    """确保有一个带调试端口的 headless 浏览器在跑，返回页面 ws url。"""
    ver = _http_json("http://127.0.0.1:%d/json/version" % port)
    if not ver:
        name, argv = _chrome_argv()
        if not argv:
            raise RuntimeError("找不到 chromium / chrome / edge，装一个或用 --chrome 指定")
        if profile is None:
            profile = os.path.join(os.path.expanduser("~"), ".cache", "dstopup", "chrome")
        os.makedirs(profile, exist_ok=True)
        cmd = list(argv) + [
            "--headless=new", "--disable-gpu", "--no-first-run",
            "--no-default-browser-check", "--disable-dev-shm-usage",
            "--remote-debugging-port=%d" % port,
            "--user-data-dir=" + profile,
            "--lang=zh-CN", "--accept-lang=zh-CN,zh",
            "about:blank",
        ]
        # root 身份必须关沙箱，否则 chromium 一声不响就退出
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            cmd.insert(len(argv), "--no-sandbox")
        if not quiet:
            print("启动浏览器: " + " ".join(cmd), file=sys.stderr)
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         stdin=subprocess.DEVNULL, start_new_session=True)
        for _ in range(60):
            time.sleep(0.5)
            if _http_json("http://127.0.0.1:%d/json/version" % port):
                break
        else:
            raise RuntimeError("浏览器起来了但调试端口没响应（%d）" % port)
    pages = _http_json("http://127.0.0.1:%d/json/list" % port) or []
    cand = [p for p in pages if p.get("type") == "page"]
    if not cand:
        raise RuntimeError("浏览器没有可用页面")
    for p in cand:
        if "deepseek.com" in (p.get("url") or ""):
            return p["webSocketDebuggerUrl"]
    return cand[0]["webSocketDebuggerUrl"]


_BTN_BY_TEXT = """
(function(txt){
  var es=[].slice.call(document.querySelectorAll('.ds-button'));
  for(var i=0;i<es.length;i++){
    if(es[i].innerText.trim()===txt){
      var r=es[i].getBoundingClientRect();
      return JSON.stringify({x:r.x+r.width/2,y:r.y+r.height/2,w:r.width,h:r.height});
    }
  }
  return null;
})(%s)
"""


def _btn(c, text):
    v = c.eval(_BTN_BY_TEXT % json.dumps(text))
    return json.loads(v) if v else None


def _btn_any(c, texts):
    """按文字找按钮，支持中英多语言。"""
    for t in texts:
        b = _btn(c, t)
        if b:
            return b
    return None


def _fill_mobile(c, mobile):
    boxes = json.loads(c.eval(
        "JSON.stringify([].slice.call(document.querySelectorAll('input[type=tel]'))"
        ".map(function(i){var r=i.getBoundingClientRect();"
        "return {x:r.x+r.width/2,y:r.y+r.height/2};}))"))
    if not boxes:
        raise RuntimeError("页面上找不到手机号输入框")
    c.click(boxes[0]["x"], boxes[0]["y"])
    time.sleep(0.2)
    ok = c.eval(
        "(function(){var i=document.querySelectorAll('input[type=tel]')[0];"
        "var s=Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype,'value').set;"
        "s.call(i,%s);i.dispatchEvent(new Event('input',{bubbles:true}));"
        "return i.value;})()" % json.dumps(mobile))
    if ok != mobile:
        raise RuntimeError("填手机号失败: %r" % ok)


def _captcha_state(c):
    return c.eval(
        "(function(){var i=document.querySelector('.shumei_captcha_loaded_img_bg');"
        "if(!i)return null;var r=i.getBoundingClientRect();"
        "var t=document.querySelector('.shumei_captcha_slide_tips');"
        "return JSON.stringify({x:r.x,y:r.y,w:r.width,h:r.height,"
        "tip:t?t.innerText.trim():''});})()")


def sms_send(mobile, port=9222, tries=4, verbose=True):
    """在 headless 浏览器里把短信验证码发出去。返回 dict。"""
    url = chrome_ensure(port=port)
    c = Chrome(url, timeout=60)
    try:
        c.call("Page.enable")
        c.call("Runtime.enable")
        c.call("Page.navigate", {"url": BASE + "/sign_in"})
        time.sleep(9)
        b = _btn_any(c, ["验证码登录", "Login with code", "Sign in with code"])
        if b:
            c.click(b["x"], b["y"])
            time.sleep(1.5)
        _fill_mobile(c, mobile)
        time.sleep(0.4)
        sb = _btn_any(c, ["发送验证码", "Send code", "Get code"])
        if not sb:
            txt = c.eval("document.body.innerText") or ""
            for line in txt.splitlines():
                if "秒后可再次获取" in line:
                    return dict(ok=True, already=True, note="按钮还在倒计时: " + line.strip())
            raise RuntimeError("找不到发送验证码按钮（中英文都没匹配上）")
        c.click(sb["x"], sb["y"])
        time.sleep(5)

        solved = False
        last = None
        for _ in range(tries):
            st = _captcha_state(c)
            if not st:
                break
            st = json.loads(st)
            png = c.shot(st, scale=4.0)
            res = captcha_solve(png, st["tip"], 4.0)
            last = res
            if "err" in res:
                break
            c.click(st["x"] + res["x"], st["y"] + res["y"])
            time.sleep(2.2)
            if not c.eval("!!document.querySelector('.ds-shumei-captcha-modal')"):
                solved = True
                break
            time.sleep(1.5)

        if not solved:
            info = c.eval("document.body.innerText") or ""
            if "秒后可再次获取" in info:
                solved = True
        if verbose:
            print(json.dumps({"ok": solved, "last": last}, ensure_ascii=False),
                  file=sys.stderr)
        if not solved:
            raise RuntimeError("图形验证码没点对: %s" % json.dumps(last, ensure_ascii=False))
        return dict(ok=True, mobile=mobile, solved=True)
    finally:
        c.close()


def sms_login(mobile, code, device_id=None, area_code="+86"):
    """带 guest PoW 头调用 login_by_mobile_sms，成功后落盘 token。"""
    device_id = device_id or state_read().get("device_id") or str(uuid.uuid4())
    hdr = pow_header()
    body = {
        "region": "CN",
        "locale": "zh_CN",
        "mobile_number": mobile,
        "area_code": area_code,
        "sms_verification_code": code,
        "device_id": device_id,
        "os": "web",
    }
    status, payload = _call_with_header("POST", "/auth-api/v0/users/login_by_mobile_sms",
                                        body, {"x-ds-guest-pow-response": hdr})
    ok, bc, bd, msg = _biz(status, payload)
    if not ok or not isinstance(bd, dict):
        return dict(ok=False, http=status, biz_code=bc,
                    error=SMS_HINT.get(bc, msg or "登录失败"), raw=payload)
    user = bd.get("user") or {}
    token = user.get("token")
    if not token:
        return dict(ok=False, error="响应里没有 token", raw=bd)
    state_write(token=token, device_id=device_id, mobile=mobile,
                user_id=user.get("id"), logged_in_at=int(time.time()))
    return dict(ok=True, user_id=user.get("id"), mobile=mobile,
                saved=TOKEN_FILE, device_id=device_id)


SMS_HINT = {
    2: "验证码错误或已过期",
    7: "短信验证码已过期，重新发送",
    8: "短信验证码错误",
    11: "设备风控",
    12: "手机号受限",
}


def _call_with_header(method, path, body, extra_headers, timeout=30):
    url = path if path.startswith("http") else BASE + path
    data = json.dumps(body).encode() if body is not None else None
    headers = _headers(None)
    headers.update(extra_headers)
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            status = r.status
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        status = e.code
    except Exception as e:
        return -1, {"_error": repr(e)}
    try:
        return status, json.loads(raw) if raw.strip() else {}
    except ValueError:
        return status, {"_raw": raw[:800]}


def cmd_login_sms(args) -> int:
    if not args.sms_login:
        print(json.dumps({"ok": False, "error": "短信登录请用 dstopup login --sms"}, ensure_ascii=False))
        return 2
    st = state_read()
    mobile = args.mobile or st.get("mobile")
    if not mobile:
        print(json.dumps({"ok": False, "error": "缺少 --mobile"}, ensure_ascii=False))
        return 2
    if not args.code and not args.no_send:
        # 先在 headless 浏览器里把短信发出去（自动过数美图形验证码）
        try:
            info = sms_send(mobile, port=args.port, tries=args.tries,
                            verbose=args.verbose)
        except Exception as e:
            print(json.dumps({"ok": False, "error": "发短信失败: %s" % e},
                             ensure_ascii=False))
            return 1
        if info.get("already"):
            print("（页面还在倒计时，跳过发送：%s）" % info.get("note"),
                  file=sys.stderr)
        else:
            print("短信已发送到 %s" % mobile, file=sys.stderr)
        state_write(mobile=mobile)

    code = args.code
    if not code and args.code_file:
        # 等其他进程/别的终端把验证码写进文件（比交互输入更适合自动化）
        print("等待验证码写入 %s（最多 %d 秒）…" % (args.code_file, args.wait),
              file=sys.stderr)
        deadline = time.time() + max(1, args.wait)
        while time.time() < deadline:
            try:
                with open(args.code_file, "r", encoding="utf-8") as f:
                    code = f.read().strip()
            except OSError:
                code = ""
            if code:
                break
            time.sleep(0.5)
    if not code:
        try:
            code = input("短信验证码: ").strip()
        except EOFError:
            code = ""
    if not code:
        print(json.dumps({"ok": False, "error": "没有验证码"}, ensure_ascii=False))
        return 2
    out = sms_login(mobile, code, device_id=args.device_id)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if out.get("ok") else 1


def cmd_sms(args) -> int:
    if args.action == "send":
        st = state_read()
        mobile = args.mobile or st.get("mobile")
        if not mobile:
            print(json.dumps({"ok": False, "error": "缺少 --mobile"}, ensure_ascii=False))
            return 2
        try:
            out = sms_send(mobile, port=args.port, tries=args.tries,
                           verbose=args.verbose)
        except Exception as e:
            print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
            return 1
        state_write(mobile=mobile)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    print(json.dumps({"ok": False, "error": "未知 action"}, ensure_ascii=False))
    return 2


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="dstopup",
        description="DeepSeek 自动充值（零依赖）",
        epilog="凭据：~/.config/dstopup/token.json (0600)",
    )
    p.add_argument("--version", action="version", version=f"dstopup {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    lg = sub.add_parser("login", help="邮箱密码登录并保存 token")
    lg.add_argument("--email")
    lg.add_argument("--password")
    lg.add_argument("--password-stdin", action="store_true", help="从 stdin 读密码，避免进 shell 历史")
    lg.add_argument("--device-id")
    lg.add_argument("--save-creds", action="store_true", help="同时保存账密以便 token 失效后自动重登")
    lg.add_argument("--sms", dest="sms_login", action="store_true",
                    help="改用手机号+短信验证码登录（密码登录在无头环境下会被风控）")
    lg.add_argument("--mobile", help="--sms 用：手机号")
    lg.add_argument("--code", help="--sms 用：短信验证码，省略则先自动发短信再交互输入")
    lg.add_argument("--no-send", action="store_true", help="--sms 用：不自动发短信（已经收到码了）")
    lg.add_argument("--code-file", help="--sms 用：从这个文件读验证码，会等它出现（适合自动化）")
    lg.add_argument("--wait", type=int, default=180, help="--sms 用：等 --code-file 的最长秒数，默认 180")
    lg.add_argument("--port", type=int, default=9222, help="--sms 用：CDP 调试端口")
    lg.add_argument("--tries", type=int, default=4, help="--sms 用：图形验证码最多试几次")
    lg.add_argument("-v", "--verbose", action="store_true")
    lg.set_defaults(func=lambda a: cmd_login_sms(a) if a.sms_login else cmd_login(a))

    sms = sub.add_parser("sms", help="短信验证码：在 headless 浏览器里过数美图形验证码并发短信")
    sms.add_argument("action", choices=["send"], help="send=发一条短信验证码")
    sms.add_argument("--mobile", help="手机号")
    sms.add_argument("--port", type=int, default=9222, help="CDP 调试端口")
    sms.add_argument("--tries", type=int, default=4, help="图形验证码最多试几次")
    sms.add_argument("-v", "--verbose", action="store_true")
    sms.set_defaults(func=cmd_sms)

    bl = sub.add_parser("balance", help="查询余额")
    bl.set_defaults(func=cmd_balance)

    dv = sub.add_parser("devices", help="列出登录设备（token）")
    dv.set_defaults(func=cmd_devices)

    qr = sub.add_parser("qr", help="下单并生成充值二维码")
    qr.add_argument("--amount", default="10", help="金额字符串，如 10 / 50 / 0.01")
    qr.add_argument("--method", default="WECHAT", help="WECHAT / ALIPAY / CMB_UNIONPAY")
    qr.add_argument("--fallback", default="ALIPAY")
    qr.add_argument("--png", help="PNG 输出路径")
    qr.add_argument("--out", help="默认输出路径（不传则当前目录 dsqr_<order>.png）")
    qr.add_argument("--scale", type=int, default=8, help="每模块像素数")
    qr.add_argument("--ecl", default="M", choices=list("LMQH"), help="纠错级别")
    qr.add_argument("--ascii", action="store_true", help="在终端用字符画二维码")
    qr.add_argument("--no-png", action="store_true", help="不出 PNG")
    qr.add_argument("--strict", action="store_true", default=True,
                    help="金额限定白名单（默认开）")
    qr.add_argument("--no-strict", dest="strict", action="store_false")
    qr.set_defaults(func=cmd_qr)

    pl = sub.add_parser("poll", help="轮询支付状态")
    pl.add_argument("--order", help="payment_order_id，省略则用最近一单")
    pl.add_argument("--timeout", type=float, default=180, help="最长等待秒数")
    pl.add_argument("--interval", type=float, default=5, help="轮询间隔秒数")
    pl.add_argument("-v", "--verbose", action="store_true")
    pl.set_defaults(func=cmd_poll)

    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    sys.exit(main())