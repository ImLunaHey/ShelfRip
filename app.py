r"""
app.py - Shelfrip: one app for ripping, naming, reviewing and filing.

Double-click Shelfrip.exe (installed), or "Run Shelfrip.bat" in a copy run from the scripts. It opens one
page in your browser
(http://localhost:8765, only reachable from this PC) with three tabs:

  Drives    what's in each drive and how far each rip has got. Auto-rip rips every disc
            as soon as you insert it; "Rip loaded discs now" rips what's in the drives once.
  Review    the review page: check names, then file into Plex. New rips are named here
            automatically as soon as they finish.
  Settings  folders, MakeMKV/MKVToolNix locations, Plex address, and your keys (keys are
            never shown, only whether they're set).

Keep the app's window open while it works (it's minimized to the taskbar). Use Quit on the
page, or close that window, to stop it.

Only the Python standard library is used.
"""

from __future__ import annotations

import json
from pathlib import Path
import os
import signal
import socket
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer

import desktop
import health
import tidy
import progress  # noqa: F401  (bundled into the exe)
import trouble
import identify
import paths
import review
import rip_all
import supporting

import app_discs
import app_notifications
import app_progress
import app_reports
import app_settings
import app_setup
# Keep existing helper imports available to callers during the staged split.
from app_discs import disc_kind, identify_disc, label_guess
from app_reports import report_media_server
from app_setup import rip_folder_in_library
from app_settings import JOB_DEFAULTS, SECRETS, SETTINGS, CHOICES


# --------------------------------------------------------------------------- alerts


def notify(title: str, text: str) -> None:
    app_notifications.notify(title, text, _read_config(), tray=lambda: TRAY)


# --------------------------------------------------------------------------- before ripping


def in_plex_already(dev: str, label: str, cfg: dict, ident: dict | None = None) -> str:
    return app_discs.in_plex_already(dev, label, cfg, ident, library=review.library)


# --------------------------------------------------------------------------- ripping

