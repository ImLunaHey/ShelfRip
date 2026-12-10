"""Cross-process optical-drive lock files and heartbeat management."""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import threading
import time
from pathlib import Path

LOCK_HEARTBEAT = 30
LOCK_STALE = 150


def lock_path(cfg: dict, device: str) -> Path:
    key = re.sub(r"[^A-Za-z0-9]", "", device).upper() or "UNKNOWN"
    return Path(cfg["output_root"]) / f".ripping_{key}.lock"


def drive_locked(cfg: dict, device: str) -> bool:
    p = lock_path(cfg, device)
    try:
        return time.time() - p.stat().st_mtime < LOCK_STALE
    except OSError:
        return False


def same_disc_elsewhere(cfg: dict, drive: dict, busy: set, status: dict) -> bool:
    """A drive without a letter holding the disc another drive is ripping right now (in this window
    or another): Windows hides a busy drive's letter for a moment, and MakeMKV then lists it as
    \\Device\\CdRom0. Drives with letters are never second-guessed."""
    label = drive.get("disc_label") or ""
    if not label or re.fullmatch(r"[A-Za-z]:", drive["device"]):
        return False
    if any(status.get(b, {}).get("label") == label for b in busy if b != drive["device"]):
        return True
    try:
        for p in Path(cfg["output_root"]).glob(".ripping_*.lock"):
            if p == lock_path(cfg, drive["device"]) or time.time() - p.stat().st_mtime >= LOCK_STALE:
                continue
            if json.loads(p.read_text(encoding="utf-8") or "{}").get("disc_label") == label:
                return True
    except (OSError, ValueError):
        pass
    return False


def clear_stale_locks(cfg: dict) -> int:
    """Remove lock files left by a Shelfrip that was closed mid-rip (no heartbeat for a while)."""
    n = 0
    try:
        for p in Path(cfg["output_root"]).glob(".ripping_*.lock"):
            try:
                if time.time() - p.stat().st_mtime >= LOCK_STALE:
                    p.unlink()
                    n += 1
            except OSError:
                pass
    except OSError:
        pass
    return n


def acquire_lock(cfg: dict, drive: dict) -> Path | None:
    """Claim a drive across every running copy of this script. None if taken."""
    p = lock_path(cfg, drive["device"])
    for _ in range(2):
        try:
            fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if drive_locked(cfg, drive["device"]):
                return None
            try:
                p.unlink()  # stale lock from a window that was closed mid-rip
            except OSError:
                return None
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"pid": os.getpid(), "disc_label": drive["disc_label"],
                                 "started": dt.datetime.now().isoformat(timespec="seconds")}))
        return p
    return None


def heartbeat(p: Path, stop: threading.Event) -> None:
    while not stop.wait(LOCK_HEARTBEAT):
        try:
            os.utime(p)
        except OSError:
            pass


