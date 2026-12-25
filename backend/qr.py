from __future__ import annotations

# 二维码：只用标准库。字节模式、纠错 M、版本 1–10 按长度选、8 种掩码取罚分最小。
# make(text) → 方阵（True=黑）；to_svg / to_png 输出（PNG 用 zlib 自己写）。

import struct
import zlib
from typing import List, Tuple

# 版本 → [(块数, 每块数据码字, 每块纠错码字), ...]（纠错 M）
BLOCKS = {
    1: [(1, 16, 10)], 2: [(1, 28, 16)], 3: [(1, 44, 26)], 4: [(2, 32, 18)], 5: [(2, 43, 24)],
    6: [(4, 27, 16)], 7: [(4, 31, 18)], 8: [(2, 38, 22), (2, 39, 22)], 9: [(3, 36, 22), (2, 37, 22)],
    10: [(4, 43, 26), (1, 44, 26)],
}
ALIGN = {1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30], 6: [6, 34], 7: [6, 22, 38],
         8: [6, 24, 42], 9: [6, 26, 46], 10: [6, 28, 50]}


def data_codewords(v: int) -> int:
    return sum(n * d for n, d, _ in BLOCKS[v])


def capacity(v: int) -> int:
    """字节模式最多放几个字节。"""
    head = 4 + (8 if v < 10 else 16)
    return (data_codewords(v) * 8 - head) // 8


# ---------- GF(256) 与里德-所罗门 ----------

_EXP = [0] * 512
_LOG = [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i] = _x
    _LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]


def _mul(a: int, b: int) -> int:
    return 0 if a == 0 or b == 0 else _EXP[_LOG[a] + _LOG[b]]


def _rs_generator(n: int) -> List[int]:
    g = [1]
    for i in range(n):
        ng = [0] * (len(g) + 1)
        for j, c in enumerate(g):
            ng[j] ^= c
            ng[j + 1] ^= _mul(c, _EXP[i])
        g = ng
    return g


def _rs_remainder(data: List[int], n: int) -> List[int]:
    gen = _rs_generator(n)
    res = [0] * n
    for b in data:
        f = b ^ res[0]
        res = res[1:] + [0]
        if f:
            for i in range(n):
                res[i] ^= _mul(gen[i + 1], f)
    return res


# ---------- 编码 ----------

def _bits(value: int, n: int) -> List[int]:
    return [(value >> (n - 1 - i)) & 1 for i in range(n)]


def _encode(data: bytes, v: int) -> List[int]:
    total = data_codewords(v)
    bits: List[int] = _bits(0b0100, 4) + _bits(len(data), 8 if v < 10 else 16)
    for b in data:
        bits += _bits(b, 8)
    cap = total * 8
    bits += [0] * min(4, cap - len(bits))
    bits += [0] * (-len(bits) % 8)
    cw = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]
    pad = [0xEC, 0x11]
    i = 0
    while len(cw) < total:
        cw.append(pad[i % 2])
        i += 1
    # 分块、算纠错、交错
    blocks: List[List[int]] = []
    ecs: List[List[int]] = []
    pos = 0
    for n, d, e in BLOCKS[v]:
        for _ in range(n):
            blk = cw[pos:pos + d]
            pos += d
            blocks.append(blk)
            ecs.append(_rs_remainder(blk, e))
    out: List[int] = []
    for i in range(max(len(b) for b in blocks)):
        for b in blocks:
            if i < len(b):
                out.append(b[i])
    for i in range(len(ecs[0])):
        for e in ecs:
            out.append(e[i])
    bitsout: List[int] = []
    for c in out:
        bitsout += _bits(c, 8)
    return bitsout


# ---------- 画矩阵 ----------

def _bch(value: int, poly: int, width: int, shift: int) -> int:
    v = value << shift
    for i in range(width - 1, shift - 1, -1):
        if (v >> i) & 1:
            v ^= poly << (i - shift)
    return (value << shift) | v


def _format_bits(mask: int) -> int:
    data = (0b00 << 3) | mask  # 纠错 M 的标记是 00
    code = _bch(data, 0b10100110111, 15, 10)
    return code ^ 0b101010000010010


def _version_bits(v: int) -> int:
    return _bch(v, 0b1111100100101, 18, 12)