class Ripper:
    """Watches the drives and runs rips (the same code as rip_all.py --watch)."""

    def __init__(self) -> None:
        self.stopping = threading.Event()
        self.cfg: dict | None = None
        self.error = ""
        self.drives: list[dict] = []
        self.recent_ejects: dict[str, tuple[str, float]] = {}
        self.busy: set[str] = set()
        self.finished: dict[str, str] = {}
        self.wake = threading.Event()
        self.rip_once = False
        self.rip_request: dict = {}
        self.force: set[str] = set()
        self.held: dict[str, str] = {}   # device -> label held back because Plex has it
        self.match: dict[str, dict] = {}  # device -> what its disc was recognised as before ripping
        raw = _read_config()
        self.auto = bool(raw.get("auto_rip", False))
        self.watch = health.Watchdog(notify=notify)
        self._watched = 0.0
        self._upkeep = 0.0
        self._told_folder = ""
        self._locks_checked = False
        self.beat = time.time()
        rip_all.ON_EJECT.append(self.after_eject)
        rip_all.ON_DONE.append(self.after_rip)
        rip_all.ON_LOW_SPACE.append(lambda why: notify("Rip folder is full", why))
        rip_all.ON_CHOOSE.append(lambda dev, label: notify(f"{dev}: choose the titles", f"{label} is read. Tick the titles to rip on its drive card, then press Rip."))
        rip_all.ON_ERROR.append(lambda dev, label, err: trouble.record("Rip failed", label, err, f"drive {dev}", with_trace=True))
        threading.Thread(target=self.loop, daemon=True).start()

    def after_eject(self, device: str) -> None:
        """Discard the old media snapshot as soon as eject succeeds, then verify it."""
        drive = next((d for d in self.drives if d["device"] == device), None)
        if drive:
            self.recent_ejects[device] = (drive.get("disc_label", ""), time.monotonic())
        self.drives = self.after_eject_scan(self.drives)
        self.finished.pop(device, None)
        self.held.pop(device, None)
        self.match.pop(device, None)
        rip_all.STATUS.pop(device, None)
        self.wake.set()

    def after_eject_scan(self, drives: list[dict]) -> list[dict]:
        """Ignore a brief stale OS snapshot; a new label or timeout restores discovery."""
        result = []
        present = {d["device"] for d in drives}
        for device in list(self.recent_ejects):
            if device not in present:
                self.recent_ejects.pop(device, None)
        for d in drives:
            recent = self.recent_ejects.get(d["device"])
            if recent:
                label, at = recent
                if time.monotonic() - at < 5 and d.get("disc_label") in (label, ""):
                    d = {**d, "loaded": False, "disc_label": "", "audio": False}
                else:
                    self.recent_ejects.pop(d["device"], None)
            result.append(d)
        return result

    def load(self) -> None:
        """Re-read settings each loop, so changes in Settings apply without a restart. A setup problem
        (no rip folder, no MakeMKV) is kept in self.error for the Home page instead of raising."""
        try:
            self.cfg = rip_all.load_config(exit_on_error=False)
            self.error = ""
            from pathlib import Path
            rip_all.LOG_FILE = Path(self.cfg["output_root"]) / "disc_ripper.log"
        except rip_all.SetupError as exc:
            self.cfg, self.error = None, str(exc)
        except Exception as exc:
            self.cfg, self.error = None, f"Couldn't read the settings: {exc}"

    def loop(self) -> None:
        """The background loop: watch the drives, start a rip for each new disc (when auto-rip is on
        or you clicked Rip), plan finished rips for review, and do the hourly upkeep."""
        while not self.stopping.is_set():
            self.beat = time.time()
            if review.UPDATING:
                self.wake.wait(1)
                self.wake.clear()
                continue
            self.load()
            if self.error and self.rip_request.get("state") == "pending":
                self.rip_request = {"state": "failed", "message": self.error}
                self.rip_once = False
            if self.cfg:
                try:
                    paths.make_folder(self.cfg["output_root"], "the rip folder")
                except OSError as exc:
                    self.error = str(exc)
                    if self.rip_request.get("state") == "pending":
                        self.rip_request = {"state": "failed", "message": self.error}
                        self.rip_once = False
                    if self._told_folder != self.error:  # once per problem, not every few seconds
                        self._told_folder = self.error
                        rip_all.log(self.error)
                        trouble.record("Couldn't create the rip folder", "", self.error)
                    self.wake.wait(max(15, int(self.cfg.get("watch_poll_seconds") or 15)))
                    self.wake.clear()
                    continue
                self._told_folder = ""
                if not self._locks_checked:  # left by a Shelfrip that was closed mid-rip
                    self._locks_checked = True
                    try:
                        if rip_all.clear_stale_locks(self.cfg):
                            rip_all.log("Removed drive lock files left by a rip that didn't finish")
                    except Exception:
                        pass
                try:
                    drives = rip_all.scan_drives(self.cfg)
                    if self.stopping.is_set():
                        break
                    for d in drives:
                        d["locked_elsewhere"] = (d["device"] not in self.busy and d["loaded"]
                                                 and rip_all.drive_locked(self.cfg, d["device"]))
                    self.drives = self.after_eject_scan(drives)
                    try:
                        for t in review.auto_file_tick(log=rip_all.log):
                            notify("Filed automatically", f"{t} matched with confidence and is being filed into your library.")
                    except Exception as exc:
                        rip_all.log(f"auto-file check failed: {exc}")
                    if time.time() - self._watched > 60:  # stuck rips
                        self._watched = time.time()
                        try:
                            from pathlib import Path as _P
                            self.watch.check(self.busy, rip_all.STATUS, _P(self.cfg["output_root"]))
                        except Exception as exc:
                            rip_all.log(f"stuck-rip check failed: {exc}")
                    try:
                        for t in review.resume_tick(log=rip_all.log):
                            notify("Finishing a filing", f"{t}: picking up the filing that was interrupted.")
                    except Exception as exc:
                        rip_all.log(f"resume check failed: {exc}")
                    if time.time() - self._upkeep > 600:  # every 10 minutes
                        self._upkeep = time.time()
                        try:  # discs that couldn't be named (say TMDB was unreachable): try again
                            if review.unnamed_folders():
                                n = review.plan_new_folders()
                                if n:
                                    rip_all.log(f"Named {n} disc(s) that couldn't be named before")
                        except Exception as exc:
                            rip_all.log(f"naming retry failed: {exc}")
                        try:
                            made = health.backup(paths.DATA_DIR, Path(self.cfg["output_root"]))
                            if made:
                                rip_all.log(f"Backed up your Shelfrip data: {made.name}")
                        except Exception as exc:
                            rip_all.log(f"backup failed: {exc}")
                    try:
                        weekly_recap()
                    except Exception as exc:
                        rip_all.log(f"weekly recap failed: {exc}")
                    with review.LOCK:  # update admission and new rip workers share one gate
                        if not review.UPDATING and (self.auto or self.rip_once):
                            requested = self.rip_once
                            self.rip_once = False
                            outcomes = [] if requested else None
                            force, self.force = self.force, set()
                            rip_all.rip_loaded(self.cfg, self.busy, self.finished, notify_locked=False,
                                               force=force, skip=self.check_first, outcomes=outcomes)
                            if requested:
                                self.rip_request = {"state": "done", "outcomes": outcomes}
                except Exception as exc:
                    if self.rip_request.get("state") == "pending":
                        self.rip_request = {"state": "failed", "message": str(exc)}
                    self.error = f"Couldn't check the drives: {exc}"
                    trouble.record("Couldn't check the drives", "", str(exc), with_trace=True)
            poll = int((self.cfg or {}).get("watch_poll_seconds") or 15)
            self.wake.wait(1 if self.recent_ejects else max(5, poll))
            self.wake.clear()

    def check_first(self, d: dict) -> bool:
        """Before ripping: hold the disc back if Plex already has it (same or better quality)."""
        ident = None if d.get("audio") else self.recognise(d)
        if not self.cfg.get("check_plex_before_rip", True):
            return False
        if d.get("audio"):  # music CD: filed before (by its disc id)?
            import music
            try:
                why = music.in_library(d, {**identify.DEFAULTS, **self.cfg})
            except Exception as exc:
                rip_all.log(f"{d['device']} [{d['disc_label']}] couldn't check the music library first ({exc})")
                why = ""
            if why:
                self.finished[d["device"]] = d["disc_label"]
                self.held[d["device"]] = d["disc_label"]
                rip_all.STATUS[d["device"]] = {"label": d["disc_label"], "state": "in_plex", "message": why}
                rip_all.log(f"{d['device']} [{d['disc_label']}] {why}")
                notify("Already in Plex", f"{why} Swap the disc, or click Rip anyway.")
            return bool(why)
        try:
            why = in_plex_already(d["device"], d["disc_label"], self.cfg, ident=ident)
        except Exception as exc:
            rip_all.log(f"{d['device']} [{d['disc_label']}] couldn't check Plex first ({exc})")
            return False
        if why:
            self.finished[d["device"]] = d["disc_label"]
            self.held[d["device"]] = d["disc_label"]
            rip_all.STATUS[d["device"]] = {"label": d["disc_label"], "state": "in_plex", "message": why}
            rip_all.log(f"{d['device']} [{d['disc_label']}] {why}")
            notify("Already in Plex", f"{d['disc_label']}: {why} Swap the disc, or click Rip anyway.")
            return True
        return False

    def recognise(self, d: dict) -> dict | None:
        """What the disc in this drive is (before ripping), remembered so the page can show its box art."""
        try:
            ident = identify_disc(d["device"], d["disc_label"], self.cfg)
        except Exception:
            ident = None
        if ident:
            eps = ident.get("episodes") or []
            self.match[d["device"]] = {"label": d["disc_label"], "kind": ident["kind"], "title": ident.get("title") or "",
                                       "year": ident.get("year") or "", "tmdb_id": ident.get("tmdb_id") or "",
                                       "season": eps[0][0] if eps else None, "how": ident.get("how") or ""}
        else:  # box art only: a TMDB guess from the label, so the card isn't a blank circle while it rips
            try:
                guess = label_guess(d["disc_label"], review.TMDB)
            except Exception:
                guess = None
            if guess:
                self.match[d["device"]] = {"label": d["disc_label"], **guess}
        return ident or {}  # {} = looked, not recognised (in_plex_already won't look again)

    def after_rip(self, disc: dict, out_dir) -> None:
        """Name the new rip straight away so it's waiting on the Review tab."""
        if not disc:
            return
        label, dev = disc.get("disc_label"), disc.get("drive")
        try:
            n = review.plan_new_folders()
            saved = disc.get("titles_saved", 0) if disc.get("status") != "ok" else None
            rip_all.log(f"{label}: named, ready to review" if n else
                        f"{label}: nothing was saved" if saved == 0 else f"{label}: ripped")
        except Exception as exc:
            rip_all.log(f"{label}: couldn't name it ({exc})")
        ok = disc.get("status") == "ok"
        if not ok and disc.get("status") != "cancelled":
            trouble.record("Rip didn't finish", label or "",
                           f"{disc.get('titles_saved', 0)} titles saved, {disc.get('titles_failed', 0)} failed"
                           + (f". MakeMKV said: {disc['makemkv_error']}" if disc.get("makemkv_error") else ""),
                           f"drive {dev}; read errors: {disc.get('read_errors', 0)}; "
                           f"damaged files: {', '.join(disc.get('damaged_files') or []) or 'none'}")
        notify(f"{dev} finished" if ok else f"{dev} needs a look",
               f"{label} is ripped and waiting in Review. Check the names, then file it to eject the disc."
               if ok else f"{label}: {disc['makemkv_error']}" if disc.get("drive_lost")
               else f"{label} finished with problems ({disc.get('titles_failed', 0)} titles failed).")

    def state(self) -> dict:
        """Everything the Home page polls for: each drive with its rip progress and filing status,
        setup problems, queue stats, errors to offer reporting, and the latest log lines."""
        drives = []
        for d in self.drives:
            st = dict(rip_all.STATUS.get(d["device"], {}))
            st.pop("cancel", None)
            ripping = d["device"] in self.busy
            if not ripping and st.get("state") in ("scanning", "choosing", "ripping"):
                st["state"] = "idle"
            if d.get("access_error") and not ripping:
                st.update(state="error", message=d["access_error"], label=d["disc_label"])
            drives.append({"device": d["device"], "loaded": d["loaded"], "label": d["disc_label"],
                           "ripping": ripping, "elsewhere": d.get("locked_elsewhere", False),
                           "already": self.finished.get(d["device"]) == d["disc_label"] and not ripping,
                           **{k: v for k, v in st.items() if k != "label"},
                           "rip_label": st.get("label", "")})
        try:
            plans = review.list_plans()
        except Exception:
            plans = []
        waiting = len(plans)
        by_disc = {p.get("disc_label"): p for p in plans}
        for d in drives:  # what's in each drive, for its box art
            p = by_disc.get(d["label"]) if d["label"] else None
            m = self.match.get(d["device"])
            if p and p.get("kind") in ("movie", "tv", "music"):
                d["match"] = {"kind": p["kind"], "title": p.get("album") if p["kind"] == "music" else p.get("title"),
                              "year": p.get("year") or "", "tmdb_id": str(p.get("tmdb_id") or ""),
                              "season": p.get("season"), "folder": p["folder"], "how": "named for review"}
            elif m and m.get("label") == d["label"]:
                d["match"] = m
            fs = review.filing_status(p) if p else None
            if fs:
                d["filing"] = fs
            elif d["label"] and not p and d["already"] and review.filed_label(d["label"]):
                d["filed"] = True  # filed, and the disc is still in the drive (eject after filing is off)
        try:
            setup = setup_check()
        except Exception:
            setup = []
        active = rips_in_progress(review.RIP_ROOT)
        by_label = {a["label"]: a for a in active}
        for d in drives:  # attach folder-based progress (and speed / time left) to each drive
            a = by_label.get(rip_all.safe_folder_name(d["label"] or ""))
            if a and (d["ripping"] or d["elsewhere"]):
                want = d.get("bytes_total") or 0
                if want and d["ripping"]:  # only what this rip saves (not titles left out, or already done)
                    got = max(0, a["done"] - (d.get("bytes_base") or 0))  # files finished before a resume/retry don't count
                    a = {**a, "total": want, "pct": min(99, int(100 * got / want)),
                         "eta_s": int((want - got) / (a["mb_s"] * 1e6)) if a["mb_s"] and want > got else None}
                d["progress"] = a
        try:
            stats = job_stats(waiting, len(self.busy))
        except Exception as exc:
            stats = {"error": str(exc)}
        filing = sum(1 for jb in review.JOBS.values() if jb.get("state") == "running")
        if time.time() - _LEFT["t"] > 20:
            _LEFT.update(t=time.time(), n=len(health.leftovers()), gui=health.makemkv_window_open())
        offer = {**JOB_DEFAULTS, **_read_config()}.get("offer_error_reports", True)
        return {"rip_request": self.rip_request, "failures": trouble.pending() if offer else [], "leftover_makemkv": _LEFT["n"], "makemkv_open": _LEFT["gui"], "auto": self.auto, "error": self.error, "drives": drives, "stats": stats, "filing": filing, "waiting": waiting, "setup": setup, "active": active,
                "log": list(rip_all.LOG_LINES)[-40:]}


