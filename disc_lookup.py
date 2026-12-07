"""Pre-rip disc identification and library ownership checks."""
from __future__ import annotations

import re

import identify


def disc_kind(root: str) -> str:
    """'dvd', 'bluray' or '4k' from the disc's folders (UHD discs use index.bdmv version 0300)."""
    import discdb
    try:
        bdmv = discdb.disc_directory(root, "BDMV")
        if bdmv:
            idx = next((p for p in bdmv.iterdir() if p.name.lower() == "index.bdmv"), None)
            if idx and idx.is_file():
                with idx.open("rb") as f:
                    return "4k" if f.read(8) == b"INDX0300" else "bluray"
        if discdb.disc_directory(root, "VIDEO_TS"):
            return "dvd"
    except OSError:
        pass
    return ""


def identify_disc(dev: str, label: str, cfg: dict) -> dict | None:
    """What a disc is, before ripping it: from your catalog or TheDiscDB (by fingerprint), else
    from a label you've filed before. {kind, title, year, tmdb_id, episodes: [(season, ep)], how}"""
    import catalog
    import discdb
    root = discdb.mounted_root(dev)
    fp = discdb.fingerprint(root) if root else None
    h = (fp or {}).get("content_hash")
    hashes = list(dict.fromkeys(filter(None, (h, (fp or {}).get("legacy_hash")))))
    if hashes and catalog.DB_PATH.exists():
        con = catalog.connect()
        try:
            row = None
            for candidate in hashes:
                row = con.execute("SELECT * FROM discs WHERE content_hash = ? ORDER BY filed_at DESC LIMIT 1", (candidate,)).fetchone()
                if row is not None:
                    break
            if row:
                eps = [(r["season"], e) for r in con.execute(
                    "SELECT * FROM titles WHERE disc_id = ? AND kept = 1 AND role = 'episode'", (row["id"],))
                    for e in range(r["episode"], (r["episode_last"] or r["episode"]) + 1) if r["episode"] is not None]
                return {"kind": row["kind"], "title": row["title"], "year": row["year"], "tmdb_id": row["tmdb_id"],
                        "episodes": eps, "how": "your catalog"}
        finally:
            con.close()
    if h and cfg.get("use_thediscdb", True):
        try:
            for item in discdb._query(discdb.Q_HASH, {"h": h}, f"tdbhash:{h}"):
                for rel in item.get("releases") or []:
                    for d in rel.get("discs") or []:
                        if (d.get("contentHash") or "").upper() != h:
                            continue
                        kind = "tv" if (item.get("type") or "").lower() in ("series", "tv", "show") else "movie"
                        eps = [(int(t["season"]), int(t["episode"])) for t in d.get("titles") or []
                               if (t.get("itemType") or "").lower() == "episode"
                               and str(t.get("season")).isdigit() and str(t.get("episode")).isdigit()]
                        return {"kind": kind, "title": item.get("title"), "year": str(item.get("year") or ""),
                                "tmdb_id": str((item.get("externalids") or {}).get("tmdb") or ""),
                                "episodes": eps, "how": "TheDiscDB",
                                **identify.database_disc_number(d.get("name") or "")}
        except Exception:
            pass
    prev = discdb.learned(label)
    if prev and prev.get("kind") == "movie" and prev.get("tmdb_id"):
        return {"kind": "movie", "title": prev.get("title"), "year": str(prev.get("year") or ""),
                "tmdb_id": str(prev["tmdb_id"]), "episodes": [], "how": "a label you've filed before"}
    return None


def label_guess(label: str, tmdb, titles: list[dict] | None = None) -> dict | None:
    """Best TMDB guess from a disc label alone, just for the drive card's box art before the rip
    ('GAME_OF_THRONES_S2_D1' -> Game of Thrones, season 2). Never used to skip or name anything."""
    if not tmdb or not label:
        return None
    info = identify.parse_label(label)
    query = info.get("query") or ""
    m = re.search(r"\s((?:19|20)\d\d)$", query)  # 'Ghostbusters 2016': search the name, prefer that year
    year = m.group(1) if m else ""
    if m and len(query[:m.start()].strip()) >= 3:
        query = query[:m.start()].strip()
    if len(query) < 3:
        return None
    evidence = identify.episode_evidence(titles or [])
    order = ("tv", "movie") if info.get("season") or info.get("episodes") or evidence else ("movie", "tv")
    for kind in order:
        found = tmdb.search(kind, query)[:5]
        dated = lambda r: (r.get("release_date") if kind == "movie" else r.get("first_air_date")) or ""
        found = [r for r in found if year and dated(r).startswith(year)][:1] or found[:1]
        for r in found:
            title = r.get("title") if kind == "movie" else r.get("name")
            if not title or not r.get("id"):
                continue
            return {"kind": kind, "title": title, "tmdb_id": str(r["id"]),
                    "year": identify.year_of(r.get("release_date") if kind == "movie" else r.get("first_air_date")),
                    "season": (info.get("season") or 1) if kind == "tv" else None,
                    "provisional": True,
                    "how": (evidence + " (a guess until reviewed)") if evidence else "its disc label (a guess until it's named)"}
    return None


def in_plex_already(dev: str, label: str, cfg: dict, ident: dict | None = None, *, library) -> str:
    """A sentence saying Plex already has this disc in the same or better quality, else ''."""
    import discdb
    root = discdb.mounted_root(dev)
    kind = disc_kind(root) if root else ""
    ident = ident if ident is not None else identify_disc(dev, label, cfg)
    if not ident or not kind:
        return ""
    full = {**identify.DEFAULTS, **cfg}
    fmt = (full["tv_format_folders"] if ident["kind"] == "tv" else full["movie_format_folders"]).get(kind, "")
    plan = {"kind": ident["kind"], "title": ident["title"], "year": ident["year"], "tmdb_id": ident["tmdb_id"],
            "format": fmt, "items": []}
    if ident["kind"] == "tv":
        if not ident["episodes"]:
            return ""
        plan["items"] = [{"source": f"{s}x{e}", "role": "episode", "season": s, "episodes": [e]}
                         for s, e in ident["episodes"]]
    else:
        plan["items"] = [{"source": "main", "role": "main", "name": ""}]
    mine = identify.quality_rank(fmt, full)
    root = identify.default_library(full, kind)  # the library a disc like this is filed into
    copies = identify.library_copies(plan, library(root=root or None), full)
    have = [max(c, key=lambda h: h["rank"]) for c in copies.values()]
    if not mine or len(copies) < len(plan["items"]) or any(h["rank"] < mine for h in have):
        return ""
    best = max(have, key=lambda h: h["rank"])
    what = f"{ident['title']}" + (f" ({ident['year']})" if ident.get("year") else "")
    if ident["kind"] == "tv":
        eps = sorted(ident["episodes"])
        what += f" s{eps[0][0]:02d}e{eps[0][1]:02d}-e{eps[-1][1]:02d}"
    return (f"Plex already has {what} as {best['format']}"
            f"{' (better quality)' if best['rank'] > mine else ''}, so it wasn't ripped "
            f"(recognised from {ident['how']}).")
