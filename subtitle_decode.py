"""SRT, PGS and VobSub decoding and bitmap subtitle OCR."""
from __future__ import annotations

import re
import struct
import subprocess
import zlib
from pathlib import Path

NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# --------------------------------------------------------------------------- reading subtitles
# A cue is {"start": s, "end": s, "text": str} for text, or {"start", "end", "img": callable}
# for pictures, where img() returns (width, height, bytes) with 1 = text pixel, 0 = not.

def read_srt(path: Path) -> list[dict]:
    raw = path.read_text(encoding="utf-8-sig", errors="replace")
    cues = []
    for block in re.split(r"\n\s*\n", raw.replace("\r", "")):
        m = re.search(r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)", block)
        if not m:
            continue
        g = [int(x) for x in m.groups()]
        start = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000
        end = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000
        text = block[m.end():].strip()
        text = re.sub(r"<[^>]+>|\{[^}]*\}", "", text)
        if text:
            cues.append({"start": start, "end": end, "text": text})
    return cues


def _u16(b: bytes, i: int) -> int:
    return (b[i] << 8) | b[i + 1]


def read_pgs(path: Path) -> list[dict]:
    """Blu-ray PGS (.sup): display sets of palette, picture and composition segments."""
    data = path.read_bytes()
    cues: list[dict] = []
    palettes: dict[int, dict[int, tuple[int, int]]] = {}
    objects: dict[int, list] = {}
    pending = None
    i, n = 0, len(data)
    while i + 13 <= n:
        if data[i:i + 2] != b"PG":
            j = data.find(b"PG", i + 1)
            if j < 0:
                break
            i = j
            continue
        pts = struct.unpack(">I", data[i + 2:i + 6])[0] / 90000
        kind, size = data[i + 10], _u16(data, i + 11)
        seg = data[i + 13:i + 13 + size]
        i += 13 + size
        if kind == 0x16 and len(seg) >= 11:                      # presentation composition
            state, pal_id, count = seg[7], seg[9], seg[10]
            if state & 0x80:                                     # epoch start: everything is new
                palettes.clear()
                objects.clear()
            objs, p = [], 11
            for _ in range(count):
                if p + 8 > len(seg):
                    break
                oid, crop = _u16(seg, p), seg[p + 3]
                objs.append((oid, _u16(seg, p + 4), _u16(seg, p + 6)))
                p += 16 if crop & 0x40 else 8
            if cues and cues[-1]["end"] is None:
                cues[-1]["end"] = pts                            # an empty composition clears the screen
            pending = {"start": pts, "end": None, "pal": pal_id, "objs": objs} if objs else None
        elif kind == 0x14 and seg:                               # palette
            pal = palettes.setdefault(seg[0], {})
            for j in range(2, len(seg) - 4, 5):
                pal[seg[j]] = (seg[j + 1], seg[j + 4])           # (luma, alpha)
        elif kind == 0x15 and len(seg) >= 4:                     # picture (maybe in pieces)
            oid, flag = _u16(seg, 0), seg[3]
            if flag & 0x80 and len(seg) >= 11:
                objects[oid] = [_u16(seg, 7), _u16(seg, 9), bytearray(seg[11:])]
            elif oid in objects:
                objects[oid][2] += seg[4:]
        elif kind == 0x80 and pending:                           # end of display set
            parts = [(x, y, objects[o][0], objects[o][1], bytes(objects[o][2])) for o, x, y in pending["objs"]
                     if o in objects]
            if parts:
                pal = dict(palettes.get(pending["pal"], {}))
                cue = {"start": pending["start"], "end": None, "img": _pgs_image(parts, pal)}
                if cues and cues[-1]["end"] is None:
                    cues[-1]["end"] = cue["start"]
                cues.append(cue)
            pending = None
    for c in cues:
        if c["end"] is None or c["end"] <= c["start"]:
            c["end"] = c["start"] + 3
    return cues


def _pgs_rle(rle: bytes, w: int, h: int) -> bytearray:
    out = bytearray(w * h)
    i, x, y, n = 0, 0, 0, len(rle)
    while i < n and y < h:
        b = rle[i]
        i += 1
        if b:
            if x < w:
                out[y * w + x] = b
            x += 1
            continue
        if i >= n:
            break
        f = rle[i]
        i += 1
        if f == 0:                       # end of line
            x, y = 0, y + 1
            continue
        if f & 0x40:
            run = ((f & 0x3F) << 8) | rle[i]
            i += 1
        else:
            run = f & 0x3F
        color = 0
        if f & 0x80:
            color = rle[i]
            i += 1
        if color:
            end = min(x + run, w)
            if end > x:
                out[y * w + x:y * w + end] = bytes([color]) * (end - x)
        x += run
    return out


