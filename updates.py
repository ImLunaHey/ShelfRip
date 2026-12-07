"""Release discovery and installation."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import threading
import urllib.request

import paths


def _ver(v: str) -> tuple:
    return tuple(int(x) for x in __import__("re").findall(r"\d+", v)[:3])


def installed_copy() -> bool:
    """Is this the installed Shelfrip (not the portable zip or the scripts)? Only then can it update itself."""
    if sys.platform.startswith("linux"):
        import linux_install
        return linux_install.installed(paths.APP_DIR)
    return bool(getattr(sys, "frozen", False)) and (Path(sys.executable).parent / "unins000.exe").exists()


def check_update(cfg: dict, state: dict) -> None:
    """Ask GitHub once, at start, whether there's a newer release. Never blocks or fails loudly."""
    if not paths.UPDATE_REPO or not cfg.get("check_updates", True):
        return
    try:
        req = urllib.request.Request(f"https://api.github.com/repos/{paths.UPDATE_REPO}/releases/latest",
                                     headers={"User-Agent": paths.USER_AGENT, "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=15) as r:
            rel = json.loads(r.read().decode("utf-8"))
        tag = str(rel.get("tag_name") or "")
        if tag and _ver(tag) > _ver(paths.APP_VERSION):
            state.update(latest=tag.lstrip("v"), url=rel.get("html_url") or "")
            import re as _re
            # downloads must come from this same repo, whatever its owner is called now (repos can move)
            home = str(rel.get("html_url") or "").split("/releases/")[0].lower()
            for a in rel.get("assets") or []:
                url = str(a.get("browser_download_url") or "")
                if sys.platform.startswith("linux"):
                    import linux_update
                    if linux_update.release_asset(a, tag.lstrip("v"), paths.UPDATE_REPO):
                        state.update(installer=url, size=int(a.get("size") or 0), digest=a["digest"],
                                      can_install=installed_copy())
                    continue
                if os.name == "nt" and _re.search(r"setup.*\.exe$", str(a.get("name") or ""), _re.I) and home.startswith("https://github.com/") and \
                        url.lower().startswith(home + "/releases/download/"):
                    state.update(installer=url, size=int(a.get("size") or 0), can_install=installed_copy())
    except Exception:
        pass


def install_update(state: dict, *, review, lifecycle) -> None:
    """Download the new installer and run it. It closes Shelfrip, updates it and starts it again."""
    import tempfile
    url, size = state.get("installer"), state.get("size") or 0
    state.update(step="downloading", got=0)
    try:
        if sys.platform.startswith("linux"):
            import linux_update
            with review.LOCK:
                review.UPDATING = True
            def ensure_idle():
                if lifecycle.active_jobs():
                    raise ValueError("Work started before the update. Try again after it finishes.")
            ensure_idle()
            entry = linux_update.install(state, paths.UPDATE_REPO, lambda n: state.update(got=n), ensure_idle)
            state["step"] = "installing"
            lifecycle.restart_app(ask=False, entry=entry)
            return
        dst = Path(tempfile.gettempdir()) / f"Shelfrip Setup {state.get('latest')}.exe"
        req = urllib.request.Request(url, headers={"User-Agent": paths.USER_AGENT})
        with urllib.request.urlopen(req, timeout=60) as r, open(dst, "wb") as f:
            while True:
                buf = r.read(1 << 20)
                if not buf:
                    break
                f.write(buf)
                state["got"] = state.get("got", 0) + len(buf)
        if size and dst.stat().st_size != size:
            raise OSError("the download was incomplete")
        state["step"] = "installing"
        import subprocess
        subprocess.Popen([str(dst), "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CLOSEAPPLICATIONS"],
                         close_fds=True, creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
        threading.Timer(2.0, lambda: lifecycle.quit_app(ask=False)).start()
    except Exception as exc:
        state.update(step="error", error=f"Couldn't update: {exc}. Download it from the link instead.")
    finally:
        review.UPDATING = False