RIPPER: Ripper | None = None
_LEFT = {"t": 0.0, "n": 0, "gui": False}


def weekly_recap() -> None:
    """Sunday evening: a notification with your week (once a week, only if you filed something)."""
    import datetime as _dt
    now = _dt.datetime.now()
    if now.weekday() != 6 or now.hour < 18:
        return
    state_path = paths.DATA_DIR / "recap.json"
    try:
        sent = json.loads(state_path.read_text(encoding="utf-8")).get("sent")
    except Exception:
        sent = None
    week = (now.date() - _dt.timedelta(days=6)).isoformat()
    if sent == week:
        return
    cfg = {**rip_all.DEFAULT_CONFIG, **JOB_DEFAULTS, **_read_config()}
    if not cfg.get("output_root"):
        return
    w = progress.compute(Path(cfg["output_root"]), int(cfg.get("job_total_discs") or 0))["week"]["this"]
    state_path.write_text(json.dumps({"sent": week}), encoding="utf-8")
    if w["discs"]:
        last = progress.compute(Path(cfg["output_root"]), int(cfg.get("job_total_discs") or 0))["week"]["last"]
        more = f" That's {w['discs'] - last['discs']} more than last week." if w["discs"] > last["discs"] else ""
        notify("Your week on the shelf", f"You filed {w['discs']} disc{'s' if w['discs'] != 1 else ''}: "
               f"{w['hours']:g} hours and {w['extras']} extras, for {w['xp']:,} XP.{more}")


def busy_labels() -> set[str]:
    """Discs in a drive right now: their folders are never tidied away."""
    return {d["disc_label"] for d in (RIPPER.drives if RIPPER else []) if d.get("loaded") and d.get("disc_label")}
TRAY: "desktop.Tray | None" = None


def tray_status() -> str:
    """One line for the tray icon: what the drives are doing and what's waiting."""
    if not RIPPER:
        return "Shelfrip"
    parts = []
    for d in RIPPER.drives:
        st = rip_all.STATUS.get(d["device"], {})
        if d["device"] in RIPPER.busy:
            pct = st.get("pct")
            parts.append(f"{d['device']} ripping" + (f" {pct}%" if pct else ""))
    try:
        n = len(review.list_plans())
    except Exception:
        n = 0
    if n:
        parts.append(f"{n} to review")
    return " · ".join(parts) or ("Auto-rip on, waiting for a disc" if RIPPER.auto else "Idle")


_EXIT_LOCK = threading.Lock()
STOP_REQUESTED = False


def active_jobs() -> list[str]:
    import importer
    running = sorted(RIPPER.busy) if RIPPER else []
    running += [k for k, j in review.JOBS.items() if j.get("state") == "running"]
    running += [k for k, j in importer.JOBS.items() if j.get("state") in ("running", "naming")]
    if supporting.snapshot()["state"] == "running":
        running.append("TV supporting files")
    return running


def _confirm_exit(ask: bool) -> bool:
    running = active_jobs()
    if running and ask and os.name == "nt":
        import ctypes
        u32 = ctypes.WinDLL("user32")
        u32.MessageBoxW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint]
        if u32.MessageBoxW(None, f"Still working on: {', '.join(running)}.\n\nQuitting stops it (a rip is cut off and "
                           "starts again next time). Quit anyway?", "Quit Shelfrip", 0x4 | 0x30 | 0x40000) != 6:
            return False  # MB_YESNO | MB_ICONWARNING | MB_TOPMOST; 6 = Yes
    elif running and ask:
        rip_all.log("Still working. Use Quit or Restart on the page to confirm stopping active jobs.")
        return False
    return True


def stop_work() -> None:
    """Stop new work before closing supervised rippers and ongoing filing jobs."""
    supporting.cancel_refresh()
    if RIPPER:
        RIPPER.stopping.set()
        RIPPER.auto = RIPPER.rip_once = False
        RIPPER.wake.set()
    for dev in list(rip_all.PROCS) + list(rip_all.PICKS):
        rip_all.cancel(dev)
    for job in list(review.JOBS.values()):
        if job.get("state") == "running":
            job["stop"] = True
    import processes
    processes.shutdown()
    deadline = time.monotonic() + 5
    for worker in list(review.THREADS.values()):
        if worker is not threading.current_thread() and worker.is_alive():
            worker.join(timeout=max(0, deadline - time.monotonic()))


