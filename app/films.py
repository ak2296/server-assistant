"""Movies you might be missing: other films by the directors in your Plex library, and missing parts of film series
you own some of. Filmographies come from Wikidata (free, no account or key).

Light on the server: the director list is read from Plex once every 10 minutes at most, a director's films are looked up
only when you open that director (and remembered for a week), and series are checked in the background once a week.
"""
from __future__ import annotations

import difflib
import json
import logging
import re
import threading
import time
import unicodedata
from urllib.parse import quote

from pathlib import Path

import requests

from . import netfetch

log = logging.getLogger("films")

SPARQL = "https://query.wikidata.org/sparql?format=json&query="
HEADERS = {"User-Agent": "ServerAssistant/1.0 (personal media library helper; github.com/ak2296/server-assistant)",
           "Accept": "application/sparql-results+json"}
WEEK = 7 * 86400
# film, feature film, animated feature, documentary film, silent film, drama film... (instance of)
FILM_TYPES = "wd:Q11424 wd:Q24869 wd:Q202866 wd:Q93204 wd:Q226730 wd:Q130232 wd:Q17013749 wd:Q20667187"

SCHEMA = """
CREATE TABLE IF NOT EXISTS film_cache (
    id    TEXT PRIMARY KEY,   -- 'director:<name>' or 'series'
    at    REAL,
    data  TEXT
);
CREATE TABLE IF NOT EXISTS film_have (
    film  TEXT PRIMARY KEY,   -- Wikidata id: you told the app you have this film
    plex  TEXT                -- under this title in your library
);
CREATE TABLE IF NOT EXISTS film_marks (
    film  TEXT PRIMARY KEY,   -- Wikidata id (Q...)
    mark  TEXT,               -- skip | want
    title TEXT,
    year  TEXT,
    at    REAL
);
"""


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = s.replace("&", " and ")
    s = re.sub(r"^(the|a|an)\s+", "", re.sub(r"[^a-z0-9]+", " ", s).strip())
    return s.strip()


def names_from_path(path: str) -> list[tuple[str, str]]:
    """Titles (and year) your own folder and file names give a movie, for example
    "1980 - Le cheval dOrgueil (The Horse of Pride)" -> [("Le cheval dOrgueil", "1980"), ("The Horse of Pride", "1980")].
    Plex may know a movie under another title, or not have matched it at all."""
    out = []
    p = path.replace("\\", "/")
    parts = [x for x in p.split("/") if x]
    stems = [re.sub(r"\.[A-Za-z0-9]{2,4}$", "", parts[-1])] if parts else []
    if len(parts) > 1:
        stems.append(parts[-2])
    for stem in stems:
        year = ""
        m = re.match(r"^\s*((?:19|20)\d\d)\s*[-–]\s*(.+)$", stem)
        if m:
            year, stem = m.group(1), m.group(2)
        m = re.search(r"[\[(]((?:19|20)\d\d)[\])]", stem)
        if m:
            year = year or m.group(1)
            stem = stem[:m.start()] + stem[m.end():]
        stem = re.split(r"\b(?:2160p|1080p|720p|480p|bluray|web-?dl|webrip|dvdrip|x264|x265|hevc)\b", stem, flags=re.I)[0]
        inner = re.findall(r"\(([^()]+)\)", stem)
        main = re.sub(r"\([^()]*\)|\[[^\]]*\]", " ", stem).replace(".", " ").replace("_", " ").strip(" -")
        m = re.match(r"^(.*?)\s+((?:19|20)\d\d)$", main)    # "Madame Bovarie 1991" (dots in file names)
        if m and m.group(1).strip():
            main, year = m.group(1).strip(), year or m.group(2)
        for t in [main] + inner:
            t = t.strip(" -")
            if t and not re.fullmatch(r"\d{4}", t) and (t, year) not in out:
                out.append((t, year))
    return out