def _mask_fn(m: int):
    return [
        lambda r, c: (r + c) % 2 == 0,
        lambda r, c: r % 2 == 0,
        lambda r, c: c % 3 == 0,
        lambda r, c: (r + c) % 3 == 0,
        lambda r, c: (r // 2 + c // 3) % 2 == 0,
        lambda r, c: (r * c) % 2 + (r * c) % 3 == 0,
        lambda r, c: ((r * c) % 2 + (r * c) % 3) % 2 == 0,
        lambda r, c: ((r + c) % 2 + (r * c) % 3) % 2 == 0,
    ][m]


def _penalty(m: List[List[bool]]) -> int:
    n = len(m)
    score = 0
    for lines in (m, [list(col) for col in zip(*m)]):
        for row in lines:
            run, prev = 1, row[0]
            for x in row[1:]:
                if x == prev:
                    run += 1
                else:
                    if run >= 5:
                        score += run - 2
                    run, prev = 1, x
            if run >= 5:
                score += run - 2
            s = "".join("1" if x else "0" for x in row)
            score += 40 * (s.count("10111010000") + s.count("00001011101"))
    for r in range(n - 1):
        for c in range(n - 1):
            if m[r][c] == m[r][c + 1] == m[r + 1][c] == m[r + 1][c + 1]:
                score += 3
    dark = sum(sum(row) for row in m)
    score += 10 * (abs(dark * 100 // (n * n) - 50) // 5)
    return score


def make(text: str) -> List[List[bool]]:
    data = text.encode("utf-8")
    v = next((x for x in range(1, 11) if capacity(x) >= len(data)), None)
    if v is None:
        raise ValueError(f"文字太长，二维码装不下（{len(data)} 字节，最多 {capacity(10)}）")
    n = 17 + 4 * v
    mod: List[List[bool]] = [[False] * n for _ in range(n)]
    func: List[List[bool]] = [[False] * n for _ in range(n)]

    def setf(r: int, c: int, dark: bool) -> None:
        mod[r][c] = dark
        func[r][c] = True

    # 定位块、分隔、校准
    for r0, c0 in ((0, 0), (0, n - 7), (n - 7, 0)):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = r0 + dr, c0 + dc
                if 0 <= r < n and 0 <= c < n:
                    edge = dr in (0, 6) or dc in (0, 6)
                    inner = 2 <= dr <= 4 and 2 <= dc <= 4
                    setf(r, c, 0 <= dr <= 6 and 0 <= dc <= 6 and (edge or inner))
    for i in range(8, n - 8):
        setf(6, i, i % 2 == 0)
        setf(i, 6, i % 2 == 0)
    pos = ALIGN[v]
    for r in pos:
        for c in pos:
            if (r, c) in ((6, 6), (6, pos[-1]), (pos[-1], 6)) and len(pos) > 1:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    setf(r + dr, c + dc, max(abs(dr), abs(dc)) != 1)
    setf(n - 8, 8, True)  # 固定黑点
    # 预留格式位、版本位
    for i in range(9):
        func[8][i] = func[i][8] = True
    for i in range(8):
        func[8][n - 1 - i] = True
        func[n - 1 - i][8] = True
    if v >= 7:
        vb = _version_bits(v)
        for i in range(18):
            b = (vb >> i) & 1 == 1
            a, c = i // 3, i % 3 + n - 11
            setf(a, c, b)
            setf(c, a, b)
    # 放数据（蛇形，从右下角往上）
    bits = _encode(data, v)
    k = 0
    for right in range(n - 1, 0, -2):
        if right == 6:
            right = 5
        up = ((n - 1 - right) // 2) % 2 == 0 if right < 6 else ((n - 1 - right) // 2) % 2 == 0
        rows = range(n - 1, -1, -1) if up else range(n)
        for r in rows:
            for c in (right, right - 1):
                if not func[r][c]:
                    mod[r][c] = k < len(bits) and bits[k] == 1
                    k += 1
    # 选掩码
    best = None
    for mk in range(8):
        fn = _mask_fn(mk)
        cand = [[mod[r][c] ^ (not func[r][c] and fn(r, c)) for c in range(n)] for r in range(n)]
        _put_format(cand, n, mk)
        p = _penalty(cand)
        if best is None or p < best[0]:
            best = (p, cand)
    return best[1]


def _put_format(m: List[List[bool]], n: int, mask: int) -> None:
    f = _format_bits(mask)
    for i in range(15):
        b = (f >> i) & 1 == 1
        # 左上角一圈
        if i < 6:
            m[i][8] = b
        elif i < 8:
            m[i + 1][8] = b
        elif i < 9:
            m[8][15 - i] = b
        else:
            m[8][14 - i] = b
        # 另外两处
        if i < 8:
            m[8][n - 1 - i] = b
        else:
            m[n - 15 + i][8] = b
    m[n - 8][8] = True


# ---------- 输出 ----------

def to_svg(m: List[List[bool]], scale: int = 8, quiet: int = 4) -> str:
    n = len(m)
    size = (n + 2 * quiet) * scale
    rects = []
    for r in range(n):
        c = 0
        while c < n:
            if m[r][c]:
                c2 = c
                while c2 < n and m[r][c2]:
                    c2 += 1
                rects.append(f'<rect x="{(c + quiet) * scale}" y="{(r + quiet) * scale}" width="{(c2 - c) * scale}" height="{scale}"/>')
                c = c2
            else:
                c += 1
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" viewBox="0 0 {size} {size}">'
            f'<rect width="{size}" height="{size}" fill="#fff"/><g fill="#000">' + "".join(rects) + "</g></svg>\n")


def to_png(m: List[List[bool]], scale: int = 8, quiet: int = 4) -> bytes:
    n = len(m)
    size = (n + 2 * quiet) * scale
    raw = bytearray()
    white = bytes([255]) * size
    for r in range(-quiet, n + quiet):
        if 0 <= r < n:
            line = bytearray()
            for c in range(-quiet, n + quiet):
                v = 0 if (0 <= c < n and m[r][c]) else 255
                line += bytes([v]) * scale
            row = bytes(line)
        else:
            row = white
        for _ in range(scale):
            raw += b"\x00" + row

    def chunk(tag: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + chunk(b"IEND", b""))
