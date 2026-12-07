"""Progress snapshots from rip folders, filed records and free disk space."""
from __future__ import annotations

import json
import time

import identify
import rip_all


class ProgressService:
    """Per-application caches for filed totals and active rip rates."""

    def __init__(self):
        self.stats = {"t": 0.0, "filed": {}}
        self.rates = {}

    def job_stats(self, cfg: dict, waiting: int, ripping: int) -> dict:
        """Progress through the whole job, free space, and discs that had read errors."""
        import shutil
        from pathlib import Path
        root = Path(cfg["output_root"])
        if time.time() - self.stats["t"] > 60:  # reading every filed plan is cheap, but not every 2 seconds
            filed = {"discs": 0, "movies": 0, "tv": 0, "music": 0, "hours": 0.0, "today": 0}
            today = time.strftime("%Y-%m-%d")
            for pj in (root / "_Filed").glob("*/plan.json"):
                try:
                    plan = json.loads(pj.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if plan.get("status") != "filed":
                    continue
                filed["discs"] += 1
                kind = {"movie": "movies", "tv": "tv", "music": "music"}.get(plan.get("kind"), "movies")
                filed[kind] += 1
                filed["hours"] += sum(float(it.get("duration_seconds") or 0) for it in plan.get("items", [])
                                      if it.get("action") == "move") / 3600
                filed["today"] += str(plan.get("filed_at", "")).startswith(today)
            filed["hours"] = round(filed["hours"], 1)
            self.stats.update(t=time.time(), filed=filed)
        space = []
        others = [(x["name"], x["path"], 100.0) for x in identify.extra_libraries({**identify.DEFAULTS, **cfg})]
        for name, path, need in (("Rip folder", cfg["output_root"], float(cfg.get("min_free_gb_rips") or 60)),
                                 ("Library", cfg["plex_library_root"], 100.0), *others):
            try:
                du = shutil.disk_usage(path)
                space.append({"name": name, "path": path, "free_gb": round(du.free / 1e9), "total_gb": round(du.total / 1e9),
                              "low": du.free / 1e9 < need})
            except OSError:
                space.append({"name": name, "path": path, "free_gb": None, "total_gb": None, "low": False})
        try:
            damaged = json.loads((root / rip_all.DAMAGED).read_text(encoding="utf-8"))[-20:][::-1]
        except Exception:
            damaged = []
        return {**self.stats["filed"], "total": int(cfg.get("job_total_discs") or 0), "waiting": waiting,
                "ripping": ripping, "space": space, "damaged": damaged}

    def rips_in_progress(self, root) -> list[dict]:
        """Every rip being written right now, from this app or any other Rip window.

        Progress = bytes written so far / the sizes MakeMKV listed for the titles it's ripping."""
        import re as _re
        out, now = [], time.time()
        try:
            folders = [d for d in root.iterdir() if d.is_dir() and not d.name.startswith("_")
                       and not (d / "disc_info.json").exists() and (d / "makemkv_info.txt").exists()]
        except OSError:
            return out
        for d in folders:
            try:
                files = [f for f in d.iterdir() if f.suffix.lower() == ".mkv"]
                done = sum(f.stat().st_size for f in files)
                newest = max([f.stat().st_mtime for f in files] + [(d / "makemkv_info.txt").stat().st_mtime])
                if now - newest > 600:  # nothing written for 10 min: not running (cancelled or crashed)
                    continue
                info = (d / "makemkv_info.txt").read_text(encoding="utf-8", errors="replace")
                total = sum(int(m) for m in _re.findall(r'^TINFO:\d+,11,0,"(\d+)"', info, _re.M))
                n_titles = len(_re.findall(r'^TINFO:\d+,27,0,', info, _re.M))
            except (OSError, ValueError):
                continue
            prev = self.rates.get(d.name)
            rate = prev[2] if prev else 0.0
            if prev and now - prev[0] >= 5:
                inst = (done - prev[1]) / (now - prev[0])
                rate = inst if not prev[2] else 0.7 * prev[2] + 0.3 * inst
                self.rates[d.name] = (now, done, rate)
            elif not prev:
                self.rates[d.name] = (now, done, 0.0)
            pct = min(99, int(100 * done / total)) if total else 0
            eta = int((total - done) / rate) if rate > 0 and total > done else None
            out.append({"folder": d.name, "label": d.name.rsplit("__", 1)[0], "pct": pct, "done": done,
                        "total": total, "titles_done": len(files), "titles": n_titles,
                        "mb_s": round(rate / 1e6, 1) if rate else 0, "eta_s": eta})
        return out


def dismiss_damaged(label: str, cfg: dict) -> None:
    from pathlib import Path
    p = Path(cfg["output_root"]) / rip_all.DAMAGED
    try:
        rows = json.loads(p.read_text(encoding="utf-8"))
        p.write_text(json.dumps([r for r in rows if r.get("label") != label], indent=2), encoding="utf-8")
    except Exception:
        pass