def quit_app(ask: bool = True) -> None:
    if not _confirm_exit(ask):
        return
    if not _EXIT_LOCK.acquire(blocking=False):
        return
    stop_work()
    if TRAY:
        TRAY.remove()
    if sys.platform.startswith("linux"):
        import linux_window
        linux_window.close()
    os._exit(0)


HUNG = {"why": ""}


def app_problem(url: str) -> str:
    """'' if Shelfrip is working, else what isn't (checked from the tray's own thread)."""
    try:
        with urllib.request.urlopen(url + "api/version", timeout=8) as r:
            r.read()
    except Exception:
        return "Its page has stopped answering."
    if RIPPER and time.time() - RIPPER.beat > 20 * 60:
        return "It has stopped checking the drives."
    return ""


def restart_app(ask: bool = True, entry: Path | None = None) -> None:
    """Start a fresh Shelfrip (after a short pause, so this one has let go of its port) and quit."""
    import base64
    import subprocess
    if not _confirm_exit(ask):
        return
    if sys.platform.startswith("linux"):
        if not _EXIT_LOCK.acquire(blocking=False):
            return
        stop_work()
        if TRAY:
            TRAY.remove()
        import linux_window
        linux_window.close()
        # exec preserves the process ID and environment, closes non-inheritable
        # sockets and resets all worker threads. No helper can race the old server.
        command = [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, str(entry or Path(__file__).resolve())]
        args = [a for a in sys.argv[1:] if not a.startswith("--port=")]
        os.execv(sys.executable, command + args + [f"--port={review.PORT}"])
        return
    if getattr(sys, "frozen", False):
        exe, args = sys.executable, []
    else:
        pyw = Path(sys.executable).with_name("pythonw.exe")
        exe, args = str(pyw if pyw.exists() else sys.executable), [str(Path(__file__).resolve())]
    q = lambda x: "'" + str(x).replace("'", "''") + "'"
    ps = f"Start-Sleep -Seconds 4; Start-Process -FilePath {q(exe)}" + (f" -ArgumentList {','.join(q(a) for a in args)}" if args else "")
    if os.name == "nt":
        if not _EXIT_LOCK.acquire(blocking=False):
            return
        stop_work()  # finish cleanup before starting the replacement's delay
        subprocess.Popen(["powershell", "-NoProfile", "-EncodedCommand", base64.b64encode(ps.encode("utf-16-le")).decode()],
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0),
                         close_fds=True)
        if TRAY:
            TRAY.remove()
        os._exit(0)
        return
    quit_app(ask=False)


def start_tray(url: str, use_window: bool) -> None:
    """The notification-area icon and its menu (open, auto-rip on/off, show the log, quit)."""
    global TRAY
    shown = {"console": False}

    def toggle_auto():
        RIPPER.auto = not RIPPER.auto
        rip_all.log("Auto-rip on: insert discs any time" if RIPPER.auto else "Auto-rip off")
        RIPPER.wake.set()

    def toggle_console():
        shown["console"] = not shown["console"]
        desktop.show_console(shown["console"])

    def tray_action(action):
        if sys.platform.startswith("linux") and not _confirm_exit(True):
            desktop.open_window(url, use_window)
            desktop.notify("Shelfrip is still working", "Use Restart or Quit on the page to confirm stopping active jobs.")
            return
        action()

    def menu():
        try:
            n = len(review.list_plans())
        except Exception:
            n = 0
        items = [(f"Not responding: {HUNG['why']}", None) if HUNG["why"] else (f"Shelfrip: {tray_status()}", None), None,
                 ("Open Shelfrip", lambda: desktop.open_window(url, use_window))]
        if n:
            items.append((f"Review {n} disc{'s' if n != 1 else ''}", lambda: desktop.open_window(url + "#review", use_window)))
        items.append(("Pause auto-rip" if RIPPER and RIPPER.auto else "Turn auto-rip on", toggle_auto))
        if console:
            items.append(("Hide log window" if shown["console"] else "Show log window", toggle_console))
        elif desktop.LOG_PATH.exists():
            items.append(("Open the log", lambda: desktop.open_file(desktop.LOG_PATH)))
        items += [None, ("Restart Shelfrip", lambda: tray_action(restart_app)),
                  ("Quit Shelfrip", lambda: tray_action(quit_app))]
        return items

    console = desktop.owns_console()
    tray = desktop.create_tray("Shelfrip", lambda: desktop.open_window(url, use_window), menu)
    TRAY = tray  # retain failure details for Settings; a missing tray doesn't stop the app
    if not tray.start():
        return
    if console:
        desktop.show_console(False)  # the tray icon is the way back in now

    def keep_tip_fresh():
        fails, warned = 0, False
        while True:
            time.sleep(10)
            problem = app_problem(url)  # is the page still answering, and the drive watcher still running?
            fails = fails + 1 if problem else 0
            HUNG["why"] = problem if fails >= 3 else ""
            try:
                if HUNG["why"]:
                    tray.set_tip("Shelfrip isn't responding: right-click to restart it")
                    if not warned:
                        warned = True
                        tray.notify("Shelfrip isn't responding", f"{problem} Right-click the Shelfrip icon by the clock "
                                    "and choose Restart Shelfrip.")
                else:
                    warned = False
                    tray.set_tip(f"Shelfrip: {tray_status()}")
            except Exception:
                pass
    threading.Thread(target=keep_tip_fresh, daemon=True).start()


PROGRESS = app_progress.ProgressService()


def job_stats(waiting: int, ripping: int) -> dict:
    cfg = {**rip_all.DEFAULT_CONFIG, **identify.DEFAULTS, **JOB_DEFAULTS, **_read_config()}
    return PROGRESS.job_stats(cfg, waiting, ripping)


def dismiss_damaged(label: str) -> None:
    from pathlib import Path
    p = Path({**rip_all.DEFAULT_CONFIG, **_read_config()}["output_root"]) / rip_all.DAMAGED
    try:
        rows = json.loads(p.read_text(encoding="utf-8"))
        p.write_text(json.dumps([r for r in rows if r.get("label") != label], indent=2), encoding="utf-8")
    except Exception:
        pass


def rips_in_progress(root) -> list[dict]:
    return PROGRESS.rips_in_progress(root)


def setup_check() -> list[dict]:
    return app_setup.setup_check({**rip_all.DEFAULT_CONFIG, **identify.DEFAULTS, **_read_config()})


# --------------------------------------------------------------------------- library report

LIBRARY_REPORT = app_reports.LibraryReport()
REPORT = LIBRARY_REPORT.state


def build_report() -> None:
    LIBRARY_REPORT.build(library=review.library, cfg=review.CFG, tmdb=review.TMDB)


# --------------------------------------------------------------------------- updates

UPDATE: dict = {"app": paths.APP_NAME, "current": paths.APP_VERSION}
BOOT = f"{os.getpid()}-{time.time_ns()}"  # exec restarts retain the PID; every boot still needs a new ID


def _ver(v: str) -> tuple:
    return tuple(int(x) for x in __import__("re").findall(r"\d+", v)[:3])


