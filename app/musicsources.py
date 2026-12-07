"""Extra places to look for new releases besides MusicBrainz: Deezer, Apple Music (iTunes), Discogs and TheAudioDB.

Deezer, iTunes and TheAudioDB need no account (TheAudioDB uses its free public key). Discogs needs a free personal
token (Settings → Music downloads) for searching; without one it is left out.
Each source has search(name) -> artists and albums(id) -> releases, as dicts:
    artist:  {id, name, note, url, fans}
    release: {id, title, type ('Album'|'Single'|'EP'), date 'YYYY-MM-DD' or 'YYYY', cover, url, secondary: [..]}
"""
import logging
import re
import time

import threading

import requests

from . import library

KEYS = {"discogs": "", "audiodb": "123"}   # set from the settings before each check

log = logging.getLogger("musicsources")
HEADERS = {"User-Agent": "ServerAssistant/1.0 (personal media library helper)"}


def _get(url: str, params: dict) -> dict:
    for attempt in range(3):
        r = requests.get(url, params=params, headers=HEADERS, timeout=25)
        if r.status_code in (429, 503):
            time.sleep(2 * (attempt + 1))
            continue
        r.raise_for_status()
        return r.json()
    r.raise_for_status()
    return {}


def _secondary(title: str) -> list[str]:
    """Guess MusicBrainz-style secondary types from the title, so the same skip list applies."""
    t = title.lower()
    out = []
    if re.search(r"\blive (at|in|from|on)\b|\(live|\[live|\blive\)$", t):
        out.append("Live")
    if re.search(r"remix|remixes|remixed", t):
        out.append("Remix")
    if re.search(r"\bdemos?\b", t):
        out.append("Demo")
    if re.search(r"greatest hits|best of|anthology|collection\b", t):
        out.append("Compilation")
    return out


# ---------------------------------------------------------------- Deezer
def _pick_by_overlap(cands: list, albums_of, known: set[str] | None, fans=lambda c: 0, strict: bool = False):
    """Several artists share this name: choose the one whose albums match what you own. None = cannot tell.
    strict (you told the app which artist it is): even a single match must share albums with that artist,
    so a same-name stranger on this site can't bring its releases back."""
    if len(cands) == 1 and not strict:
        return cands[0]
    best = None
    for c in cands[:4]:
        try:
            titles = albums_of(c)
        except Exception:
            continue
        hits = sum(1 for t in titles if library.is_owned(t, known or set()))
        key = (hits, fans(c))
        if best is None or key > best[0]:
            best = (key, c)
    return best[1] if best and best[0][0] > 0 else None


def deezer(name: str, known: set[str] | None = None, strict: bool = False) -> list[dict]:
    target = library.normalize(name)
    data = _get("https://api.deezer.com/search/artist", {"q": name, "limit": 10})
    cands = [a for a in data.get("data", []) if library.normalize(a.get("name", "")) == target]
    cache: dict = {}

    def albums_of(a):
        if a["id"] not in cache:
            cache[a["id"]] = _get(f"https://api.deezer.com/artist/{a['id']}/albums", {"limit": 100}).get("data", [])
        return [al["title"] for al in cache[a["id"]]]

    best = _pick_by_overlap(cands, albums_of, known, lambda a: a.get("nb_fan", 0), strict)
    if not best:
        return []
    out = []
    albums_of(best)
    for al in cache[best["id"]]:
        rtype = {"album": "Album", "single": "Single", "ep": "EP"}.get((al.get("record_type") or "").lower())
        if not rtype or not al.get("release_date"):
            continue
        out.append({"id": f"dz:{al['id']}", "title": al["title"], "type": rtype, "date": al["release_date"],
                    "cover": al.get("cover_medium") or al.get("cover") or "", "url": al.get("link") or "",
                    "secondary": _secondary(al["title"])})
    return out


# ---------------------------------------------------------------- iTunes / Apple Music
_SUFFIX = re.compile(r"\s+-\s+(Single|EP)\s*$", re.I)


