"""Installation and library-folder readiness checks."""
from __future__ import annotations

import os
import sys

import health
import identify
import rip_all


def rip_folder_in_library(rip: str, cfg: dict) -> str:
    """The library folder the rip folder sits in (Plex would scan the raw rips), else ''."""
    def norm(x: str) -> str:
        return os.path.normcase(os.path.abspath(str(x).rstrip("\\/"))) if str(x or "").strip() else ""
    r = norm(rip)
    lib = str(cfg.get("plex_library_root") or "").strip()
    places = [lib] + [str(cfg.get(k) or "") for k in ("movies_folder", "tv_folder") if identify.is_full_path(str(cfg.get(k) or ""))]
    places += [x["path"] for x in identify.extra_libraries(cfg)]  # "Use multiple libraries"
    for place in places:
        q = norm(place)
        if q and r and (r == q or r.startswith(q.rstrip("\\/") + os.sep)):
            return place
    return ""


def setup_check(cfg: dict) -> list[dict]:
    """What the app needs, whether it's there, and where to get it if not."""
    import split
    out = []
    for key, name, what in (("output_root", "Rip folder", "where discs are ripped to before review"),
                            ("plex_library_root", "Media library folder", "the folder holding your Movies and TV Shows folders")):
        p = str(cfg.get(key) or "").strip()
        ok = bool(p) and (os.path.isdir(p) or (key == "output_root" and os.path.isdir(os.path.dirname(p.rstrip("\\/")) or "")))
        row = {"name": name, "ok": ok, "required": True, "link": "",
               "detail": p if ok else (f"{p} doesn't exist (or isn't connected)" if p else f"not chosen yet: {what}")}
        if key == "output_root" and p:
            inside = rip_folder_in_library(p, cfg)
            if inside:
                row["warn"] = (f"This is inside your media library ({inside}), so Plex will pick up the raw rips "
                               f"as extra movies. Choose a folder outside it, for example "
                               f"{os.path.splitdrive(p)[0] or 'D:'}\\Ripped.")
        out.append(row)
    mk = rip_all.find_makemkv(cfg)
    row = {"name": "MakeMKV", "ok": bool(mk), "detail": mk or "not installed: needed to rip discs",
           "link": "" if mk else rip_all.MAKEMKV_URL, "required": True}
    if mk and os.name == "nt":
        chk = health.makemkv_check(mk)  # is its key still good?
        if chk and chk.get("ok") is False:
            row.update(ok=False, detail=chk["detail"], link=chk.get("link", ""))
    out.append(row)
    mm = split.tool(cfg, "mkvmerge")
    bundled = bool(mm) and str(split.BUNDLED).lower() in mm.lower()
    out.append({"name": "MKVToolNix", "ok": bool(mm),
                "detail": (("bundled copy: " if bundled else "") + os.path.dirname(mm)) if mm else
                          f"not found: needed to split episodes. Install it, or put the portable version in {split.BUNDLED}",
                "link": "" if mm else split.MKVTOOLNIX_URL, "required": False})
    key, shared = identify.own_tmdb_key(cfg), identify.shared_tmdb_url(cfg)
    row = {"name": "TMDB key", "ok": bool(key or shared), "shared": bool(shared and not key),
           "detail": "set" if key else "using Shelfrip's shared key" if shared else
                     "not set: needed to name movies and episodes (add it in Settings)",
           "link": "" if key or shared else "https://www.themoviedb.org/settings/api", "required": True}
    if row["ok"]:
        chk = health.tmdb_check(key, wait=8, base="" if key else shared)  # does it actually work?
        if chk and chk.get("ok") is False:
            row.update(ok=False, detail=chk["detail"], link="https://www.themoviedb.org/settings/api")
        elif chk:
            row["detail"] = chk["detail"]
    out.append(row)
    import music
    cy = music.find_cyanrip(cfg)
    out.append({"name": "cyanrip (music CDs)", "ok": bool(cy),
                "detail": cy or "not found: install cyanrip and add it to PATH, or set its location in Settings.",
                "link": "" if cy else music.CYANRIP_URL, "required": False})
    mr = music.music_root(cfg)
    out.append({"name": "Music library folder", "ok": mr.is_dir(),
                "detail": str(mr) if mr.is_dir() else f"{mr} doesn't exist yet: it's created when you file your first CD. "
                          "Then add it to Plex as a Music library.",
                "link": "" if mr.is_dir() else "https://support.plex.tv/articles/200288926-creating-libraries/", "required": False})
    import subcheck  # shown even with the subtitle check off, so its Settings box gets a found / not found mark
    tess = subcheck.tesseract(cfg)
    out.append({"name": "Tesseract OCR (subtitle check)", "ok": bool(tess),
                "detail": tess or ("not found: needed to read Blu-ray and DVD picture subtitles for the subtitle check. " +
                          ("Install it with: winget install UB-Mannheim.TesseractOCR" if os.name == "nt" else
                           "Install Tesseract for macOS and put it on PATH." if sys.platform == "darwin" else
                           "Install your distribution's tesseract package.")),
                "link": "" if tess else subcheck.TESSERACT_URL, "required": False})
    if cfg.get("subtitle_check"):
        if cfg.get("reference_subtitles"):
            import refsubs
            why = refsubs.OpenSubtitles(cfg, resolve_password=False).ready()
            out.append({"name": "OpenSubtitles.com", "ok": not why, "detail": why or "credentials saved",
                        "link": "https://www.opensubtitles.com/en/users/sign_up" if why else "", "required": False})
    plex = bool(cfg.get("plex_url")) and bool(cfg.get("plex_token")) and "paste" not in str(cfg.get("plex_token")).lower()
    out.append({"name": "Plex check", "ok": plex, "detail": "on" if plex else "off (optional: add the Plex address and token in Settings)",
                "link": "" if plex else "https://support.plex.tv/articles/204059436-finding-an-authentication-token-x-plex-token/",
                "required": False})
    return out
