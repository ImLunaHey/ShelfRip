"""Desktop tray, restart and orderly shutdown."""
from __future__ import annotations

from pathlib import Path
import os
import sys
import threading
import time
import urllib.request

import desktop
import rip_all
import supporting


class Lifecycle:
    def __init__(self, review, entry: Path):
        self.review = review
        self.entry = entry
        self.ripper = None
        self.tray = None
        self.hung = {"why": ""}
        self.exit_lock = threading.Lock()
        self.stop_requested = False

    def busy_labels(self) -> set[str]:
        """Discs in a drive right now: their folders are never tidied away."""
        return {d["disc_label"] for d in (self.ripper.drives if self.ripper else []) if d.get("loaded") and d.get("disc_label")}

    def tray_status(self) -> str:
        """One line for the tray icon: what the drives are doing and what's waiting."""
        if not self.ripper:
            return "Shelfrip"
        parts = []
        for d in self.ripper.drives:
            st = rip_all.STATUS.get(d["device"], {})
            if d["device"] in self.ripper.busy:
                pct = st.get("pct")
                parts.append(f"{d['device']} ripping" + (f" {pct}%" if pct else ""))
        try:
            n = len(self.review.list_plans())
        except Exception:
            n = 0
        if n:
            parts.append(f"{n} to review")
        return " · ".join(parts) or ("Auto-rip on, waiting for a disc" if self.ripper.auto else "Idle")

    def active_jobs(self) -> list[str]:
        import importer
        running = sorted(self.ripper.busy) if self.ripper else []
        running += [k for k, j in self.review.JOBS.items() if j.get("state") == "running"]
        running += [k for k, j in importer.JOBS.items() if j.get("state") in ("running", "naming")]
        if supporting.snapshot()["state"] == "running":
            running.append("TV supporting files")
        return running

    def _confirm_exit(self, ask: bool) -> bool:
        running = self.active_jobs()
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

    def stop_work(self) -> None:
        """Stop new work before closing supervised rippers and ongoing filing jobs."""
        supporting.cancel_refresh()
        if self.ripper:
            self.ripper.stopping.set()
            self.ripper.auto = self.ripper.rip_once = False
            self.ripper.wake.set()
        for dev in list(rip_all.PROCS) + list(rip_all.PICKS):
            rip_all.cancel(dev)
        for job in list(self.review.JOBS.values()):
            if job.get("state") == "running":
                job["stop"] = True
        import processes
        processes.shutdown()
        deadline = time.monotonic() + 5
        for worker in list(self.review.THREADS.values()):
            if worker is not threading.current_thread() and worker.is_alive():
                worker.join(timeout=max(0, deadline - time.monotonic()))

    def quit_app(self, ask: bool = True) -> None:
        if not self._confirm_exit(ask):
            return
        if not self.exit_lock.acquire(blocking=False):
            return
        self.stop_work()
        if self.tray:
            self.tray.remove()
        if sys.platform.startswith("linux"):
            import linux_window
            linux_window.close()
        os._exit(0)

    def app_problem(self, url: str) -> str:
        """'' if Shelfrip is working, else what isn't (checked from the tray's own thread)."""
        try:
            with urllib.request.urlopen(url + "api/version", timeout=8) as r:
                r.read()
        except Exception:
            return "Its page has stopped answering."
        if self.ripper and time.time() - self.ripper.beat > 20 * 60:
            return "It has stopped checking the drives."
        return ""

    def restart_app(self, ask: bool = True, entry: Path | None = None) -> None:
        """Start a fresh Shelfrip (after a short pause, so this one has let go of its port) and quit."""
        import base64
        import subprocess
        if not self._confirm_exit(ask):
            return
        if sys.platform.startswith("linux") or sys.platform == "darwin":
            if not self.exit_lock.acquire(blocking=False):
                return
            self.stop_work()
            if self.tray:
                self.tray.remove()
            if sys.platform.startswith("linux"):
                import linux_window
                linux_window.close()
            # exec preserves the process ID and environment, closes non-inheritable
            # sockets and resets all worker threads. No helper can race the old server.
            command = [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, str(entry or self.entry)]
            args = [a for a in sys.argv[1:] if not a.startswith("--port=")]
            os.execv(sys.executable, command + args + [f"--port={self.review.PORT}"])
            return
        if getattr(sys, "frozen", False):
            exe, args = sys.executable, []
        else:
            pyw = Path(sys.executable).with_name("pythonw.exe")
            exe, args = str(pyw if pyw.exists() else sys.executable), [str(self.entry)]
        q = lambda x: "'" + str(x).replace("'", "''") + "'"
        ps = f"Start-Sleep -Seconds 4; Start-Process -FilePath {q(exe)}" + (f" -ArgumentList {','.join(q(a) for a in args)}" if args else "")
        if os.name == "nt":
            if not self.exit_lock.acquire(blocking=False):
                return
            self.stop_work()  # finish cleanup before starting the replacement's delay
            subprocess.Popen(["powershell", "-NoProfile", "-EncodedCommand", base64.b64encode(ps.encode("utf-16-le")).decode()],
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0),
                             close_fds=True)
            if self.tray:
                self.tray.remove()
            os._exit(0)
            return
        self.quit_app(ask=False)

    def start_tray(self, url: str, use_window: bool) -> None:
        """The notification-area icon and its menu (open, auto-rip on/off, show the log, quit)."""
        shown = {"console": False}

        def toggle_auto():
            self.ripper.auto = not self.ripper.auto
            rip_all.log("Auto-rip on: insert discs any time" if self.ripper.auto else "Auto-rip off")
            self.ripper.wake.set()

        def toggle_console():
            shown["console"] = not shown["console"]
            desktop.show_console(shown["console"])

        def tray_action(action):
            if (sys.platform.startswith("linux") or sys.platform == "darwin") and not self._confirm_exit(True):
                desktop.open_window(url, use_window)
                desktop.notify("Shelfrip is still working", "Use Restart or Quit on the page to confirm stopping active jobs.")
                return
            action()

        def menu():
            try:
                n = len(self.review.list_plans())
            except Exception:
                n = 0
            items = [(f"Not responding: {self.hung['why']}", None) if self.hung["why"] else (f"Shelfrip: {self.tray_status()}", None), None,
                     ("Open Shelfrip", lambda: desktop.open_window(url, use_window))]
            if n:
                items.append((f"Review {n} disc{'s' if n != 1 else ''}", lambda: desktop.open_window(url + "#review", use_window)))
            items.append(("Pause auto-rip" if self.ripper and self.ripper.auto else "Turn auto-rip on", toggle_auto))
            if console:
                items.append(("Hide log window" if shown["console"] else "Show log window", toggle_console))
            elif desktop.LOG_PATH.exists():
                items.append(("Open the log", lambda: desktop.open_file(desktop.LOG_PATH)))
            items += [None, ("Restart Shelfrip", lambda: tray_action(self.restart_app)),
                      ("Quit Shelfrip", lambda: tray_action(self.quit_app))]
            return items

        console = desktop.owns_console()
        tray = desktop.create_tray("Shelfrip", lambda: desktop.open_window(url, use_window), menu)
        self.tray = tray  # retain failure details for Settings; a missing tray doesn't stop the app
        if not tray.start():
            return
        if console:
            desktop.show_console(False)  # the tray icon is the way back in now

        def keep_tip_fresh():
            fails, warned = 0, False
            while True:
                time.sleep(10)
                problem = self.app_problem(url)  # is the page still answering, and the drive watcher still running?
                fails = fails + 1 if problem else 0
                self.hung["why"] = problem if fails >= 3 else ""
                try:
                    if self.hung["why"]:
                        tray.set_tip("Shelfrip isn't responding: right-click to restart it")
                        if not warned:
                            warned = True
                            tray.notify("Shelfrip isn't responding", f"{problem} Right-click the Shelfrip icon by the clock "
                                        "and choose Restart Shelfrip.")
                    else:
                        warned = False
                        tray.set_tip(f"Shelfrip: {self.tray_status()}")
                except Exception:
                    pass
        threading.Thread(target=keep_tip_fresh, daemon=True).start()