def itunes(name: str, known: set[str] | None = None, strict: bool = False) -> list[dict]:
    target = library.normalize(name)
    data = _get("https://itunes.apple.com/search", {"term": name, "entity": "musicArtist", "limit": 10})
    cands = [a for a in data.get("results", []) if library.normalize(a.get("artistName", "")) == target]
    cache: dict = {}

    def lookup(a):
        if a["artistId"] not in cache:
            cache[a["artistId"]] = _get("https://itunes.apple.com/lookup", {"id": a["artistId"], "entity": "album", "limit": 200, "sort": "recent"}).get("results", [])
        return cache[a["artistId"]]

    def titles(a):
        return [_SUFFIX.sub("", r.get("collectionName", "")).strip() for r in lookup(a) if r.get("wrapperType") == "collection"]

    best = _pick_by_overlap(cands, titles, known, strict=strict)
    if not best:
        return []
    out = []
    for al in lookup(best):
        if al.get("wrapperType") != "collection":
            continue
        title = al.get("collectionName", "")
        m = _SUFFIX.search(title)
        rtype = {"single": "Single", "ep": "EP"}[m.group(1).lower()] if m else "Album"
        title = _SUFFIX.sub("", title).strip()
        date = (al.get("releaseDate") or "")[:10]
        if not title or not date:
            continue
        cover = (al.get("artworkUrl100") or "").replace("100x100", "300x300")
        out.append({"id": f"it:{al['collectionId']}", "title": title, "type": rtype, "date": date,
                    "cover": cover, "url": al.get("collectionViewUrl") or "", "secondary": _secondary(title)})
    return out


# ---------------------------------------------------------------- search / albums by id (for "Find" and pinned artists)
def deezer_search(name: str) -> list[dict]:
    data = _get("https://api.deezer.com/search/artist", {"q": name, "limit": 8})
    return [{"id": str(a["id"]), "name": a.get("name", ""), "note": f"{a.get('nb_fan', 0):,} fans on Deezer".replace(",", " "),
             "url": a.get("link", ""), "fans": a.get("nb_fan", 0), "picture": a.get("picture_medium") or ""} for a in data.get("data", [])]


def deezer_albums(aid: str) -> list[dict]:
    out = []
    for al in _get(f"https://api.deezer.com/artist/{aid}/albums", {"limit": 100}).get("data", []):
        rtype = {"album": "Album", "single": "Single", "ep": "EP"}.get((al.get("record_type") or "").lower())
        if rtype and al.get("release_date"):
            out.append({"id": f"dz:{al['id']}", "title": al["title"], "type": rtype, "date": al["release_date"],
                        "cover": al.get("cover_medium") or "", "url": al.get("link") or "", "secondary": _secondary(al["title"])})
    return out


def itunes_search(name: str) -> list[dict]:
    data = _get("https://itunes.apple.com/search", {"term": name, "entity": "musicArtist", "limit": 8})
    return [{"id": str(a["artistId"]), "name": a.get("artistName", ""), "note": a.get("primaryGenreName", ""),
             "url": a.get("artistLinkUrl", ""), "fans": 0} for a in data.get("results", [])]


def itunes_albums(aid: str) -> list[dict]:
    out = []
    for al in _get("https://itunes.apple.com/lookup", {"id": aid, "entity": "album", "limit": 200, "sort": "recent"}).get("results", []):
        if al.get("wrapperType") != "collection":
            continue
        title = al.get("collectionName", "")
        m = _SUFFIX.search(title)
        rtype = {"single": "Single", "ep": "EP"}[m.group(1).lower()] if m else "Album"
        title = _SUFFIX.sub("", title).strip()
        date = (al.get("releaseDate") or "")[:10]
        if title and date:
            out.append({"id": f"it:{al['collectionId']}", "title": title, "type": rtype, "date": date,
                        "cover": (al.get("artworkUrl100") or "").replace("100x100", "300x300"), "url": al.get("collectionViewUrl") or "",
                        "secondary": _secondary(title)})
    return out


# ---------------------------------------------------------------- Discogs (huge, community-built; strong on older and regional music)
_dg_lock, _dg_last = threading.Lock(), [0.0]


def _discogs(path: str, params: dict) -> dict:
    """Discogs allows 25 requests a minute without a token, 60 with one: keep about one a second."""
    with _dg_lock:
        wait = 1.1 - (time.time() - _dg_last[0])
        if wait > 0:
            time.sleep(wait)
        _dg_last[0] = time.time()
    h = dict(HEADERS)
    if KEYS.get("discogs"):
        h["Authorization"] = f"Discogs token={KEYS['discogs']}"
    for attempt in range(3):
        r = requests.get("https://api.discogs.com" + path, params=params, headers=h, timeout=25)
        if r.status_code == 429:
            time.sleep(10 * (attempt + 1))
            continue
        r.raise_for_status()
        return r.json()
    return {}


