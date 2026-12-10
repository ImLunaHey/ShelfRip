"""Read FLAC metadata and write verified, tagged copies."""
from __future__ import annotations

import os
import struct
from pathlib import Path

import paths


def flac_info(path: Path) -> dict:
    """{seconds, rate, samples} from a FLAC file's STREAMINFO, or {} if it isn't a finished FLAC."""
    try:
        with open(path, "rb") as f:
            if f.read(4) != b"fLaC":
                return {}
            hdr = f.read(4)
            if hdr[0] & 0x7F != 0:
                return {}
            b = f.read(34)
    except OSError:
        return {}
    rate = (b[10] << 12) | (b[11] << 4) | (b[12] >> 4)
    samples = ((b[13] & 0x0F) << 32) | struct.unpack(">I", b[14:18])[0]
    return {"rate": rate, "samples": samples, "seconds": samples / rate if rate else 0}




def _blocks(f) -> tuple[list[tuple[int, bytes]], int]:
    if f.read(4) != b"fLaC":
        raise ValueError("not a FLAC file")
    blocks = []
    while True:
        hdr = f.read(4)
        if len(hdr) < 4:
            raise ValueError("FLAC header cut short")
        last, typ, size = hdr[0] & 0x80, hdr[0] & 0x7F, int.from_bytes(hdr[1:4], "big")
        blocks.append((typ, f.read(size)))
        if last:
            return blocks, f.tell()


def read_tags(path: Path) -> list[tuple[str, str]]:
    with open(path, "rb") as f:
        blocks, _ = _blocks(f)
    for typ, data in blocks:
        if typ == 4:
            return _parse_comments(data)[1]
    return []


def _parse_comments(data: bytes) -> tuple[bytes, list[tuple[str, str]]]:
    n = struct.unpack("<I", data[:4])[0]
    vendor, pos = data[4:4 + n], 4 + n
    count, pos = struct.unpack("<I", data[pos:pos + 4])[0], pos + 4
    tags = []
    for _ in range(count):
        ln = struct.unpack("<I", data[pos:pos + 4])[0]
        kv = data[pos + 4:pos + 4 + ln].decode("utf-8", "replace")
        pos += 4 + ln
        if "=" in kv:
            k, v = kv.split("=", 1)
            tags.append((k.upper(), v))
    return vendor, tags


def _comments(vendor: bytes, tags: list[tuple[str, str]]) -> bytes:
    out = struct.pack("<I", len(vendor)) + vendor + struct.pack("<I", len(tags))
    for k, v in tags:
        kv = f"{k}={v}".encode("utf-8")
        out += struct.pack("<I", len(kv)) + kv
    return out


def _picture(img: bytes, mime: str) -> bytes:
    w = h = 0
    if img[:8] == b"\x89PNG\r\n\x1a\n":
        w, h = struct.unpack(">II", img[16:24])
    m = mime.encode("ascii")
    return (struct.pack(">I", 3) + struct.pack(">I", len(m)) + m + struct.pack(">I", 0)
            + struct.pack(">IIII", w, h, 24, 0) + struct.pack(">I", len(img)) + img)


def write_flac(src: Path, dst: Path, tags: list[tuple[str, str]], cover: tuple[bytes, str] | None = None,
               job: dict | None = None) -> None:
    """Copy src to dst with these tags (others the ripper wrote, like ReplayGain, are kept)."""
    with open(src, "rb") as fi:
        blocks, audio_at = _blocks(fi)
        vendor, old = b"Shelfrip", []
        for typ, data in blocks:
            if typ == 4:
                vendor, old = _parse_comments(data)
        mine = {k for k, _ in tags}
        merged = [(k, v) for k, v in old if k not in mine and k not in ("LYRICS", "UNSYNCEDLYRICS")] + \
                 [(k, v) for k, v in tags if v not in (None, "")]
        keep = [(t, d) for t, d in blocks if t not in (1, 4) and not (t == 6 and cover)]
        keep.insert(1, (4, _comments(vendor, merged)))
        if cover:
            keep.append((6, _picture(*cover)))
        keep.append((1, b"\0" * 4096))  # padding, so tags can be edited later without rewriting
        paths.make_folder(dst.parent, "the music folder")
        tmp = dst.with_name(dst.name + ".partial")
        with open(tmp, "wb") as fo:
            fo.write(b"fLaC")
            for i, (t, d) in enumerate(keep):
                fo.write(bytes([t | (0x80 if i == len(keep) - 1 else 0)]) + len(d).to_bytes(3, "big") + d)
            head = fo.tell()
            fi.seek(audio_at)
            while True:
                buf = fi.read(4 * 1024 * 1024)
                if not buf:
                    break
                fo.write(buf)
                if job is not None:
                    job["done_bytes"] = job.get("done_bytes", 0) + len(buf)
    want = src.stat().st_size - audio_at
    if tmp.stat().st_size - head != want or flac_info(tmp).get("samples") != flac_info(src).get("samples"):
        tmp.unlink(missing_ok=True)
        raise IOError(f"copy check failed for {src.name}")
    os.replace(tmp, dst)
