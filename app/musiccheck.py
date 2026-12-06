"""Your music library, checked once a month on the server (Plex for what you have, Deezer for what exists):

* incomplete albums: Plex has fewer tracks than even the shortest official edition of the album (MusicBrainz lists
  every edition: the original CD, remasters with bonus tracks, deluxe sets...; only the shortest one counts, so a
  bonus-track reissue never makes your original CD look incomplete);
* albums that show without a cover in Plex, with covers to pick from (saved as cover.jpg in the album folder and given to Plex);
* artists like yours: the artists Deezer and Last.fm (with a free key) relate to the ones you have, ranked by how many
  of yours point to them.

Everything is stored, so viewers only read results. Albums whose track count hasn't changed aren't looked up again
for three months, so after the first run a check is quick."""
import json
import logging
import threading
import time
from pathlib import Path

import requests

from . import library
from .db import now

log = logging.getLogger("musiccheck")

DZ = "https://api.deezer.com"
HEADERS = {"User-Agent": "ServerAssistant/1.0"}
RECHECK_DAYS = 90

SCHEMA = """
CREATE TABLE IF NOT EXISTS album_checks (
    rating_key  TEXT PRIMARY KEY,   -- Plex album
    artist      TEXT,
    title       TEXT,
    year        TEXT,
    have        INTEGER,            -- tracks in Plex
    expected    INTEGER,            -- tracks the shortest official edition has (MusicBrainz; 0 = not found)
    has_cover   INTEGER,
    thumb       TEXT,
    at          TEXT
);
CREATE TABLE IF NOT EXISTS similar_artists (
    name        TEXT PRIMARY KEY,
    deezer_id   INTEGER,
    picture     TEXT,
    link        TEXT,
    fans        INTEGER,
    because     TEXT,               -- JSON list of your artists that point to this one
    at          TEXT
);
CREATE TABLE IF NOT EXISTS similar_hidden (
    name        TEXT PRIMARY KEY    -- "Not interested"
);
CREATE TABLE IF NOT EXISTS artist_deezer (
    artist      TEXT PRIMARY KEY,   -- your artist (as Plex names it)
    deezer_id   INTEGER,            -- 0 = not on Deezer
    at          TEXT
);
"""


def _dz(path: str, params: dict | None = None) -> dict:
    """Deezer's free API (no key). It answers "quota" errors with status 200, so look inside too."""
    for attempt in range(4):
        r = requests.get(DZ + path, params=params or {}, headers=HEADERS, timeout=20)
        if r.status_code in (429, 503):
            time.sleep(3 * (attempt + 1))
            continue
        r.raise_for_status()
        d = r.json()
        if isinstance(d, dict) and isinstance(d.get("error"), dict):
            if d["error"].get("code") == 4:      # too many requests: wait a little
                time.sleep(5 * (attempt + 1))
                continue
            return {}
        return d
    return {}


COVER_HOSTS = ("dzcdn.net", "mzstatic.com", "coverartarchive.org", "archive.org", "theaudiodb.com", "discogs.com")   # where covers may come from
VIDEO_FORMATS = {"dvd", "dvd-video", "dvd-audio", "blu-ray", "vhs", "hd-dvd"}


def mb_editions(artist: str, title: str) -> tuple[int, str]:
    """(tracks on the shortest official edition, MusicBrainz release-group id) for an album; (0, "") when not found.
    Two MusicBrainz requests (about 2 seconds, its speed limit)."""
    from . import releases                                  # shares the 1-request-a-second MusicBrainz pace
    want_t, want_a = library.normalize(title), library.normalize(artist)
    q = f'releasegroup:"{title.replace(chr(34), "")}" AND artist:"{artist.replace(chr(34), "")}"'
    groups = releases._get("release-group", {"query": q, "limit": 10}).get("release-groups", []) or []
    rg = None
    for g in groups:
        names = {library.normalize(c.get("name") or (c.get("artist") or {}).get("name", "")) for c in g.get("artist-credit", []) or []}
        if library.normalize(g.get("title", "")) == want_t and want_a in names:
            rg = g
            break
    if not rg:
        return 0, ""
    rels = releases._get("release", {"release-group": rg["id"], "inc": "media", "limit": 100}).get("releases", []) or []
    totals = []
    for r in rels:
        if (r.get("status") or "Official") != "Official":   # promos, bootlegs: not a real edition
            continue
        n = sum(int(m.get("track-count") or 0) for m in r.get("media", []) or []
                if (m.get("format") or "").lower() not in VIDEO_FORMATS)   # a bonus DVD's chapters aren't tracks
        if n > 0:
            totals.append(n)
    return (min(totals) if totals else 0), rg["id"]