def similar(a: str, b: str, both_years: bool, years_differ: bool) -> bool:
    """Nearly the same title: a misspelling or another spelling, never just a different number (Heat / Heat 2)."""
    if years_differ or not a or not b or re.findall(r"\d+", a) != re.findall(r"\d+", b):
        return False
    if abs(len(a) - len(b)) > max(3, len(a) // 4):
        return False
    need = 0.8 if both_years else 0.9
    sm = difflib.SequenceMatcher(None, a, b)
    return min(len(a), len(b)) >= 4 and sm.quick_ratio() >= need and sm.ratio() >= need


def _q(sparql: str) -> list[dict]:
    url = SPARQL + quote(sparql)
    try:
        r = requests.get(url, headers=HEADERS, timeout=60)
        r.raise_for_status()
        j = r.json()
    except Exception as e:
        log.info("Wikidata: %s; trying Windows' own downloader", e)
        j = netfetch.fetch_json(url, headers=HEADERS)   # for networks that break Python's certificate check
    out = []
    for b in (j or {}).get("results", {}).get("bindings", []):
        out.append({k: v.get("value", "") for k, v in b.items()})
    return out


def _qid(uri: str) -> str:
    return uri.rsplit("/", 1)[-1] if uri else ""


def _esc(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"')


class Films:
    def __init__(self, db, plex):
        self.db, self.plex = db, plex
        with db.lock:
            db.conn.executescript(SCHEMA)
            db.conn.commit()
        self._lib = {"at": 0.0, "movies": [], "directors": []}
        self._lock = threading.Lock()
        self.series_progress = {"running": False, "last_run": "", "error": ""}
        self.country_progress = {"running": False, "error": "", "tried": 0.0}

    # ---------------------------------------------------------------- your library (from Plex)
    cache_path = None        # set by the server: DATA\films_library.json, so a restart doesn't need Plex first

    def library(self, force: bool = False) -> dict:
        """Your movies and their directors. Answers at once from what it has (memory, or the copy on disk after a
        restart) and refreshes from Plex in the background when that's older than 10 minutes, so the Movies page
        never waits for Plex to list every movie. Only the very first time ever does it wait."""
        with self._lock:
            have = self._lib["movies"]
            if not have and self.cache_path:
                try:
                    self._lib = json.loads(Path(self.cache_path).read_text(encoding="utf-8"))
                    have = self._lib["movies"]
                except Exception:
                    pass
            stale = time.time() - self._lib["at"] > 600
            if have and not force:
                if stale and not getattr(self, "_refreshing", False):
                    self._refreshing = True
                    threading.Thread(target=self._refresh_bg, daemon=True).start()
                return self._lib
        return self._read_library()

    def _refresh_bg(self):
        try:
            self._read_library()
        except Exception as e:
            log.info("Refreshing the movie list from Plex failed: %s", e)
        finally:
            self._refreshing = False

    def mark_stale(self):
        """Plex added or removed a movie: the next look refreshes in the background."""
        self._lib["at"] = 0.0

    def _read_library(self) -> dict:
        movies, counts = [], {}
        for d in self.plex.get("/library/sections").get("Directory", []):
            if d.get("type") != "movie" or self.plex._left_out(d):
                continue
            mc = self.plex.get(f"/library/sections/{d['key']}/all", includeGuids=1)
            for m in mc.get("Metadata", []):
                imdb = ""
                for g in m.get("Guid", []) or []:
                    if g.get("id", "").startswith("imdb://"):
                        imdb = g["id"][7:]
                if not imdb:
                    mm = re.search(r"(tt\d{5,})", m.get("guid", ""))
                    imdb = mm.group(1) if mm else ""
                dirs = [x.get("tag") for x in m.get("Director", []) or [] if x.get("tag")]
                files = [pt.get("file", "") for md in m.get("Media", []) or [] for pt in md.get("Part", []) or [] if pt.get("file")]
                movies.append({"title": m.get("title", ""), "original": m.get("originalTitle", "") or "",
                               "year": str(m.get("year") or ""), "imdb": imdb, "directors": dirs,
                               "alts": names_from_path(files[0]) if files else []})
                for n in dirs:
                    counts[n] = counts.get(n, 0) + 1
        directors = sorted(({"name": n, "count": c} for n, c in counts.items()), key=lambda x: (-x["count"], x["name"].lower()))
        with self._lock:
            self._lib = {"at": time.time(), "movies": movies, "directors": directors}
            if self.cache_path:
                try:
                    Path(self.cache_path).write_text(json.dumps(self._lib), encoding="utf-8")
                except OSError:
                    pass
            return self._lib

    def _owned(self, lib: dict):
        """A test "do you have this film?" that copes with spelling and language differences: the IMDb id when both
        sides have one, otherwise the title (Plex's title or original title against Wikidata's English or original
        title), exactly or nearly the same (Madame Bovary / Madam Bovarie) when the years agree."""
        imdbs = {m["imdb"] for m in lib["movies"] if m["imdb"]}
        mine = []
        for m in lib["movies"]:
            y = int(m["year"]) if m["year"].isdigit() else 0
            for t in {norm(m["title"]), norm(m.get("original", ""))} - {""}:
                mine.append((t, y))
            for t, fy in m.get("alts", []):     # the names in your own folders and files
                t = norm(t)
                if t:
                    mine.append((t, int(fy) if fy.isdigit() else y))
        exact: dict[str, list[int]] = {}
        first: dict[str, list] = {}   # by first letter, so the near-match test only compares likely candidates
        for t, y in mine:
            exact.setdefault(t, []).append(y)
            first.setdefault(t[0], []).append((t, y))

        def has(f: dict) -> bool:
            if f.get("imdb") and f["imdb"] in imdbs:
                return True
            y = int(f["year"]) if str(f.get("year", "")).isdigit() else 0
            for t in {norm(f.get("title", "")), norm(f.get("original", ""))} - {""}:
                ys = exact.get(t)
                if ys is not None and (not y or any(not oy or abs(oy - y) <= 1 for oy in ys)):
                    return True
                for ot, oy in first.get(t[0], []):
                    if similar(t, ot, both_years=bool(y and oy and abs(oy - y) <= 1), years_differ=bool(y and oy and abs(oy - y) > 1)):
                        return True
            return False
        return has

    # ---------------------------------------------------------------- cache
    def _cache_get(self, key: str, max_age: float):
        r = self.db.query("SELECT at, data FROM film_cache WHERE id=?", (key,))
        if r and time.time() - r[0]["at"] < max_age:
            return json.loads(r[0]["data"])
        return None

    def _cache_put(self, key: str, data):
        self.db.execute("INSERT OR REPLACE INTO film_cache (id, at, data) VALUES (?,?,?)", (key, time.time(), json.dumps(data)))

    def marks(self) -> dict:
        return {r["film"]: r["mark"] for r in self.db.query("SELECT film, mark FROM film_marks")}

    def mark(self, film: str, mark: str, title: str = "", year: str = ""):
        if mark in ("skip", "want"):
            self.db.execute("INSERT OR REPLACE INTO film_marks (film, mark, title, year, at) VALUES (?,?,?,?,?)",
                            (film, mark, title, year, time.time()))
        else:
            self.db.execute("DELETE FROM film_marks WHERE film=?", (film,))

    def wanted(self) -> list[dict]:
        return self.db.query("SELECT film, title, year FROM film_marks WHERE mark='want' ORDER BY at DESC")

    # ---------------------------------------------------------------- "I have it"
    def have(self) -> dict:
        return {r["film"]: r["plex"] for r in self.db.query("SELECT film, plex FROM film_have")}

    def set_have(self, film: str, plex: str):
        if plex:
            self.db.execute("INSERT OR REPLACE INTO film_have (film, plex) VALUES (?,?)", (film, plex))
            self.db.execute("DELETE FROM film_marks WHERE film=?", (film,))
        else:
            self.db.execute("DELETE FROM film_have WHERE film=?", (film,))

    def titles(self) -> list[dict]:
        """Your movies, for the "I have it" picker."""
        out = sorted({(m["title"], m["year"]) for m in self.library()["movies"]}, key=lambda t: (t[0].lower(), t[1]))
        return [{"title": t, "year": y} for t, y in out]

    # ---------------------------------------------------------------- posters and ratings
    def info(self, films: list[dict]) -> dict:
        """Poster and rating for up to 30 films. Posters come from Plex's own movie catalogue (with your Plex
        sign-in), ratings from Wikidata (Rotten Tomatoes and Metascore, as recorded there). Both are remembered,
        so each film is looked up once (ratings again after 30 days)."""
        out, need_rating, need_poster = {}, [], []
        for f in films[:30]:
            q = f.get("id", "")
            if not re.fullmatch(r"Q\d+", q):
                continue
            c = self._cache_get("info2:" + q, 30 * 86400) or {}
            out[q] = c
            if "ratings" not in c:
                need_rating.append(q)
            if "poster" not in c:
                need_poster.append(f)
        if need_rating:
            try:
                vals = " ".join(f"wd:{q}" for q in need_rating)
                best: dict[str, dict] = {}   # film -> source -> (when, score): the newest score of each source
                for r in _q(f'''SELECT ?film ?score ?by ?when WHERE {{
  VALUES ?film {{ {vals} }}
  ?film p:P444 ?st . ?st ps:P444 ?score ; pq:P447 ?by .
  VALUES ?by {{ wd:Q105584 wd:Q150248 }}
  OPTIONAL {{ ?st pq:P585 ?when }}
}}'''):
                    q, by = _qid(r["film"]), {"Q105584": "rt", "Q150248": "mc"}.get(_qid(r["by"]))
                    if not by:
                        continue
                    when, score = r.get("when", ""), r.get("score", "")
                    old = best.setdefault(q, {}).get(by)
                    if old is None or when > old[0]:
                        best[q][by] = (when, score)
                for q in need_rating:   # Rotten Tomatoes ("93%") and Metascore ("85/100"), whichever Wikidata has
                    out[q]["ratings"] = {k: v[1] for k, v in best.get(q, {}).items()}
            except Exception as e:
                log.info("Ratings: %s", e)
        for f in need_poster[:12]:   # a dozen per call at most; the rest on the next page view
            p = self._plex_poster(f.get("title", ""), str(f.get("year", "")))
            if p is not None:        # None = couldn't ask (no Plex sign-in, network): try again another time
                out[f["id"]]["poster"] = p
        for q, c in out.items():
            if "ratings" in c or "poster" in c:
                self._cache_put("info2:" + q, c)
        return out

    def _plex_poster(self, title: str, year: str):
        token = getattr(self.plex, "token", "")
        if not token or not title:
            return None
        try:
            r = requests.get("https://discover.provider.plex.tv/library/search",
                             params={"query": title, "limit": 10, "searchTypes": "movies", "includeMetadata": 1,
                                     "searchProviders": "discover"},
                             headers={"X-Plex-Token": token, "Accept": "application/json",
                                      "X-Plex-Client-Identifier": "server-assistant", "X-Plex-Product": "Server Assistant"},
                             timeout=15)
            r.raise_for_status()
            found = []

            def walk(x):   # the answer nests results a few levels deep; take every movie in it
                if isinstance(x, dict):
                    if x.get("type") == "movie" and x.get("title") and x.get("thumb"):
                        found.append(x)
                    for v in x.values():
                        walk(v)
                elif isinstance(x, list):
                    for v in x:
                        walk(v)
            walk(r.json())
            nt = norm(title)
            for m in found:
                if norm(m["title"]) == nt and (not year or not m.get("year") or abs(int(m["year"]) - int(year)) <= 1):
                    t = m["thumb"]
                    return t if t.startswith("http") else ""
        except Exception as e:
            log.info("Plex poster for %s: %s", title, e)
            return None
        return ""

    # ---------------------------------------------------------------- a director's films
    def _filmography(self, name: str) -> list[dict]:
        """All films directed by people with this name, grouped by person, from Wikidata."""
        rows = _q(f'''SELECT ?person ?film ?filmLabel ?date ?imdb ?orig WHERE {{
  ?person rdfs:label "{_esc(name)}"@en .
  ?film wdt:P57 ?person ; wdt:P31 ?type .
  VALUES ?type {{ {FILM_TYPES} }}
  OPTIONAL {{ ?film wdt:P577 ?date }}
  OPTIONAL {{ ?film wdt:P345 ?imdb }}
  OPTIONAL {{ ?film wdt:P1476 ?orig }}
  SERVICE wikibase:label {{ bd:serviceParam wikibase:language "en,mul". }}
}} LIMIT 900''')
        films: dict[str, dict] = {}
        for r in rows:
            q = _qid(r.get("film", ""))
            if not q:
                continue
            f = films.setdefault(q, {"id": q, "person": _qid(r.get("person", "")), "title": r.get("filmLabel", ""),
                                     "year": "", "date": "", "imdb": "", "original": ""})
            if r.get("orig") and not f["original"]:
                f["original"] = r["orig"]
            d = r.get("date", "")[:10]
            if d and (not f["date"] or d < f["date"]):   # earliest release date
                f["date"], f["year"] = d, d[:4]
            if r.get("imdb", "").startswith("tt"):
                f["imdb"] = r["imdb"]
        return [f for f in films.values() if not re.fullmatch(r"Q\d+", f["title"])]   # no English title: skip

    def director(self, name: str, force: bool = False) -> dict:
        key = "director:" + name
        films = None if force else self._cache_get(key, WEEK)
        if films is None:
            films = self._filmography(name)
            self._cache_put(key, films)
        lib = self.library()
        has = self._owned(lib)
        # more than one person with this name: keep the one whose films you own most of
        by_person: dict[str, list] = {}
        for f in films:
            by_person.setdefault(f["person"], []).append(f)
        if len(by_person) > 1:
            best = max(by_person.values(), key=lambda fs: (sum(1 for f in fs if has(f)), len(fs)))
            films = best
        today = time.strftime("%Y-%m-%d")
        marks = self.marks()
        mine = self.have()
        owned, missing, upcoming = [], [], []
        for f in sorted(films, key=lambda f: f["date"] or "9999"):
            item = dict(f, mark=marks.get(f["id"], ""))
            if f["id"] in mine or has(f):
                owned.append(item)
            elif f["date"] and f["date"] > today:
                upcoming.append(item)
            else:
                missing.append(item)
        return {"name": name, "found": bool(films), "owned": owned, "missing": missing, "upcoming": upcoming}

    # ---------------------------------------------------------------- directors' countries
    def countries(self) -> dict:
        """name -> list of countries (citizenship on Wikidata), as far as looked up so far."""
        return self._cache_get("countries", 10 * 365 * 86400) or {}

    def fill_countries(self):
        """Background: look up the countries of directors not looked up yet (once each; again after 90 days)."""
        if self.country_progress["running"] or time.time() - self.country_progress["tried"] < 3600:
            return   # at most one try an hour, so a Wikidata outage doesn't mean a lookup on every page refresh
        self.country_progress.update(running=True, error="", tried=time.time())
        try:
            known = self._cache_get("countries", 90 * 86400) or {}
            names = [d["name"] for d in self.library()["directors"] if d["name"] not in known]
            for i in range(0, len(names), 40):
                chunk = names[i:i + 40]
                vals = " ".join(f'"{_esc(n)}"@en' for n in chunk)
                found: dict[str, dict[str, list]] = {}   # name -> person -> countries
                for r in _q(f'''SELECT ?name ?person ?countryLabel WHERE {{
  VALUES ?name {{ {vals} }}
  ?person rdfs:label ?name ; wdt:P31 wd:Q5 ; wdt:P27 ?country .
  FILTER EXISTS {{ ?f wdt:P57 ?person }}
  SERVICE wikibase:label {{ bd:serviceParam wikibase:language "en". }}
}}'''):
                    found.setdefault(r.get("name", ""), {}).setdefault(r.get("person", ""), []).append(r.get("countryLabel", ""))
                for n in chunk:
                    people = found.get(n, {})
                    # same-name people: the one with fewest countries listed is no better a guess, so keep the first
                    cs = next(iter(people.values()), []) if people else []
                    known[n] = sorted({c for c in cs if c and not re.fullmatch(r"Q\d+", c)})
                self._cache_put("countries", known)
                time.sleep(1)
        except Exception as e:
            log.info("Director countries: %s", e)
            self.country_progress["error"] = str(e)[:200]
        finally:
            self.country_progress["running"] = False

    # ---------------------------------------------------------------- series you own part of
    def series(self, max_age: float = WEEK) -> dict:
        cached = self._cache_get("series", max_age)
        return cached or {"series": [], "checked": ""}

    def check_series(self):
        """Background: which of your movies belong to a series, and which parts of those series are missing."""
        if self.series_progress["running"]:
            return
        self.series_progress.update(running=True, error="")
        try:
            lib = self.library(force=True)
            imdbs = sorted({m["imdb"] for m in lib["movies"] if m["imdb"]})
            series: dict[str, str] = {}
            for i in range(0, len(imdbs), 150):     # which series do your movies belong to
                vals = " ".join(f'"{x}"' for x in imdbs[i:i + 150])
                for r in _q(f'''SELECT DISTINCT ?series ?seriesLabel WHERE {{
  VALUES ?imdb {{ {vals} }}
  ?film wdt:P345 ?imdb ; wdt:P179 ?series .
  SERVICE wikibase:label {{ bd:serviceParam wikibase:language "en,mul". }}
}}'''):
                    series[_qid(r["series"])] = r.get("seriesLabel", "")
                time.sleep(1)
            has = self._owned(lib)
            today = time.strftime("%Y-%m-%d")
            out = []
            ids = list(series)
            for i in range(0, len(ids), 60):        # all films of those series
                vals = " ".join(f"wd:{x}" for x in ids[i:i + 60])
                parts: dict[str, dict] = {}
                for r in _q(f'''SELECT ?series ?film ?filmLabel ?date ?imdb ?ord ?orig WHERE {{
  VALUES ?series {{ {vals} }}
  ?film p:P179 ?st . ?st ps:P179 ?series .
  ?film wdt:P31 ?type . VALUES ?type {{ {FILM_TYPES} }}
  OPTIONAL {{ ?st pq:P1545 ?ord }}
  OPTIONAL {{ ?film wdt:P1476 ?orig }}
  OPTIONAL {{ ?film wdt:P577 ?date }}
  OPTIONAL {{ ?film wdt:P345 ?imdb }}
  SERVICE wikibase:label {{ bd:serviceParam wikibase:language "en,mul". }}
}}'''):
                    s, q = _qid(r["series"]), _qid(r["film"])
                    f = parts.setdefault(s, {}).setdefault(q, {"id": q, "title": r.get("filmLabel", ""), "date": "", "year": "",
                                                               "imdb": "", "order": r.get("ord", ""), "original": ""})
                    if r.get("orig") and not f["original"]:
                        f["original"] = r["orig"]
                    d = r.get("date", "")[:10]
                    if d and (not f["date"] or d < f["date"]):
                        f["date"], f["year"] = d, d[:4]
                    if r.get("imdb", "").startswith("tt"):
                        f["imdb"] = r["imdb"]
                for s, fs in parts.items():
                    films = [f for f in fs.values() if not re.fullmatch(r"Q\d+", f["title"])]
                    have = [f for f in films if has(f)]
                    miss = [f for f in films if not has(f) and f["date"] and f["date"] <= today]
                    if have and miss and len(films) <= 40:   # very long "series" are franchises, not a set to complete
                        key = lambda f: (float(f["order"]) if re.fullmatch(r"\d+(\.\d+)?", f["order"] or "") else 999, f["date"] or "9999")
                        out.append({"id": s, "name": series.get(s, ""), "have": len(have), "total": len(films),
                                    "missing": sorted(miss, key=key)})
                time.sleep(1)
            out.sort(key=lambda x: x["name"].lower())
            self._cache_put("series", {"series": out, "checked": time.strftime("%Y-%m-%d %H:%M")})
            self.series_progress["last_run"] = time.strftime("%Y-%m-%d %H:%M")
        except Exception as e:
            log.info("Series check failed: %s", e)
            self.series_progress["error"] = str(e)[:200]
        finally:
            self.series_progress["running"] = False
