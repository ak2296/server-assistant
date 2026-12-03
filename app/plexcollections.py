"""Director and country collections, made in Plex itself (they live in Plex's Collections tab, not in this app).

They're Plex *smart* collections: Plex fills and updates them by itself as films are added or removed, so this only has
to create a collection once, when a director or country first reaches the minimum number of films. A collection you
delete in Plex is remembered and never made again. Every film stays visible in the library as before (each collection
is set to "show this collection and its items")."""
import io
import logging
import os
import re
import sys
import threading
import time

import requests

from . import countries

from .db import now

log = logging.getLogger("collections")

KINDS = {"director": "director_collections", "country": "country_collections"}
HIDE_COLLECTION = 0  # collectionMode: the collection shows only in the Collections tab; the Library view keeps showing just the films
COLLECTION = 18     # Plex's item type number for collections
SORT_PREFIX = {"director": "1", "country": "2"}
FLAG_URL = "https://flagcdn.com/w1280/{code}.png"


class Collections:
    def __init__(self, plex, db, cfg_fn):
        self.plex, self.db, self.cfg_fn = plex, db, cfg_fn   # cfg_fn: the current settings
        self.kick = threading.Event()
        self.last = {"at": "", "made": 0, "error": ""}

    def run_forever(self, stop: threading.Event):
        stop.wait(900)     # not during start-up
        while not stop.is_set():
            try:
                self.run()
            except Exception as e:
                self.last["error"] = str(e)[:150]
                log.info("Plex collections: %s", e)
            self.kick.wait(24 * 3600)   # once a day, or soon after Plex adds new films
            if self.kick.is_set():
                self.kick.clear()
                stop.wait(120)

    def run(self):
        p = self.cfg_fn()["plex"]
        kinds = [k for k, key in KINDS.items() if p.get(key, True)]
        if not kinds or not self.plex.configured:
            return
        least = max(2, int(p.get("collection_min_films", 2) or 2))
        mid = self.plex.machine_id()
        made = 0
        for sec in self.plex.get("/library/sections").get("Directory", []):
            if sec.get("type") != "movie" or self.plex._left_out(sec):
                continue
            k = str(sec["key"])
            films = self.plex.get(f"/library/sections/{k}/all", type=1).get("Metadata", []) or []
            existing = {}
            for c in self.plex.get(f"/library/sections/{k}/collections").get("Metadata", []) or []:
                existing[str(c.get("ratingKey"))] = (c.get("title") or "").strip().lower()
            titles = set(existing.values())
            mine = {(r["kind"], r["tag"]): r["rating_key"] for r in
                    self.db.query("SELECT * FROM plex_collections WHERE section=?", (k,))}
            for kind in kinds:
                count: dict[str, int] = {}
                for f in films:
                    for t in f.get(kind.capitalize(), []) or []:
                        if t.get("tag"):
                            count[t["tag"]] = count.get(t["tag"], 0) + 1
                ids = {(d.get("title") or ""): str(d.get("key")) for d in
                       self.plex.get(f"/library/sections/{k}/{kind}").get("Directory", []) or []}
                for tag, n in sorted(count.items(), key=lambda x: -x[1]):
                    if n < least or not ids.get(tag):
                        continue
                    have = mine.get((kind, tag))
                    if have:
                        if not have.startswith("gone:") and have not in existing:   # you deleted it in Plex: leave it deleted
                            self.db.execute("UPDATE plex_collections SET rating_key=? WHERE rating_key=?", (f"gone:{have}", have))
                        continue
                    if tag.strip().lower() in titles:   # you already have a collection with this name
                        continue
                    key = self._create(k, mid, kind, ids[tag], tag)
                    if key:
                        self.db.execute("INSERT OR REPLACE INTO plex_collections (rating_key, kind, tag, section, at) VALUES (?,?,?,?,?)",
                                        (key, kind, tag, k, now()))
                        titles.add(tag.strip().lower())
                        made += 1
                        time.sleep(0.3)   # gentle with Plex
        self._finish()
        self.last.update(at=time.strftime("%Y-%m-%d %H:%M"), made=made, error="")
        if made:
            log.info("Made %d new collections in Plex", made)
            self.db.alert("plex", f"{made} new collection{'s' if made > 1 else ''} in Plex", "By director or country, in Plex's Collections tab.")

    def _create(self, section: str, mid: str, kind: str, tag_id: str, title: str) -> str:
        uri = f"server://{mid}/com.plexapp.plugins.library/library/sections/{section}/all?type=1&{kind}={tag_id}"
        r = self.plex.s.post(f"{self.plex.url}/library/collections",
                             params={"type": 1, "title": title, "smart": 1, "sectionId": section, "uri": uri}, timeout=20)
        r.raise_for_status()
        md = (r.json().get("MediaContainer", {}).get("Metadata") or [{}])[0]
        key = str(md.get("ratingKey") or "")
        if key:
            try:
                self.plex.s.put(f"{self.plex.url}/library/metadata/{key}/prefs", params={"collectionMode": HIDE_COLLECTION}, timeout=10)
            except Exception:
                pass
        return key

    # ---------- sort names and flag posters (once per collection) ----------
    def _finish(self):
        for r in self.db.query("SELECT * FROM plex_collections WHERE rating_key NOT LIKE 'gone:%' AND (COALESCE(sorted,0)=0 OR COALESCE(hidden,0)=0 OR (kind='country' AND COALESCE(poster,0)=0))"):
            key = r["rating_key"]
            if not r["hidden"]:   # collections made by 1.5.38-1.5.41 showed in the Library view too
                try:
                    self.plex.s.put(f"{self.plex.url}/library/metadata/{key}/prefs", params={"collectionMode": HIDE_COLLECTION}, timeout=10).raise_for_status()
                    self.db.execute("UPDATE plex_collections SET hidden=1 WHERE rating_key=?", (key,))
                except Exception as e:
                    log.info("Hiding %s from the Library view: %s", r["tag"], e)
            if not r["sorted"]:
                try:
                    self.plex.s.put(f"{self.plex.url}/library/sections/{r['section']}/all", timeout=15,
                                    params={"type": COLLECTION, "id": key, "titleSort.value": f"{SORT_PREFIX.get(r['kind'], '3')} {r['tag']}",
                                            "titleSort.locked": 1}).raise_for_status()
                    self.db.execute("UPDATE plex_collections SET sorted=1 WHERE rating_key=?", (key,))
                except Exception as e:
                    log.info("Sort name for %s: %s", r["tag"], e)
            if r["kind"] == "country" and not r["poster"]:
                try:
                    png = find_flag(r["tag"])
                    done = -1   # no flag anywhere for this name: keep Plex's own poster
                    if png:
                        r2 = self.plex.s.post(f"{self.plex.url}/library/metadata/{key}/posters", data=flag_poster(png, r["tag"]), timeout=30)
                        r2.raise_for_status()
                        done = 1
                except Exception as e:
                    log.info("Flag poster for %s: %s", r["tag"], e)
                    continue   # network trouble: try again next time
                self.db.execute("UPDATE plex_collections SET poster=? WHERE rating_key=?", (done, key))
            time.sleep(0.3)


