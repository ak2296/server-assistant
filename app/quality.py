"""Duplicates and weak copies, from what Plex already knows about each file (no file is opened):

* the same film more than once (two versions under one Plex item, or two items with the same IMDb id);
* films you only have in SD (below 720p);
* albums whose tracks are mostly low-bitrate lossy files (under 192 kbps MP3/AAC/...).

Runs with the monthly music check; results are kept in DATA\\quality.json for the pages to read."""
import json
import logging
import re
import time
from pathlib import Path

log = logging.getLogger("quality")

LOSSLESS = {"flac", "alac", "wav", "aiff", "ape", "wavpack", "pcm"}
LOW_KBPS = 192
PAGE = 2000


PART = re.compile(r"(?:^|[\s._\-\[(])(?:cd|disc|disk|dvd|part|pt|section|sec|reel|episode|episodio|ep|e|del|teil|parte|partie|volume|vol|chapter|ch)\s*[\s._\-]?\s*"
                  r"(?:\d{1,3}|[a-d]|i{1,3}|iv|one|two|three)(?=$|[\s._\-\])])", re.I)
TAIL = re.compile(r"[\s._\-]+(?:\d|[a-d])$", re.I)       # "Movie 1", "Movie-2", "Movie.a"


def _base(path: str) -> tuple[str, str]:
    """(folder, file name without its part marker): "Heimat cd1.avi" and "Heimat cd2.avi" give the same (also ep1/ep2,
    episode 1/episode 2, vol 1/vol 2...)."""
    p = Path(path.replace("\\", "/"))
    stem = PART.sub(" ", p.stem)
    stem = re.sub(r"\b\d\s*(?:&|and|\+)\s*\d\b", " ", stem)   # "1&2"
    stem = TAIL.sub("", stem.strip())
    return str(p.parent).lower(), re.sub(r"[\s._\-]+", " ", stem).strip().lower()


def parts_of_one(copies: list[dict]) -> bool:
    """Several files that are the parts of one film (cd1/cd2, part 1/part 2, section 1&2, ep1/ep2...), not the same film twice:
    all in one folder, with names that only differ by the part marker."""
    files = [c.get("file") or "" for c in copies]
    stems = [Path(f.replace("\\", "/")).stem.lower() for f in files]
    if len(files) < 2 or not all(files) or len(set(stems)) < len(stems):   # same name, other format = a second copy
        return False
    return len({_base(f) for f in files}) == 1


def _res(media: dict) -> int:
    r = str(media.get("videoResolution") or "").lower()
    if r.isdigit():
        return int(r)
    return {"4k": 2160, "sd": 480}.get(r, 0)


class Quality:
    def __init__(self, plex, data_dir: Path):
        self.plex = plex
        self.path = Path(data_dir) / "quality.json"
        try:
            self.data = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            self.data = {"dup_movies": [], "sd_movies": [], "low_music": [], "at": ""}

    def _paged(self, path: str, **params):
        start = 0
        while True:
            mc = self.plex.get(path, **params, **{"X-Plex-Container-Start": start, "X-Plex-Container-Size": PAGE})
            md = mc.get("Metadata", []) or []
            yield from md
            start += len(md)
            if not md or start >= int(mc.get("totalSize", mc.get("size", 0)) or 0):
                return
            time.sleep(0.3)

    def _section(self, sec: dict, dups: list, sd: list, low: list, stop=None):
        k = sec["key"]
        if sec.get("type") == "movie":
            by_imdb: dict[str, list] = {}
            for m in self._paged(f"/library/sections/{k}/all", type=1, includeGuids=1):
                media = m.get("Media", []) or []
                copies = [{"res": str(x.get("videoResolution") or "?"), "size": sum(int(p.get("size") or 0) for p in x.get("Part", []) or []),
                           "file": ((x.get("Part") or [{}])[0]).get("file", "")} for x in media]
                item = {"key": str(m.get("ratingKey")), "title": m.get("title", ""), "year": str(m.get("year") or ""), "copies": copies}
                if len(media) > 1 and not parts_of_one(copies):   # two versions under one Plex item (not cd1/cd2 parts)
                    dups.append(item)
                imdb = self.plex.imdb_of(m)
                if imdb:
                    by_imdb.setdefault(imdb, []).append(item)
                best = max((_res(x) for x in media), default=0)
                if media and 0 < best < 720:
                    sd.append({**item, "res": max(media, key=_res).get("videoResolution", "sd")})
            for items in by_imdb.values():
                allc = [c for i in items for c in i["copies"]]
                if len(items) > 1 and not parts_of_one(allc):   # Plex kept them as separate items
                    dups.append({**items[0], "copies": allc, "separate": True})
        elif sec.get("type") == "artist":
            albums: dict[str, dict] = {}
            for t in self._paged(f"/library/sections/{k}/all", type=10):
                if stop is not None and stop.is_set():
                    return
                m = (t.get("Media") or [{}])[0]
                codec, kbps = str(m.get("audioCodec") or "").lower(), int(m.get("bitrate") or 0)
                a = albums.setdefault(str(t.get("parentRatingKey")), {"key": str(t.get("parentRatingKey")), "artist": t.get("grandparentTitle", ""),
                                                                      "title": t.get("parentTitle", ""), "tracks": 0, "low": 0, "kbps": [], "codec": codec})
                a["tracks"] += 1
                if codec and codec not in LOSSLESS and 0 < kbps < LOW_KBPS:
                    a["low"] += 1
                    a["kbps"].append(kbps)
            for a in albums.values():
                if a["tracks"] and a["low"] * 2 > a["tracks"]:
                    low.append({"key": a["key"], "artist": a["artist"], "title": a["title"], "codec": a["codec"].upper(),
                                "kbps": round(sum(a["kbps"]) / len(a["kbps"])), "tracks": a["tracks"]})

    def run(self, stop=None):
        if not self.plex.configured:
            return
        dups, sd, low = [], [], []
        for sec in self.plex.get("/library/sections").get("Directory", []):
            if self.plex._left_out(sec):
                continue
            try:
                self._section(sec, dups, sd, low, stop)
            except Exception as e:
                log.info("Quality check of %s failed: %s", sec.get("title"), e)
        dups.sort(key=lambda x: x["title"].lower())
        sd.sort(key=lambda x: x["title"].lower())
        low.sort(key=lambda x: (x["artist"].lower(), x["title"].lower()))
        self.data = {"dup_movies": dups, "sd_movies": sd, "low_music": low, "at": time.strftime("%Y-%m-%d %H:%M")}
        try:
            self.path.write_text(json.dumps(self.data), encoding="utf-8")
        except OSError:
            pass
        log.info("Quality check: %d duplicate films, %d SD-only films, %d low-bitrate albums", len(dups), len(sd), len(low))