def discogs_search(name: str) -> list[dict]:
    if not KEYS.get("discogs"):
        return []           # Discogs only allows searching with a token
    data = _discogs("/database/search", {"q": name, "type": "artist", "per_page": 8})
    return [{"id": str(a["id"]), "name": re.sub(r"\s\(\d+\)$", "", a.get("title", "")), "note": "Discogs",
             "url": "https://www.discogs.com" + (a.get("uri") or f"/artist/{a['id']}"), "fans": 0,
             "picture": "" if "spacer.gif" in (a.get("thumb") or "") else (a.get("thumb") or "")} for a in data.get("results", [])]


def discogs_albums(aid: str) -> list[dict]:
    out = []
    data = _discogs(f"/artists/{aid}/releases", {"sort": "year", "sort_order": "desc", "per_page": 100})
    for r in data.get("releases", []):
        if (r.get("role") or "Main") != "Main" or not r.get("year"):
            continue
        fmt = (r.get("format") or "").lower()
        rtype = "Single" if "single" in fmt else "EP" if re.search(r"\bep\b", fmt) else "Album"
        kind = r.get("type") or "release"
        out.append({"id": f"dg:{kind}:{r['id']}", "title": r.get("title", ""), "type": rtype, "date": str(r["year"]),
                    "cover": r.get("thumb") or "", "url": f"https://www.discogs.com/{kind}/{r['id']}", "secondary": _secondary(r.get("title", ""))})
    return out


# ---------------------------------------------------------------- TheAudioDB (community database, free public key)
def _audiodb(path: str, params: dict) -> dict:
    time.sleep(2.1)    # the free key allows 30 requests a minute
    return _get(f"https://www.theaudiodb.com/api/v1/json/{KEYS.get('audiodb') or '123'}/{path}", params) or {}


def audiodb_search(name: str) -> list[dict]:
    data = _audiodb("search.php", {"s": name})
    return [{"id": str(a["idArtist"]), "name": a.get("strArtist", ""),
             "note": " · ".join(x for x in (a.get("strCountry") or "", f"since {a['intFormedYear']}" if a.get("intFormedYear") else "") if x),
             "url": f"https://www.theaudiodb.com/artist/{a['idArtist']}", "fans": 0,
             "picture": (a.get("strArtistThumb") + "/preview") if a.get("strArtistThumb") else ""} for a in (data.get("artists") or [])]


def audiodb_albums(aid: str) -> list[dict]:
    out = []
    for al in (_audiodb("album.php", {"i": aid}).get("album") or []):
        year = str(al.get("intYearReleased") or "")
        if not year.isdigit() or year == "0":
            continue
        fmt = (al.get("strReleaseFormat") or "Album").lower()
        rtype = "Single" if "single" in fmt else "EP" if fmt == "ep" else "Album"
        out.append({"id": f"adb:{al['idAlbum']}", "title": al.get("strAlbum", ""), "type": rtype, "date": year,
                    "cover": al.get("strAlbumThumb") or "", "url": f"https://www.theaudiodb.com/album/{al['idAlbum']}",
                    "secondary": _secondary(al.get("strAlbum", ""))})
    return out


def by_name(search, albums):
    """A release finder for a source: the artist with exactly this name (several: the one sharing albums with yours)."""
    def run(name: str, known: set[str] | None = None, strict: bool = False) -> list[dict]:
        target = library.normalize(name)
        cands = [a for a in search(name) if library.normalize(a["name"]) == target]
        cache: dict = {}

        def titles(a):
            if a["id"] not in cache:
                cache[a["id"]] = albums(a["id"])
            return [r["title"] for r in cache[a["id"]]]
        best = _pick_by_overlap(cands, titles, known, lambda a: a.get("fans", 0), strict)
        if not best:
            return []
        titles(best)
        return cache[best["id"]]
    return run


SOURCES = {"deezer": deezer, "itunes": itunes, "discogs": by_name(discogs_search, discogs_albums), "audiodb": by_name(audiodb_search, audiodb_albums)}
SEARCH = {"deezer": (deezer_search, deezer_albums, "Deezer"), "itunes": (itunes_search, itunes_albums, "Apple Music"),
          "discogs": (discogs_search, discogs_albums, "Discogs"), "audiodb": (audiodb_search, audiodb_albums, "TheAudioDB")}