WIKI = "https://en.wikipedia.org/api/rest_v1/page/summary/"
HEADERS = {"User-Agent": "ServerAssistant/1.0 (home media server; flag posters)"}


def find_flag(name: str) -> bytes | None:
    """The flag as a picture: flagcdn.com by country code, or for countries that no longer exist (Soviet Union,
    Yugoslavia, East Germany...) the main picture of Wikipedia's article about that flag. None = no flag found."""
    code = countries.code(name)
    if code:
        r = requests.get(FLAG_URL.format(code=code), headers=HEADERS, timeout=20)
        if r.ok:
            return r.content
    for title in countries.wiki_titles(name):
        s = requests.get(WIKI + title, headers=HEADERS, timeout=20)
        if s.status_code == 404:
            continue
        s.raise_for_status()
        d = s.json()
        thumb = (d.get("thumbnail") or {}).get("source", "")
        if d.get("type") == "disambiguation" or not thumb:
            continue
        big = re.sub(r"/\d+px-", "/1280px-", thumb)   # a larger picture of the same flag (a PNG made from the SVG)
        img = requests.get(big, headers=HEADERS, timeout=20)
        if not img.ok:
            img = requests.get(thumb, headers=HEADERS, timeout=20)
        if img.ok and img.content[:4] in (b"\x89PNG", b"\xff\xd8\xff\xe0", b"\xff\xd8\xff\xe1", b"GIF8"):
            return img.content
    return None


def _font(size: int):
    from PIL import ImageFont
    names = ["segoeuib.ttf", "arialbd.ttf", "DejaVuSans-Bold.ttf"]
    dirs = [os.path.join(os.environ.get("WINDIR", "C:\\Windows"), "Fonts")] if sys.platform == "win32" else \
        ["/usr/share/fonts/truetype/dejavu", "/usr/share/fonts/TTF", "/Library/Fonts"]
    for d in dirs:
        for n in names:
            p = os.path.join(d, n)
            if os.path.exists(p):
                return ImageFont.truetype(p, size)
    try:
        return ImageFont.load_default(size)
    except TypeError:
        return ImageFont.load_default()


def flag_poster(flag_png: bytes, name: str) -> bytes:
    """A 1000x1500 poster: the flag in the middle on a dark background, the country's name under it."""
    from PIL import Image, ImageDraw
    W, H = 1000, 1500
    poster = Image.new("RGB", (W, H), (24, 26, 29))
    flag = Image.open(io.BytesIO(flag_png)).convert("RGBA")
    fw = 800
    fh = round(flag.height * fw / flag.width)
    if fh > 620:                      # tall or square flags (Nepal, Switzerland): limit the height instead
        fh = 620
        fw = round(flag.width * fh / flag.height)
    flag = flag.resize((fw, fh), Image.LANCZOS)
    top = (H - fh) // 2 - 90
    d = ImageDraw.Draw(poster)
    d.rounded_rectangle(((W - fw) // 2 - 3, top - 3, (W + fw) // 2 + 2, top + fh + 2), radius=10, fill=(60, 63, 68))   # thin edge, so white flags show
    poster.paste(flag, ((W - fw) // 2, top), flag)
    size = 86
    font = _font(size)
    while d.textlength(name, font=font) > W - 120 and size > 40:
        size -= 6
        font = _font(size)
    d.text((W // 2, top + fh + 110), name, font=font, fill=(236, 236, 236), anchor="mm")
    out = io.BytesIO()
    poster.save(out, "JPEG", quality=90)
    return out.getvalue()
