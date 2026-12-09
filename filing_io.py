"""Verified media transfers, with cancellation supplied by the filing service."""
from __future__ import annotations

import errno
import json
import os
import shutil
from pathlib import Path

import paths
import split


def same_volume(src: Path, dst_dir: Path) -> bool:
    try:
        return src.stat().st_dev == dst_dir.stat().st_dev
    except OSError:
        return False


def _mp4_length(path: Path) -> float:
    """Seconds from an MP4's movie header (moov/mvhd). MKVToolNix reads MP4s but gives no length
    for them, so a HandBrake MP4 encode used to look 0 s long and was thrown away."""
    import struct
    def boxes(f, start: int, end: int):
        pos = start
        while pos + 8 <= end:
            f.seek(pos)
            size, kind = struct.unpack(">I4s", f.read(8))
            head = 8
            if size == 1:
                size, head = struct.unpack(">Q", f.read(8))[0], 16
            elif size == 0:
                size = end - pos
            if size < head:
                return
            yield kind, pos + head, pos + size
            pos += size
    with open(path, "rb") as f:
        end = f.seek(0, 2)
        for kind, body, stop in boxes(f, 0, end):
            if kind == b"moov":
                for k2, b2, _ in boxes(f, body, stop):
                    if k2 == b"mvhd":
                        f.seek(b2)
                        version = f.read(4)[0]
                        if version == 1:
                            _, _, scale, length = struct.unpack(">QQIQ", f.read(28))
                        else:
                            _, _, scale, length = struct.unpack(">IIII", f.read(16))
                        return length / scale if scale else 0
    return 0


def _length(path: Path, mkvmerge: str) -> float:
    import subprocess
    if path.suffix.lower() in (".mp4", ".m4v"):
        return _mp4_length(path)
    r = subprocess.run([mkvmerge, "-J", str(path)], capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=300, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return (json.loads(r.stdout or "{}").get("container", {}).get("properties", {}).get("duration") or 0) / 1e9


def verify_copy(src: Path, copy: Path, cfg: dict, slack: float = 1) -> str:
    """'' if the copy plays as long as the original (MKVToolNix reads both), else what's wrong.
    The sizes already match; this catches a copy that was garbled on the way (a flaky network)."""
    if src.suffix.lower() != ".mkv" or copy.suffix.lower() not in (".mkv", ".mp4", ".partial", ".m4v"):
        return ""
    try:
        mkvmerge = split.tool(cfg, "mkvmerge")
    except Exception:
        mkvmerge = None
    if not mkvmerge:
        return ""
    try:
        a, b = _length(src, mkvmerge), _length(copy, mkvmerge)
    except Exception as exc:
        return f"couldn't read it back: {exc}"
    if a and abs(a - b) > slack:
        return f"it plays {b:.0f} s instead of {a:.0f} s"
    return ""


def copy_with_progress(src: Path, dst: Path, job: dict, *, beat, stopped, verify, same_device=same_volume) -> None:
    """Move src to dst, counting bytes into job for the progress bar. On the same drive it's a
    rename; across drives it copies to dst.partial, checks the size, renames, then deletes src."""
    paths.make_folder(dst.parent, "the library folder")
    if same_device(src, dst.parent):
        try:
            os.replace(src, dst)
        except OSError as exc:
            # Mount boundaries can reject a rename even when same_device agrees.
            if exc.errno != errno.EXDEV:
                raise
        else:
            job["done_bytes"] += dst.stat().st_size
            return
    tmp = dst.with_name(dst.name + ".partial")
    size = src.stat().st_size
    with open(src, "rb") as fi, open(tmp, "wb") as fo:
        while True:
            buf = fi.read(8 * 1024 * 1024)
            if not buf:
                break
            fo.write(buf)
            job["done_bytes"] += len(buf)
            try:
                beat(job)
            except stopped:
                fo.close()
                tmp.unlink(missing_ok=True)
                raise
    if tmp.stat().st_size != size:
        tmp.unlink(missing_ok=True)
        raise IOError(f"size mismatch copying {src.name}")
    bad = verify(src, tmp)
    if bad:  # keep the original: it's only deleted once the copy is known to be good
        tmp.unlink(missing_ok=True)
        raise IOError(f"the copy of {src.name} didn't check out ({bad}), so the original was kept")
    os.replace(tmp, dst)
    shutil.copystat(src, dst)
    src.unlink()