def _pgs_image(parts, pal):
    def render():
        x0 = min(p[0] for p in parts)
        y0 = min(p[1] for p in parts)
        W = max(p[0] + p[2] for p in parts) - x0
        H = max(p[1] + p[3] for p in parts) - y0
        out = bytearray(W * H)
        lut = bytes(1 if (pal.get(c, (0, 0))[1] >= 128 and pal.get(c, (0, 0))[0] >= 128) else 0 for c in range(256))
        for x, y, w, h, rle in parts:
            px = _pgs_rle(rle, w, h).translate(lut)
            for r in range(h):
                o = (y - y0 + r) * W + (x - x0)
                out[o:o + w] = px[r * w:(r + 1) * w]
        return W, H, bytes(out)
    return render


def read_vobsub(idx: Path, sub: Path) -> list[dict]:
    """DVD VobSub (.idx + .sub): a 16-colour palette, then one picture packet per subtitle."""
    palette = [(0, 0, 0)] * 16
    entries = []
    for line in idx.read_text(encoding="latin-1", errors="replace").splitlines():
        if line.lower().startswith("palette:"):
            cols = [c.strip() for c in line.split(":", 1)[1].split(",")]
            palette = [(int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)) for c in cols[:16] if len(c) >= 6] \
                + palette[len(cols):]
        m = re.match(r"timestamp:\s*(-?)(\d+):(\d+):(\d+):(\d+),\s*filepos:\s*([0-9a-fA-F]+)", line.strip())
        if m:
            t = int(m.group(2)) * 3600 + int(m.group(3)) * 60 + int(m.group(4)) + int(m.group(5)) / 1000
            entries.append((-t if m.group(1) else t, int(m.group(6), 16)))
    data = sub.read_bytes()
    luma = [0.299 * r + 0.587 * g + 0.114 * b for r, g, b in palette]
    cues = []
    for t, pos in entries:
        spu = _ps_packet(data, pos)
        if not spu:
            continue
        try:
            ctl = _spu_control(spu)
        except Exception:
            continue
        if not ctl:
            continue
        start = t + ctl["start"]
        end = t + ctl["stop"] if ctl.get("stop") else None
        cues.append({"start": start, "end": end, "img": _vobsub_image(spu, ctl, luma)})
    cues.sort(key=lambda c: c["start"])
    for k, c in enumerate(cues):   # some discs never say when a line goes away: cap it at the next one
        nxt = cues[k + 1]["start"] if k + 1 < len(cues) else c["start"] + 10
        if c["end"] is None or c["end"] <= c["start"] or c["end"] > nxt or c["end"] - c["start"] > 10:
            c["end"] = min(c["start"] + 10, nxt, c["end"] if c["end"] and c["end"] > c["start"] else 1e12)
    return cues


def _ps_packet(data: bytes, pos: int) -> bytes | None:
    """Collect one subtitle packet from MPEG program stream packs starting at pos."""
    buf, need, n = bytearray(), None, len(data)
    while pos + 6 <= n:
        if data[pos:pos + 3] != b"\x00\x00\x01":
            return bytes(buf[:need]) if buf else None
        sid = data[pos + 3]
        if sid == 0xBA:                                          # pack header
            pos += 14 + (data[pos + 13] & 7) if data[pos + 4] & 0xC0 == 0x40 else 12
            continue
        plen = _u16(data, pos + 4)
        end = pos + 6 + plen
        if sid == 0xBD:
            start = pos + 9 + data[pos + 8] + 1                  # PES header, then the sub-stream id
            buf += data[start:end]
            if need is None and len(buf) >= 2:
                need = _u16(buf, 0)
            if need and len(buf) >= need:
                return bytes(buf[:need])
        pos = end
    return bytes(buf) if buf else None


def _spu_control(spu: bytes) -> dict | None:
    ctl = {"start": 0.0, "stop": None, "color": [0, 1, 2, 3], "alpha": [0, 15, 15, 15]}
    pos, seen = _u16(spu, 2), set()
    while pos + 4 <= len(spu) and pos not in seen:
        seen.add(pos)
        delay = _u16(spu, pos) * 1024 / 90000
        nxt = _u16(spu, pos + 2)
        p = pos + 4
        while p < len(spu):
            cmd = spu[p]
            p += 1
            if cmd in (0x00, 0x01):
                ctl["start"] = delay
            elif cmd == 0x02:
                ctl["stop"] = delay
            elif cmd in (0x03, 0x04):
                a, b = spu[p], spu[p + 1]
                ctl["color" if cmd == 3 else "alpha"] = [b & 15, b >> 4, a & 15, a >> 4]
                p += 2
            elif cmd == 0x05:
                b = spu[p:p + 6]
                ctl["x1"], ctl["x2"] = (b[0] << 4) | (b[1] >> 4), ((b[1] & 15) << 8) | b[2]
                ctl["y1"], ctl["y2"] = (b[3] << 4) | (b[4] >> 4), ((b[4] & 15) << 8) | b[5]
                p += 6
            elif cmd == 0x06:
                ctl["off"] = (_u16(spu, p), _u16(spu, p + 2))
                p += 4
            else:
                break
        if nxt == pos:
            break
        pos = nxt
    return ctl if "off" in ctl and "x2" in ctl else None