def find_album(artist: str, title: str) -> list[dict]:
    """Deezer albums with this title by this artist, the plainest edition first."""
    want_a, want_t = library.normalize(artist), library.normalize(title)
    q = f'artist:"{artist.replace(chr(34), "")}" album:"{title.replace(chr(34), "")}"'
    d = _dz("/search/album", {"q": q, "limit": 15})
    hits = [a for a in d.get("data", []) or [] if library.normalize((a.get("artist") or {}).get("name", "")) == want_a]
    exact = [a for a in hits if library.normalize(a.get("title", "")) == want_t]
    return sorted(exact or [], key=lambda a: a.get("nb_tracks") or 999)


class MusicCheck:
    def __init__(self, db, plex, cfg_fn=None):
        self.db, self.plex, self.cfg_fn = db, plex, cfg_fn   # cfg_fn: the current settings (for the Last.fm key)
        with db.lock:
            db.conn.executescript(SCHEMA)
            for col in ("src TEXT", "mbid TEXT"):     # where the track count came from (Deezer before 1.5.45 counted bonus tracks)
                try:
                    db.conn.execute(f"ALTER TABLE album_checks ADD COLUMN {col}")
                except Exception:
                    pass
            db.conn.commit()
        self.progress = {"running": False, "done": 0, "total": 0, "step": "", "last_run": "", "error": ""}
        self.stop = threading.Event()

    # ---------- the monthly check ----------
    def _albums(self) -> list[dict]:
        out = []
        for d in self.plex.get("/library/sections").get("Directory", []):
            if d.get("type") != "artist" or self.plex._left_out(d):
                continue
            for a in self.plex.get(f"/library/sections/{d['key']}/albums").get("Metadata", []) or []:
                out.append({"key": str(a.get("ratingKey")), "artist": a.get("parentTitle") or "", "title": a.get("title") or "",
                            "year": str(a.get("year") or ""), "have": int(a.get("leafCount") or 0), "thumb": a.get("thumb") or ""})
        return out

    def run(self):
        if self.progress["running"] or not self.plex.configured:
            return
        self.progress.update(running=True, done=0, total=0, step="albums", error="")
        try:
            albums = self._albums()
            keep = {a["key"] for a in albums}
            old = {r["rating_key"]: r for r in self.db.query("SELECT * FROM album_checks")}
            for k in set(old) - keep:
                self.db.execute("DELETE FROM album_checks WHERE rating_key=?", (k,))
            fresh = time.time() - RECHECK_DAYS * 86400
            self.progress["total"] = len(albums)
            for i, a in enumerate(albums, 1):
                if self.stop.is_set():
                    break
                self.progress["done"] = i
                o = old.get(a["key"])
                expected = o["expected"] if o else None
                mbid = (o["mbid"] or "") if o else ""
                stale = not o or o["src"] != "mb" or o["have"] != a["have"] or o["title"] != a["title"] or \
                    time.mktime(time.strptime(o["at"][:19], "%Y-%m-%dT%H:%M:%S")) < fresh
                if stale and a["artist"] and a["title"]:
                    try:
                        expected, mbid = mb_editions(a["artist"], a["title"])
                    except Exception as e:
                        log.debug("Deezer lookup %s - %s: %s", a["artist"], a["title"], e)
                self.db.execute("INSERT OR REPLACE INTO album_checks (rating_key, artist, title, year, have, expected, has_cover, thumb, at, src, mbid) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                                (a["key"], a["artist"], a["title"], a["year"], a["have"], expected or 0, 1 if a["thumb"] else 0, a["thumb"],
                                 now() if stale else o["at"], "mb" if stale else o["src"], mbid))
            self.progress.update(step="similar", done=0)
            self._similar(sorted({a["artist"] for a in albums if a["artist"]}))
            self.progress["last_run"] = time.strftime("%Y-%m-%d %H:%M")
        except Exception as e:
            log.warning("Music library check failed: %s", e)
            self.progress["error"] = str(e)[:200]
        self.progress.update(running=False, step="")

    def _similar(self, artists: list[str]):
        mine = {library.normalize(a) for a in artists}
        ids = {r["artist"]: r["deezer_id"] for r in self.db.query("SELECT * FROM artist_deezer")}
        score: dict[str, dict] = {}
        self.progress["total"] = len(artists)
        for i, name in enumerate(artists, 1):
            if self.stop.is_set():
                return
            self.progress["done"] = i
            try:
                did = ids.get(name)
                if did is None:
                    d = _dz("/search/artist", {"q": name, "limit": 5})
                    hit = [x for x in d.get("data", []) or [] if library.normalize(x.get("name", "")) == library.normalize(name)]
                    did = int(hit[0]["id"]) if hit else 0
                    self.db.execute("INSERT OR REPLACE INTO artist_deezer (artist, deezer_id, at) VALUES (?,?,?)", (name, did, now()))
                    time.sleep(0.3)
                if did:
                    for x in (_dz(f"/artist/{did}/related", {"limit": 20}).get("data") or []):
                        n = x.get("name") or ""
                        if not n or library.normalize(n) in mine:
                            continue
                        s = score.setdefault(library.normalize(n), {"name": n, "id": x.get("id"), "picture": x.get("picture_medium") or "",
                                                                    "link": x.get("link") or "", "fans": int(x.get("nb_fan") or 0), "because": []})
                        if not s["picture"]:
                            s.update(picture=x.get("picture_medium") or "", id=x.get("id"), fans=int(x.get("nb_fan") or 0))
                        if name not in s["because"]:
                            s["because"].append(name)
                    time.sleep(0.3)
            except Exception as e:
                log.debug("Similar artists (Deezer) for %s: %s", name, e)
            key = (self.cfg_fn()["music"].get("lastfm_key") or "").strip() if self.cfg_fn else ""
            if key:
                try:   # Last.fm: built from what millions of people listen to, strong on every kind of music
                    r = requests.get("https://ws.audioscrobbler.com/2.0/", headers=HEADERS, timeout=20,
                                     params={"method": "artist.getsimilar", "artist": name, "api_key": key, "format": "json", "limit": 20, "autocorrect": 1})
                    for x in ((r.json().get("similarartists") or {}).get("artist") or []) if r.ok else []:
                        n = x.get("name") or ""
                        if not n or library.normalize(n) in mine or float(x.get("match") or 0) < 0.2:
                            continue
                        s = score.setdefault(library.normalize(n), {"name": n, "id": 0, "picture": "", "link": x.get("url") or "", "fans": 0, "because": []})
                        if name not in s["because"]:
                            s["because"].append(name)
                    time.sleep(0.25)
                except Exception as e:
                    log.debug("Similar artists (Last.fm) for %s: %s", name, e)
        if not score:
            return
        with self.db.lock:
            self.db.conn.execute("DELETE FROM similar_artists")
            for s in score.values():
                self.db.conn.execute("INSERT OR REPLACE INTO similar_artists (name, deezer_id, picture, link, fans, because, at) VALUES (?,?,?,?,?,?,?)",
                                     (s["name"], s["id"], s["picture"], s["link"], s["fans"], json.dumps(s["because"][:8]), now()))
            self.db.conn.commit()

    # ---------- what the page reads ----------
    def incomplete(self) -> list[dict]:
        return self.db.query("SELECT rating_key AS key, artist, title, year, have, expected, thumb, mbid FROM album_checks "
                             "WHERE src='mb' AND expected > 0 AND have > 0 AND have < expected ORDER BY artist COLLATE NOCASE, year")

    def no_cover(self) -> list[dict]:
        return self.db.query("SELECT rating_key AS key, artist, title, year FROM album_checks WHERE has_cover=0 ORDER BY artist COLLATE NOCASE, year")

    def similar(self) -> list[dict]:
        rows = self.db.query("SELECT * FROM similar_artists WHERE name NOT IN (SELECT name FROM similar_hidden)")
        for r in rows:
            r["because"] = json.loads(r["because"] or "[]")
        rows.sort(key=lambda r: (-len(r["because"]), -(r["fans"] or 0)))
        return rows[:60]

    def hide_similar(self, name: str):
        self.db.execute("INSERT OR IGNORE INTO similar_hidden (name) VALUES (?)", (name,))

    # ---------- covers ----------
    def cover_options(self, key: str) -> list[dict]:
        """Covers from five places, best first: Cover Art Archive (MusicBrainz's scans of the actual releases),
        Apple Music, TheAudioDB, Discogs (with a token) and Deezer. Each source is tried on its own; one being down
        doesn't stop the others."""
        r = self.db.query("SELECT artist, title, COALESCE(mbid, '') AS mbid FROM album_checks WHERE rating_key=?", (key,))
        if not r:
            return []
        artist, title, mbid = r[0]["artist"], r[0]["title"], r[0]["mbid"]
        out, seen = [], set()

        def add(url, small, label, source, tracks=None):
            if url and url not in seen:
                seen.add(url)
                out.append({"url": url, "small": small or url, "title": label, "source": source, "tracks": tracks})

        try:   # Cover Art Archive: the front cover of the album, and of its other editions
            if not mbid:
                _, mbid = mb_editions(artist, title)
            if mbid:
                d = requests.get(f"https://coverartarchive.org/release-group/{mbid}", headers=HEADERS, timeout=20)
                if d.ok:
                    for im in d.json().get("images", []) or []:
                        if im.get("front") or "Front" in (im.get("types") or []):
                            th = im.get("thumbnails") or {}
                            add(im.get("image", "").replace("http://", "https://"), (th.get("500") or th.get("large") or "").replace("http://", "https://"),
                                title, "Cover Art Archive")
        except Exception as e:
            log.info("Cover Art Archive for %s - %s: %s", artist, title, e)
        try:   # Apple Music (iTunes search, no key needed): large square covers
            d = requests.get("https://itunes.apple.com/search", params={"term": f"{artist} {title}", "entity": "album", "limit": 15},
                             headers=HEADERS, timeout=20)
            if d.ok:
                want_a, want_t = library.normalize(artist), library.normalize(title)
                for x in d.json().get("results", []) or []:
                    if library.normalize(x.get("artistName", "")) == want_a and library.normalize(x.get("collectionName", "")) == want_t:
                        art = x.get("artworkUrl100", "")
                        if art:
                            add(art.replace("100x100bb", "1200x1200bb"), art.replace("100x100bb", "600x600bb"),
                                x.get("collectionName", ""), "Apple Music", x.get("trackCount"))
        except Exception as e:
            log.info("Apple Music covers for %s - %s: %s", artist, title, e)
        try:   # TheAudioDB (free public key)
            from . import musicsources
            for x in (musicsources._audiodb("searchalbum.php", {"s": artist, "a": title}).get("album") or [])[:4]:
                if library.normalize(x.get("strAlbum", "")) == library.normalize(title) and x.get("strAlbumThumb"):
                    add(x["strAlbumThumb"], x["strAlbumThumb"] + "/preview", x.get("strAlbum", ""), "TheAudioDB")
        except Exception as e:
            log.info("TheAudioDB covers for %s - %s: %s", artist, title, e)
        try:   # Discogs (needs the free token in Settings): photos of the actual records, many editions
            from . import musicsources
            tok = (self.cfg_fn()["music"].get("discogs_token") or "").strip() if self.cfg_fn else ""
            if tok:
                musicsources.KEYS["discogs"] = tok
                for x in (musicsources._discogs("/database/search", {"artist": artist, "release_title": title, "type": "master", "per_page": 5}).get("results") or []):
                    if x.get("cover_image") and "spacer.gif" not in x["cover_image"]:
                        add(x["cover_image"], x.get("thumb") or x["cover_image"], x.get("title", ""), "Discogs")
        except Exception as e:
            log.info("Discogs covers for %s - %s: %s", artist, title, e)
        try:   # Deezer
            for x in find_album(artist, title)[:6] or []:
                add(x.get("cover_xl") or x.get("cover_big") or "", x.get("cover_medium"), x.get("title", ""), "Deezer", x.get("nb_tracks"))
        except Exception as e:
            log.info("Deezer covers for %s - %s: %s", artist, title, e)
        return out[:15]

    def set_cover(self, key: str, url: str) -> str:
        """Save the picture as cover.jpg in the album folder and give it to Plex as the album's cover."""
        host = url.split("/")[2].lower() if url.startswith("https://") and url.count("/") >= 3 else ""
        if not any(host == h or host.endswith("." + h) for h in COVER_HOSTS):
            raise ValueError("Unknown picture.")
        img = requests.get(url, headers=HEADERS, timeout=30)
        img.raise_for_status()
        data = img.content
        if not data[:3] == b"\xff\xd8\xff" and not data[:4] == b"\x89PNG":
            raise ValueError("That address didn't give a picture.")
        saved = ""
        try:   # the album folder = the folder of its first track
            kids = self.plex.get(f"/library/metadata/{key}/children").get("Metadata", [])[:1]
            f = ((kids[0].get("Media") or [{}])[0].get("Part") or [{}])[0].get("file", "") if kids else ""
            if f and Path(f).parent.is_dir():
                dest = Path(f).parent / "cover.jpg"
                if not dest.exists():
                    dest.write_bytes(data)
                    saved = str(dest)
        except Exception as e:
            log.info("Couldn't save cover.jpg: %s", e)
        r = self.plex.s.post(f"{self.plex.url}/library/metadata/{key}/posters", data=data, timeout=30)
        r.raise_for_status()
        self.db.execute("UPDATE album_checks SET has_cover=1 WHERE rating_key=?", (key,))
        return saved