def installed_copy() -> bool:
    """Is this the installed Shelfrip (not the portable zip or the scripts)? Only then can it update itself."""
    if sys.platform.startswith("linux"):
        import linux_install
        return linux_install.installed(paths.APP_DIR)
    return bool(getattr(sys, "frozen", False)) and (Path(sys.executable).parent / "unins000.exe").exists()


def install_update() -> None:
    """Download the new installer and run it. It closes Shelfrip, updates it and starts it again."""
    import tempfile
    url, size = UPDATE.get("installer"), UPDATE.get("size") or 0
    UPDATE.update(step="downloading", got=0)
    try:
        if sys.platform.startswith("linux"):
            import linux_update
            with review.LOCK:
                review.UPDATING = True
            def ensure_idle():
                if active_jobs():
                    raise ValueError("Work started before the update. Try again after it finishes.")
            ensure_idle()
            entry = linux_update.install(UPDATE, paths.UPDATE_REPO, lambda n: UPDATE.update(got=n), ensure_idle)
            UPDATE["step"] = "installing"
            restart_app(ask=False, entry=entry)
            return
        dst = Path(tempfile.gettempdir()) / f"Shelfrip Setup {UPDATE.get('latest')}.exe"
        req = urllib.request.Request(url, headers={"User-Agent": paths.USER_AGENT})
        with urllib.request.urlopen(req, timeout=60) as r, open(dst, "wb") as f:
            while True:
                buf = r.read(1 << 20)
                if not buf:
                    break
                f.write(buf)
                UPDATE["got"] = UPDATE.get("got", 0) + len(buf)
        if size and dst.stat().st_size != size:
            raise OSError("the download was incomplete")
        UPDATE["step"] = "installing"
        import subprocess
        subprocess.Popen([str(dst), "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CLOSEAPPLICATIONS"],
                         close_fds=True, creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
        threading.Timer(2.0, lambda: quit_app(ask=False)).start()
    except Exception as exc:
        UPDATE.update(step="error", error=f"Couldn't update: {exc}. Download it from the link instead.")
    finally:
        review.UPDATING = False


def make_problem_report() -> Path:
    """A zip of the logs and settings (keys removed) to send when asking for help."""
    import platform
    import zipfile
    cfg = _read_config()
    secret = ("key", "token", "secret", "password", "notify_url", "install_id")
    safe_cfg = {k: ("(removed)" if any(s in k.lower() for s in secret) and v else v) for k, v in cfg.items()}
    out_dir = paths.DATA_DIR / "reports"
    out_dir.mkdir(parents=True, exist_ok=True)
    dst = out_dir / f"Shelfrip report {time.strftime('%Y-%m-%d %H%M')}.zip"
    rip_root = review.RIP_ROOT
    info = [f"Shelfrip {paths.APP_VERSION}", f"Python {platform.python_version()} on {platform.platform()}",
            f"Frozen: {bool(getattr(sys, 'frozen', False))}, installed: {installed_copy()}", "", "Setup:"]
    try:
        info += [f"  {x['name']}: {'ok' if x['ok'] else 'NOT OK'} ({x['detail']})" for x in setup_check()]
    except Exception as exc:
        info.append(f"  couldn't check: {exc}")
    try:
        info += ["", "Drives:"] + [f"  {d['device']} {d.get('label') or '(empty)'}: {d.get('state') or ''} "
                                   f"{d.get('message') or ''} {d.get('stuck') or ''}" for d in RIPPER.state()["drives"]]
    except Exception:
        pass
    try:
        info += ["", "Rip folder:"] + [f"  {d.name}  {sum(f.stat().st_size for f in d.rglob('*') if f.is_file()) / 1e9:.1f} GB"
                                       for d in sorted(rip_root.iterdir()) if d.is_dir() and not d.name.startswith("_")]
    except Exception:
        pass
    try:
        info += ["", f"MakeMKV window open: {health.makemkv_window_open()}; "
                     f"makemkvcon left over from before: {len(health.leftovers())}"]
    except Exception:
        pass
    with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("about.txt", "\n".join(info))
        z.writestr("config (keys removed).json", json.dumps(safe_cfg, indent=2))
        try:  # MakeMKV's own output for the latest rips: what it read, and any error it gave
            recent = sorted([d for d in rip_root.iterdir() if d.is_dir() and (d / "makemkv_info.txt").exists()]
                            + [d for d in (rip_root / "_Filed").glob("*") if (d / "makemkv_info.txt").exists()],
                            key=lambda d: (d / "makemkv_info.txt").stat().st_mtime, reverse=True)[:3]
            for d in recent:
                for name in ("rip.log", "makemkv_info.txt", "disc_info.json"):
                    f = d / name
                    if f.exists():
                        z.writestr(f"rips/{d.name}/{name}", f.read_bytes()[-3_000_000:])
        except OSError:
            pass
        for f, name in ((desktop.LOG_PATH, "shelfrip.log"), (desktop.LOG_PATH.with_suffix(".old.log"), "shelfrip.old.log"),
                        (rip_root / "disc_ripper.log", "disc_ripper.log"), (rip_root / "rip_history.csv", "rip_history.csv"),
                        (rip_root / "damaged_discs.json", "damaged_discs.json")):
            try:
                if f.exists():
                    data = f.read_bytes()
                    z.writestr(name, data[-3_000_000:])
            except OSError:
                pass
    return dst


def check_update() -> None:
    """Ask GitHub once, at start, whether there's a newer release. Never blocks or fails loudly."""
    if not paths.UPDATE_REPO or not _read_config().get("check_updates", True):
        return
    try:
        req = urllib.request.Request(f"https://api.github.com/repos/{paths.UPDATE_REPO}/releases/latest",
                                     headers={"User-Agent": paths.USER_AGENT, "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=15) as r:
            rel = json.loads(r.read().decode("utf-8"))
        tag = str(rel.get("tag_name") or "")
        if tag and _ver(tag) > _ver(paths.APP_VERSION):
            UPDATE.update(latest=tag.lstrip("v"), url=rel.get("html_url") or "")
            import re as _re
            # downloads must come from this same repo, whatever its owner is called now (repos can move)
            home = str(rel.get("html_url") or "").split("/releases/")[0].lower()
            for a in rel.get("assets") or []:
                url = str(a.get("browser_download_url") or "")
                if sys.platform.startswith("linux"):
                    import linux_update
                    if linux_update.release_asset(a, tag.lstrip("v"), paths.UPDATE_REPO):
                        UPDATE.update(installer=url, size=int(a.get("size") or 0), digest=a["digest"],
                                      can_install=installed_copy())
                    continue
                if _re.search(r"setup.*\.exe$", str(a.get("name") or ""), _re.I) and home.startswith("https://github.com/") and \
                        url.lower().startswith(home + "/releases/download/"):
                    UPDATE.update(installer=url, size=int(a.get("size") or 0), can_install=installed_copy())
    except Exception:
        pass


# --------------------------------------------------------------------------- settings

def _read_config(strict: bool = False) -> dict:
    return app_settings.read_config(strict)


def settings_view() -> dict:
    """Every setting for the Settings page and setup wizard: saved value or default, label,
    kind and choices. Secrets are never sent back, only whether one is saved."""
    raw = _read_config()
    merged = {"check_plex_before_rip": True, "notifications": True, "check_updates": True, **JOB_DEFAULTS}
    merged.update(rip_all.DEFAULT_CONFIG)
    merged.update(identify.DEFAULTS)
    merged.update(raw)
    out = []
    for key, label, kind in SETTINGS:
        v = merged.get(key, "")
        if kind == "secret":  # never send a key back to the page
            v = bool(v) and "paste" not in str(v).lower()
        row = {"key": key, "label": label, "kind": kind, "value": v}
        if kind == "select":
            row["choices"] = CHOICES.get(key, [])
        out.append(row)
    lib = str(merged.get("plex_library_root") or "").strip()
    found = identify.library_dirs(merged)
    for row in out:  # what an empty Movies/TV folder setting means right now
        kind = {"movies_folder": "movies", "tv_folder": "tv"}.get(row["key"])
        if kind:
            name = found[kind]
            there = (bool(lib) or identify.is_full_path(name)) and identify.lib_path(Path(lib), name).is_dir()
            row["placeholder"] = f"{name} ({'found in your library' if there else 'made when the first disc is filed'})"
            row["value"] = identify.clean_lib_dir(row["value"], lib) or row["value"]
        elif row["key"] in ("handbrake_cli", "handbrake_preset_file", "handbrake_preset"):
            import handbrake
            if row["key"] == "handbrake_cli":
                row["placeholder"] = handbrake.cli(merged) or "not found: download HandBrakeCLI from handbrake.fr"
            elif row["key"] == "handbrake_preset_file":
                f = handbrake.preset_file(merged)
                row["placeholder"] = str(f) if f else "export your preset from HandBrake (Presets > Export)"
            else:
                names = [p["PresetName"] for p in handbrake.presets(merged)]
                row["placeholder"] = ("for example " + ", ".join(names[:4])) if names else "the name of your saved preset"
                row["presets"] = names
        elif row["key"] == "music_library_root" and lib:
            import music
            mr = str(music.music_root(merged))
            row["placeholder"] = f"{mr} ({'found in your library' if os.path.isdir(mr) else 'made when the first CD is filed'})"
    password_storage = {}
    if sys.platform.startswith("linux"):
        import linux_keyring
        password_storage = linux_keyring.status()
    return {"settings": out, "path": str(identify.CONFIG_PATH), "setup": setup_check(), "version": UPDATE,
            "password_storage": password_storage,
            "desktop": {"tray_active": bool(TRAY and TRAY.ok),
                        "tray_error": getattr(TRAY, "error", "") if TRAY else "Tray is disabled.",
                        **linux_desktop_status(),
                        "background": "--background" in sys.argv},
            "platform": sys.platform, "first_run": not raw.get("setup_done") and not raw.get("migrated_from"),
            "setup_step": raw.get("setup_step") or 0}


def linux_desktop_status() -> dict:
    if not sys.platform.startswith("linux"):
        return {}
    import linux_install
    return {"installed": installed_copy(), "start_at_login": linux_install.login_enabled()}


def save_settings(values: dict) -> None:
    """Merge the values from the Settings page or setup wizard into config.json.

    Only known keys are kept, each checked against its kind (number, yes/no, one of the listed
    choices, folder). An empty secret keeps the saved key. Raises ValueError with a message
    for the user when a value can't be used or the file can't be read.
    """
    with paths.CONFIG_LOCK:  # the wizard autosaves while you type: one read-modify-write at a time
        _save_settings(values)
    review.reload_config()
    if RIPPER:
        RIPPER.wake.set()


def _clean_libraries(v, main: str) -> list[dict]:
    return app_settings.clean_libraries(v, main)


def _save_settings(values: dict) -> None:
    app_settings.save_values(values)


# --------------------------------------------------------------------------- web

class Handler(review.Handler):
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        try:
            if u.path == "/api/drives":
                return self.send(200, {**RIPPER.state(), "boot": BOOT})
            if u.path == "/api/settings":
                return self.send(200, settings_view())
            if u.path == "/api/report":
                return self.send(200, REPORT)
            if u.path == "/api/supporting":
                return self.send(200, supporting.snapshot())
            if u.path == "/api/version":
                import platform
                return self.send(200, {**UPDATE, "os": platform.platform(terse=True), "donate": paths.DONATE_URL, "discord": paths.DISCORD_URL})
            if u.path == "/api/inbox":  # feedback and wrong-answer reports, on the copy that deployed the database
                import community
                if not community.admin_token():
                    return self.send(200, {"admin": False})
                cfg = {**rip_all.DEFAULT_CONFIG, **JOB_DEFAULTS, **_read_config()}
                try:
                    fb = community.admin("feedback" + ("?all=1" if "all=1" in (u.query or "") else ""), cfg)
                    rp = community.admin("reports", cfg)
                except Exception as exc:
                    return self.send(200, {"admin": True, "error": f"Couldn't reach the disc database: {exc}"})
                return self.send(200, {"admin": True, "feedback": fb.get("feedback", []), "reports": rp.get("reports", [])})
            if u.path == "/api/tidy":
                return self.send(200, tidy.scan(review.RIP_ROOT, busy_labels()))
            if u.path == "/api/seasons":
                return self.send(200, progress.seasons(review.TMDB, review.RIP_ROOT, review.LIB_ROOT))
            if u.path == "/api/progress":
                cfg = {**rip_all.DEFAULT_CONFIG, **JOB_DEFAULTS, **_read_config()}
                if not cfg.get("output_root"):
                    return self.send(200, {"none": True})
                return self.send(200, {**progress.compute(Path(cfg["output_root"]), int(cfg.get("job_total_discs") or 0)),
                                       "sharing": bool(cfg.get("share_discs", True))})
        except Exception as exc:
            return self.send(500, {"error": str(exc)})
        return super().do_GET()

    def do_POST(self):
        if not review.allowed_origin(self.headers.get("Origin")):
            return self.send(403, {"error": "forbidden"})
        u = urllib.parse.urlparse(self.path)
        if review.UPDATING and u.path not in ("/api/open", "/api/quit"):
            return self.send(409, {"error": "An update is being installed. Try again after Shelfrip restarts."})
        if u.path == "/api/supporting":
            try:
                body = self.body()
                if body.get("cancel") is True:
                    return self.send(200, supporting.cancel_refresh())
                replace = body.get("replace", False)
                if not isinstance(replace, bool):
                    raise ValueError("Choose whether to replace existing supporting files.")
                cfg = dict(review.CFG)
                return self.send(200, supporting.start_refresh(cfg, identify.tmdb_for(cfg), replace))
            except ValueError as exc:
                return self.send(400, {"error": str(exc)})
        if u.path == "/api/open":
            body = self.body()
            fragment = body.get("fragment", "")
            if fragment not in ("", "#review", "#settings"):
                return self.send(400, {"error": "Unknown page."})
            token = str(body.get("startup_id") or "")[:4096]
            threading.Thread(target=desktop.open_window,
                args=(f"http://127.0.0.1:{review.PORT}/{fragment}", _read_config().get("app_window", True), token), daemon=True).start()
            return self.send(200, {"ok": True})
        if u.path == "/api/linux/login" and sys.platform.startswith("linux"):
            try:
                import linux_install
                enabled = self.body().get("enabled")
                if not isinstance(enabled, bool):
                    raise ValueError("Choose whether to start at login.")
                linux_install.set_login(enabled)
                return self.send(200, settings_view())
            except (OSError, ValueError) as exc:
                return self.send(400, {"error": str(exc)})
        if u.path == "/api/report":
            if REPORT.get("state") != "running":
                threading.Thread(target=build_report, daemon=True).start()
                REPORT.update(state="running", step="Starting")
            return self.send(200, REPORT)
        if u.path == "/api/pick":  # the Browse buttons on the Settings page
            b = self.body()
            got, err = desktop.pick("file" if b.get("kind") == "file" else "folder", str(b.get("start") or ""),
                                    str(b.get("title") or ""))
            if err:
                rip_all.log(f"Browse: {err}")
            return self.send(200, {"path": got, "available": got is not None, "error": err})
        if u.path == "/api/import":  # a folder of videos ripped before, to be named like a fresh rip
            import importer
            b = self.body()
            if b.get("status"):
                return self.send(200, {"jobs": importer.JOBS})
            src = Path(str(b.get("path") or "").strip().strip('"'))
            libs = [identify.lib_path(review.LIB_ROOT, v) for v in identify.library_dirs(review.CFG, review.LIB_ROOT).values()]
            for x in identify.extra_libraries(review.CFG):  # the other libraries, for "Use multiple libraries"
                libs += [identify.lib_path(Path(x["path"]), v) for v in identify.library_dirs(identify.library_cfg(review.CFG, x["path"]), Path(x["path"])).values()]
            why = importer.problem(src, review.RIP_ROOT, libs)
            if why:
                return self.send(200, {"error": why})
            if not b.get("go"):  # first ask: what's there, for the confirmation
                vids = importer.videos(src)
                return self.send(200, {"path": str(src), "count": len(vids), "gb": round(sum(v.stat().st_size for v in vids) / 1e9, 1),
                                       "move": importer.same_drive(src, review.RIP_ROOT)})
            with review.LOCK:
                if review.UPDATING:
                    return self.send(409, {"error": "Shelfrip is updating. Import after it restarts."})
                job = importer.start(src, review.RIP_ROOT, review.CFG, log=rip_all.log,
                                     on_done=lambda _d: review.plan_new_folders())
            return self.send(200, {"ok": True, "job": job})
        if u.path == "/api/tidy":
            res = tidy.clean(review.RIP_ROOT, [str(x) for x in (self.body().get("ids") or [])], busy_labels())
            if res["done"]:
                rip_all.log(f"Tidied the rip folder: {len(res['done'])} item(s), {res['freed'] / 1e9:.1f} GB freed")
            return self.send(200, res)
        if u.path == "/api/trouble":  # an error report offered after a failure: send it, or not
            b = self.body()
            key = str(b.get("id") or "")
            if b.get("action") == "send":
                cfg = {**rip_all.DEFAULT_CONFIG, **JOB_DEFAULTS, **_read_config()}
                return self.send(200, trouble.send(key, str(b.get("note") or "")[:1000], str(b.get("contact") or ""), cfg))
            trouble.dismiss(key)
            return self.send(200, {"ok": True})
        if u.path == "/api/feedback":
            import community
            cfg = {**rip_all.DEFAULT_CONFIG, **JOB_DEFAULTS, **_read_config()}
            fb = self.body()
            if fb.get("logs"):
                try:
                    fb["setup"] = setup_check()
                except Exception:
                    pass
            return self.send(200, community.send_feedback(fb, cfg))
        if u.path == "/api/feedbacklogs":  # "See what's sent": the logs a report would carry
            # (trouble is imported at the top: importing it here too would make it a local name for
            # all of do_POST and break /api/trouble with UnboundLocalError)
            cfg = {**rip_all.DEFAULT_CONFIG, **JOB_DEFAULTS, **_read_config()}
            try:
                setup = setup_check()
            except Exception:
                setup = []
            text = trouble.logs_text(cfg, str(self.body().get("label") or ""), setup)
            return self.send(200, {"text": text or "(nothing to send yet)", "size": len(text)})
        if u.path == "/api/inbox":  # mark feedback done
            import community
            cfg = {**rip_all.DEFAULT_CONFIG, **JOB_DEFAULTS, **_read_config()}
            b = self.body()
            try:
                return self.send(200, community.admin("feedback", cfg, {"id": int(b.get("id") or 0), "done": bool(b.get("done", True))}))
            except Exception as exc:
                return self.send(200, {"error": str(exc)})
        if u.path == "/api/inboxlogs":  # download the logs a problem report carried, and open them
            import community
            cfg = {**rip_all.DEFAULT_CONFIG, **JOB_DEFAULTS, **_read_config()}
            r = community.save_feedback_logs(int(self.body().get("id") or 0), cfg)
            if r.get("path"):
                try:
                    desktop.open_file(Path(r["path"]))
                except OSError:
                    pass
            return self.send(200, r)
        if u.path == "/api/problem":
            try:
                dst = make_problem_report()
            except Exception as exc:
                return self.send(200, {"error": f"Couldn't make the report: {exc}"})
            if os.name == "nt":
                import subprocess
                subprocess.Popen(["explorer", "/select,", str(dst)])
            elif sys.platform.startswith("linux"):
                try:
                    desktop.open_file(dst.parent)
                except OSError:
                    pass  # the response still contains the report's path
            return self.send(200, {"path": str(dst), "issues": paths.APP_URL + "/issues/new"})
        if u.path == "/api/update":
            if not (UPDATE.get("installer") and UPDATE.get("can_install")):
                return self.send(200, {"error": "There's no update to install."})
            running = active_jobs()
            if running:
                return self.send(200, {"error": f"Still working on {', '.join(running)}. Update once that's done."})
            if UPDATE.get("step") not in ("downloading", "installing"):
                UPDATE["step"] = "downloading"
                threading.Thread(target=install_update, daemon=True).start()
            return self.send(200, UPDATE)
        if u.path not in ("/api/rip", "/api/settings", "/api/quit", "/api/restart"):
            return super().do_POST()
        try:
            b = self.body()
            if u.path == "/api/rip" and b.get("action") == "dismiss_damaged":
                dismiss_damaged(str(b.get("label") or ""))
                return self.send(200, {"ok": True})
            if u.path == "/api/rip":
                act = b.get("action")
                if act == "stop_leftovers":
                    n = health.stop_leftovers()
                    _LEFT.update(t=0.0)
                    rip_all.log(f"Stopped {n} MakeMKV process(es) left over from before")
                elif act in ("auto_on", "auto_off"):
                    RIPPER.auto = act == "auto_on"
                    rip_all.log("Auto-rip on: insert discs any time" if RIPPER.auto else "Auto-rip off")
                elif act == "rip_now":
                    if RIPPER.error:
                        return self.send(200, {**RIPPER.state(), "error": RIPPER.error})
                    RIPPER.rip_request = {"state": "pending"}
                    RIPPER.rip_once = True
                elif act == "cancel":
                    if not rip_all.cancel(str(b.get("device") or "")):
                        return self.send(200, {"error": "That drive isn't ripping."})
                elif act == "choose":  # the titles you ticked on a drive waiting for them
                    ids = b.get("ids")
                    if not isinstance(ids, list) or not all(isinstance(i, int) for i in ids):
                        return self.send(200, {"error": "Tick the titles to rip first."})
                    if not ids:
                        return self.send(200, {"error": "Tick at least one title, or cancel the rip."})
                    if not rip_all.choose(str(b.get("device") or ""), ids):
                        return self.send(200, {"error": "That drive isn't waiting for titles any more."})
                elif act == "eject":
                    dev = str(b.get("device") or "")
                    if dev in RIPPER.busy:
                        return self.send(200, {"error": "That drive is ripping. Cancel it first."})
                    rip_all.eject(dev)
                elif act == "rip_again":  # rip anyway (already ripped, or already in Plex)
                    dev = str(b.get("device") or "")
                    if any(d["device"] == dev and d.get("filing") for d in RIPPER.state()["drives"]):
                        return self.send(200, {"error": "That disc is being filed. Wait until it's done.", **RIPPER.state()})
                    RIPPER.finished.pop(dev, None)
                    RIPPER.held.pop(dev, None)
                    RIPPER.force.add(dev)
                    RIPPER.rip_once = True
                RIPPER.wake.set()
                return self.send(200, {"ok": True, **RIPPER.state()})
            if u.path == "/api/settings":
                save_settings(b.get("values") or {})
                return self.send(200, {"ok": True, **settings_view()})
            if u.path in ("/api/quit", "/api/restart"):
                running = active_jobs()
                if running and not b.get("force"):
                    return self.send(200, {"busy": running})
                self.send(200, {"ok": True})
                action = restart_app if u.path == "/api/restart" else quit_app
                threading.Timer(0.5, lambda: action(ask=False)).start()
                return
        except Exception as exc:
            return self.send(500, {"error": str(exc)})


class Server(ThreadingHTTPServer):
    # Python lets a server share a port that's already in use (SO_REUSEADDR). On Windows that means
    # Shelfrip could start on a port another program is using, and the browser would get that
    # program's answer instead (an "Unsupported method ('GET')" page). Take the port for ourselves.
    allow_reuse_address = os.name != "nt"

    def service_actions(self):
        if STOP_REQUESTED:
            quit_app(ask=False)

    def server_bind(self):
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def _is_shelfrip(port: int) -> bool:
    """Is Shelfrip itself already answering on this port?"""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/version", timeout=2) as r:
            info = json.loads(r.read().decode("utf-8"))
        return info.get("app") == paths.APP_NAME or ("current" in info and "app" not in info)
    except Exception:
        return False


def _port_taken(port: int) -> bool:
    """Is anything listening on this port, on 127.0.0.1 or ::1 ("localhost" can mean either)?"""
    for fam, host in ((socket.AF_INET, "127.0.0.1"), (getattr(socket, "AF_INET6", None), "::1")):
        if fam is None:
            continue
        try:
            with socket.socket(fam, socket.SOCK_STREAM) as s:
                s.settimeout(0.5)
                if s.connect_ex((host, port)) == 0:
                    return True
        except OSError:
            pass
    return False


def open_server() -> tuple[Server | None, int]:
    """Start the web server on 8765, or the next free port if another program has it.
    Returns (None, port) when Shelfrip is already running on that port."""
    for port in range(review.PORT, review.PORT + 20):
        if _is_shelfrip(port):
            return None, port
        if _port_taken(port):
            print(f"Port {port} is used by another program; trying {port + 1}.")
            continue
        try:
            return Server(("127.0.0.1", port), Handler), port
        except OSError:
            continue
    raise SystemExit(f"Couldn't find a free port between {review.PORT} and {review.PORT + 19}.")


def main() -> None:
    global RIPPER
    if "--detach" in sys.argv or "--desktop-launch" in sys.argv:
        if not sys.platform.startswith("linux"):
            raise SystemExit("--detach is supported on Linux.")
        import background
        args = [a for a in sys.argv[1:] if a not in ("--detach", "--background", "--desktop-launch")]
        if "--desktop-launch" in sys.argv and "--background" not in sys.argv:
            args.append("--open-window")
        result = background.launch([sys.executable, str(Path(__file__).resolve()), *args], desktop.LOG_PATH)
        print(f"Shelfrip {'is already running' if result['existing'] else 'started in the background'}: "
              f"http://127.0.0.1:{result['port']}/ (log: {desktop.LOG_PATH})")
        return
    for arg in sys.argv[1:]:
        if arg.startswith("--port="):
            port = int(arg.split("=", 1)[1])
            if not 1 <= port <= 65515:
                raise SystemExit("Port must be between 1 and 65515.")
            review.PORT = port
    if sys.platform.startswith("linux"):
        # The server loop performs cleanup outside the signal handler. Even
        # starting a thread here could acquire a lock held by interrupted code.
        def stop_signal(*_):
            global STOP_REQUESTED
            STOP_REQUESTED = True
        signal.signal(signal.SIGTERM, stop_signal)
        signal.signal(signal.SIGHUP, stop_signal)
    if desktop.use_log_file():
        print(f"\n=== Shelfrip {paths.APP_VERSION} started {time.strftime('%Y-%m-%d %H:%M:%S')}")
    srv, port = open_server()
    review.PORT = port
    url = f"http://127.0.0.1:{port}/"
    cfg = _read_config()
    use_window = cfg.get("app_window", True)
    if srv is None:
        print("Shelfrip is already running. Opening it.")
        if "--background" not in sys.argv or "--open-window" in sys.argv:
            if sys.platform.startswith("linux"):
                data = json.dumps({"startup_id": os.environ.get("XDG_ACTIVATION_TOKEN") or os.environ.get("DESKTOP_STARTUP_ID", "")}).encode()
                with urllib.request.urlopen(urllib.request.Request(url + "api/open", data=data,
                    headers={"Content-Type": "application/json"}), timeout=5) as response:
                    response.read()
            else:
                desktop.open_window(url, use_window)
        if sys.platform.startswith("linux"):
            import background
            background.ready(port, existing=True)
        return
    if paths.MIGRATION_NOTE:
        print(paths.MIGRATION_NOTE)
    if sys.platform.startswith("linux") and installed_copy():
        import linux_install
        linux_install.hold_running_lock()
    try:
        if health.find_leftovers():
            print(f"{len(health.LEFTOVER)} MakeMKV process(es) are still running from before.")
    except Exception:
        pass
    RIPPER = Ripper()
    threading.Thread(target=check_update, daemon=True).start()
    try:
        if review.RIP_ROOT.exists():
            print("Naming new rips...")
            print(f"  {review.plan_new_folders()} new disc(s) named.")
    except Exception as exc:
        print(f"  couldn't name new rips: {exc}")
    print(f"Shelfrip: {url}  (quit from the tray icon by the clock, or the Quit button on the page)")
    if cfg.get("tray_icon", True) or (os.name == "nt" and (sys.stdout is None or not desktop.owns_console())):
        start_tray(url, use_window)  # with no console window, the tray icon is the way to quit
    if "--background" not in sys.argv or "--open-window" in sys.argv:
        threading.Timer(0.8, lambda: desktop.open_window(url, use_window)).start()
    if sys.platform.startswith("linux"):
        import background
        background.ready(port)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_work()
        if TRAY:
            TRAY.remove()
        if sys.platform.startswith("linux"):
            import linux_window
            linux_window.close()
        srv.server_close()


if __name__ == "__main__":
    main()