def _vobsub_image(spu: bytes, ctl: dict, luma: list[float]):
    def render():
        w = ctl["x2"] - ctl["x1"] + 1
        h = ctl["y2"] - ctl["y1"] + 1
        if w <= 0 or h <= 0:
            return 0, 0, b""
        rows = [None] * h
        nib = 0

        def get():
            nonlocal nib
            b = spu[nib >> 1]
            nib += 1
            return (b >> 4) if nib & 1 else (b & 15)

        for field, off in enumerate(ctl["off"]):
            nib = off * 2
            for y in range(field, h, 2):
                row = bytearray()
                while len(row) < w:
                    v = get()
                    if v < 0x4:
                        v = (v << 4) | get()
                        if v < 0x10:
                            v = (v << 4) | get()
                            if v < 0x40:
                                v = (v << 4) | get()
                    run, c = v >> 2, v & 3
                    if run == 0:
                        run = w - len(row)
                    row += bytes([c]) * min(run, w - len(row))
                if nib & 1:
                    nib += 1
                rows[y] = row
        # the text is the brightest colour that isn't see-through (white text, dark outline)
        opaque = [k for k in range(4) if ctl["alpha"][k] > 0]
        if not opaque:
            return w, h, bytes(w * h)
        lum = {k: luma[ctl["color"][k]] for k in opaque}
        text = max(opaque, key=lambda k: lum[k])
        if max(lum.values()) - min(lum.values()) < 40:           # all one shade: take the commonest
            counts = {k: sum(r.count(k) for r in rows) for k in opaque}
            text = max(counts, key=counts.get)
        lut = bytes(1 if k == text else 0 for k in range(4)) + bytes(252)
        return w, h, b"".join(bytes(r).translate(lut) for r in rows)
    return render


# --------------------------------------------------------------------------- OCR

def _png(w: int, h: int, gray: bytes) -> bytes:
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + gray[y * w:(y + 1) * w] for y in range(h))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def _crop(w: int, h: int, px: bytes):
    rows = [y for y in range(h) if 1 in px[y * w:(y + 1) * w]]
    if not rows:
        return None
    acc = 0
    for y in rows:
        acc |= int.from_bytes(px[y * w:(y + 1) * w], "big")
    used = acc.to_bytes(w, "big")
    x0 = next(x for x in range(w) if used[x])
    x1 = w - next(x for x in range(w) if used[w - 1 - x])
    y0, y1 = rows[0], rows[-1] + 1
    return [px[y * w + x0:y * w + x1] for y in range(y0, y1)]


INK = bytes([255, 0]) + bytes(254)   # 1 = text -> black, 0 -> white


def ocr(cues: list[dict], exe: str, lang: str, tmp: Path, scale: int) -> str:
    """Stack the cue pictures (black text on white) into one image and OCR it in one go."""
    lines = []
    for c in cues:
        try:
            w, h, px = c["img"]()
        except Exception:
            continue
        rows = _crop(w, h, px) if w and h else None
        if rows:
            lines.append(rows)
    if not lines:
        return ""
    pad = 16 * scale
    W = max(len(r[0]) for r in lines) * scale + 2 * pad
    out = bytearray()
    blank = b"\xff" * W
    for rows in lines:
        out += blank * pad
        for r in rows:
            row = bytes(r).translate(INK)
            if scale > 1:
                row = b"".join(bytes([v]) * scale for v in row)
            row = b"\xff" * pad + row + b"\xff" * (W - pad - len(row))
            out += row * scale
    out += blank * pad
    H = len(out) // W
    img = tmp / f"ocr_{len(list(tmp.glob('ocr_*.png')))}.png"
    img.write_bytes(_png(W, H, bytes(out)))
    r = subprocess.run([exe, str(img), "stdout", "-l", lang, "--psm", "6"], capture_output=True,
                       text=True, encoding="utf-8", errors="replace", timeout=600, creationflags=NOWIN)
    return r.stdout
