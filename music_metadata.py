"""MusicBrainz release lookup, ranking and application to album plans."""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request

import paths

UA = paths.USER_AGENT
VARIOUS = "89ad4ac3-39f7-470e-963a-56509c546377"

def _get(url: str, binary: bool = False, timeout: int = 30):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read()
        return (data, r.headers.get("Content-Type", "")) if binary else json.loads(data.decode("utf-8"))


_LAST_MB = [0.0]


def musicbrainz(did: str, toc: str) -> list[dict]:
    """Releases holding this disc. Falls back to a fuzzy match on the track layout."""
    wait = 1.1 - (time.time() - _LAST_MB[0])  # MusicBrainz allows one request a second
    if wait > 0:
        time.sleep(wait)
    _LAST_MB[0] = time.time()
    q = urllib.parse.urlencode({"toc": toc, "inc": "artist-credits labels recordings release-groups",
                                "fmt": "json", "cdstubs": "no"})
    try:
        data = _get(f"https://musicbrainz.org/ws/2/discid/{urllib.parse.quote(did)}?{q}")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return []
        raise
    return data.get("releases") or []


def credit(ac: list[dict] | None) -> str:
    return "".join((c.get("name") or (c.get("artist") or {}).get("name") or "") + (c.get("joinphrase") or "")
                   for c in ac or []).strip()


def _medium(rel: dict, did: str, n_tracks: int) -> tuple[dict | None, bool]:
    media = rel.get("media") or []
    for m in media:
        if any(d.get("id") == did for d in m.get("discs") or []):
            return m, True
    for m in media:
        if len(m.get("tracks") or []) == n_tracks and "cd" in (m.get("format") or "cd").lower():
            return m, False
    return None, False


def release_choices(releases: list[dict], did: str, n_tracks: int, cfg: dict) -> list[dict]:
    """Every usable release, most likely first. Each: {id, label, score, exact, medium position}."""
    pref = [c.strip().upper() for c in str(cfg.get("music_countries") or "US,XW,CA").split(",") if c.strip()]
    out = []
    for rel in releases:
        med, exact = _medium(rel, did, n_tracks)
        if not med:
            continue
        country = (rel.get("country") or "").upper()
        score = (100 if exact else 0) + (3 if (rel.get("status") or "Official") == "Official" else 0)
        if country in pref:
            score += 5 + (len(pref) - pref.index(country))
        if (med.get("format") or "").lower() == "cd":
            score += 2
        date = rel.get("date") or "9999"
        n_media = len(rel.get("media") or [])
        bits = [x for x in (date[:4] if date != "9999" else "", country,
                            f"CD {med.get('position')} of {n_media}" if n_media > 1 else "",
                            ", ".join(f"{(li.get('label') or {}).get('name', '')} {li.get('catalog-number') or ''}".strip()
                                      for li in rel.get("label-info") or [] if li.get("label")),
                            rel.get("disambiguation") or "") if x]
        out.append({"id": rel["id"], "score": score, "exact": exact, "date": date,
                    "label": f"{rel.get('title')} by {credit(rel.get('artist-credit'))}" + (f" ({'; '.join(bits)})" if bits else "")})
    out.sort(key=lambda c: (-c["score"], c["date"]))
    return out


def apply_release(plan: dict, rel: dict, did: str) -> None:
    """Fill album, artist and track names on a plan from one MusicBrainz release."""
    med, _ = _medium(rel, did, len(plan["items"]))
    rg = rel.get("release-group") or {}
    va = any((c.get("artist") or {}).get("id") == VARIOUS for c in rel.get("artist-credit") or [])
    year = (rg.get("first-release-date") or rel.get("date") or "")[:4]
    plan.update(release=rel["id"], album=rel.get("title") or "", album_artist="Various Artists" if va else credit(rel.get("artist-credit")),
                compilation=va, year=year, disc=int((med or {}).get("position") or 1),
                discs=len(rel.get("media") or []) or 1, title=rel.get("title") or "")
    li = next((x for x in rel.get("label-info") or [] if x.get("label")), {})
    plan["mb"] = {"albumid": rel["id"], "releasegroupid": rg.get("id", ""), "date": rel.get("date", ""),
                  "country": rel.get("country", ""), "barcode": rel.get("barcode") or "",
                  "label": (li.get("label") or {}).get("name", ""), "catalognumber": li.get("catalog-number") or "",
                  "albumartistids": [(c.get("artist") or {}).get("id", "") for c in rel.get("artist-credit") or []],
                  "media": (med or {}).get("format", ""), "status": rel.get("status") or "",
                  "type": rg.get("primary-type") or ""}
    tracks = (med or {}).get("tracks") or []
    for it, t in zip(plan["items"], tracks):
        rec = t.get("recording") or {}
        it.update(title=t.get("title") or rec.get("title") or it["title"],
                  artist=credit(t.get("artist-credit") or rec.get("artist-credit")) or plan["album_artist"],
                  track_id=t.get("id", ""), recording_id=rec.get("id", ""),
                  artist_ids=[(c.get("artist") or {}).get("id", "") for c in t.get("artist-credit") or rec.get("artist-credit") or []])
