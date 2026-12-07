"""Library completeness, duplicate formats and media-server audit reports."""
from __future__ import annotations

import time

import identify
import naming


def report_media_server(cfg: dict) -> dict:
    """Only query an integration that belongs to the selected media server."""
    if naming.server(cfg) != "plex":
        return {"unsupported": True, "server_name": naming.server_name(cfg)}
    import plex
    try:
        return plex.audit(cfg)
    except Exception as exc:
        return {"error": str(exc)}


class LibraryReport:
    """Mutable report snapshot shared with the HTTP adapter."""

    def __init__(self):
        self.state = {"state": "none"}

    def build(self, *, library, cfg: dict, tmdb) -> None:
        """Episode gaps, titles owned in several formats, and what Plex hasn't matched right."""
        import re as _re
        self.state.clear()
        self.state.update(state="running", step="Reading the library folders")
        try:
            lib = library(refresh=True)
            rank = lambda f: identify.quality_rank(f, cfg)
            # --- movies in more than one format
            movies: dict[str, list[dict]] = {}
            for m in lib["movies"]:
                key = f"tmdb-{m['id']}" if m["id_src"] == "tmdb" else f"{m['norm']}|{m['year']}"
                movies.setdefault(key, []).append(m)
            dup_movies = [{"title": v[0]["title"], "year": v[0]["year"],
                           "formats": sorted({x["format_folder"] for x in v}, key=rank, reverse=True)}
                          for v in movies.values() if len({x["format_folder"] for x in v}) > 1]
            # --- shows: episodes per season, across format folders
            shows: dict[str, dict] = {}
            for sh in lib["shows"]:
                key = f"tmdb-{sh['id']}" if sh["id_src"] == "tmdb" else sh["norm"]
                e = shows.setdefault(key, {"title": sh["title"], "year": sh["year"], "id": sh["id"] if sh["id_src"] == "tmdb" else "",
                                           "eps": {}, "formats": set()})
                e["formats"].add(sh["format_folder"])
                try:
                    files = [f for f in sh["folder"].rglob("*") if f.suffix.lower() in identify.VIDEO_EXT]
                except OSError:
                    files = []
                for f in files:
                    m = _re.search(r"s(\d{1,2})e(\d{1,3})(?:-e(\d{1,3}))?", f.name, _re.I)
                    if not m:
                        continue
                    s_, a = int(m.group(1)), int(m.group(2))
                    for ep in range(a, int(m.group(3) or a) + 1):
                        e["eps"].setdefault(s_, {}).setdefault(ep, set()).add(sh["format_folder"])
            self.state["step"] = "Checking episode counts on TMDB"
            tv_rows = []
            for n, e in enumerate(sorted(shows.values(), key=lambda x: x["title"].lower()), 1):
                self.state["step"] = f"Checking episode counts on TMDB ({n} of {len(shows)})"
                counts = {}
                if tmdb and e["id"]:
                    try:
                        for se in tmdb.tv(int(e["id"])).get("seasons") or []:
                            counts[se["season_number"]] = se.get("episode_count") or 0
                    except Exception:
                        pass
                seasons = []
                for s_ in sorted(set(e["eps"]) | {k for k in counts if k > 0}):
                    have = e["eps"].get(s_, {})
                    nums = sorted(have)
                    missing = [x for x in range(nums[0], nums[-1] + 1) if x not in have] if nums else []
                    total = counts.get(s_)
                    if total and nums and nums[0] == 1 and nums[-1] < total:   # numbered 1..N in TMDB
                        missing += list(range(nums[-1] + 1, total + 1))
                    elif total and not nums:
                        missing = None   # whole season missing
                    if s_ == 0:
                        missing = []  # specials are rarely all on disc; don't list gaps
                    multi = sorted(x for x, f in have.items() if len(f) > 1)
                    if s_ == 0 and not nums:
                        continue
                    if missing or missing is None or multi:
                        seasons.append({"season": s_, "have": len(nums), "total": total, "missing": missing, "multi": multi})
                if seasons or len(e["formats"]) > 1:
                    tv_rows.append({"title": e["title"], "year": e["year"], "formats": sorted(e["formats"], key=rank, reverse=True),
                                    "seasons": seasons})
            self.state["step"] = "Checking the media-server integration"
            audit = report_media_server(cfg)
            self.state.update(state="done", built=time.strftime("%Y-%m-%d %H:%M"), dup_movies=dup_movies, tv=tv_rows,
                          plex=audit, counts={"movies": len(movies), "shows": len(shows)})
        except Exception as exc:
            self.state.update(state="error", error=str(exc))
