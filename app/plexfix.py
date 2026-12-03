"""Items Plex couldn't identify (no match: wrong or missing poster and details), and fixing their match from here.

The list is rebuilt once a day (one listing per library) and kept up to date in between from Plex's live messages,
so viewers only read DATA\\unmatched.json."""
import json
import logging
import threading
import time
from pathlib import Path

log = logging.getLogger("plexfix")

KINDS = {"movie": ("Movie", 1), "show": ("Show", 2), "artist": ("Artist", 8), "album": ("Album", 9)}


def unmatched(m: dict) -> bool:
    g = str(m.get("guid") or "")
    return not g or g.startswith("local://") or "agents.none" in g


def _file(m: dict) -> str:
    for media in m.get("Media", []) or []:
        for part in media.get("Part", []) or []:
            if part.get("file"):
                return part["file"]
    return ""


class PlexFix:
    def __init__(self, plex, data_dir: Path):
        self.plex = plex
        self.path = Path(data_dir) / "unmatched.json"
        self.lock = threading.Lock()
        self.items: list[dict] = []
        self.at = 0.0
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
            self.items, self.at = d.get("items", []), float(d.get("at", 0))
        except Exception:
            pass

    def _save(self):
        try:
            self.path.write_text(json.dumps({"items": self.items, "at": self.at}), encoding="utf-8")
        except OSError:
            pass

    @staticmethod
    def entry(m: dict, kind: str, section: str) -> dict:
        f = _file(m)
        return {"key": str(m.get("ratingKey")), "kind": kind, "title": m.get("title", ""), "year": str(m.get("year") or ""),
                "parent": m.get("parentTitle", ""), "file": f, "section": section}

    def run(self):
        """Look through every library once (one listing each)."""
        if not self.plex.configured:
            return
        found = []
        for d in self.plex.get("/library/sections").get("Directory", []):
            t, sec = d.get("type"), str(d.get("key"))
            if t not in ("movie", "show", "artist") or self.plex._left_out(d):
                continue
            lists = [(t, f"/library/sections/{sec}/all")]
            if t == "artist":
                lists.append(("album", f"/library/sections/{sec}/albums"))
            for kind, path in lists:
                try:
                    for m in self.plex.get(path).get("Metadata", []) or []:
                        if unmatched(m) and str(m.get("ratingKey")) not in {f["key"] for f in found}:
                            found.append(self.entry(m, kind, sec))
                except Exception as e:
                    log.info("Couldn't list %s: %s", path, e)
                time.sleep(0.2)
        with self.lock:
            self.items, self.at = found, time.time()
            self._save()
        log.info("Plex couldn't identify %d items", len(found))

    def seen(self, key: str, detail: dict, kind: str):
        """From a live message: an item Plex just added or updated."""
        with self.lock:
            self.items = [i for i in self.items if i["key"] != key]
            if detail and unmatched(detail):
                self.items.insert(0, self.entry(detail, kind, str(detail.get("librarySectionID") or "")))
            self._save()

    def forget(self, key: str):
        with self.lock:
            self.items = [i for i in self.items if i["key"] != key]
            self._save()

    def listing(self) -> dict:
        mid = ""
        try:
            mid = self.plex.machine_id()
        except Exception:
            pass
        return {"items": self.items, "checked": time.strftime("%Y-%m-%d %H:%M", time.localtime(self.at)) if self.at else "",
                "server": mid}

    # ---------- fixing one ----------
    def _section(self, key: str) -> dict:
        d = self.plex.item(key)
        sec = str(d.get("librarySectionID") or "")
        for s in self.plex.get("/library/sections").get("Directory", []):
            if str(s.get("key")) == sec:
                return s
        return {}

    def matches(self, key: str, title: str, year: str = "") -> list[dict]:
        s = self._section(key)
        params = {"manual": 1, "title": title}
        if year:
            params["year"] = year
        if s.get("agent"):
            params["agent"] = s["agent"]
        if s.get("language"):
            params["language"] = s["language"]
        r = self.plex.s.get(f"{self.plex.url}/library/metadata/{key}/matches", params=params, timeout=30)
        r.raise_for_status()
        mc = r.json().get("MediaContainer", {})
        out = []
        for m in mc.get("SearchResult", []) or []:
            out.append({"guid": m.get("guid", ""), "name": m.get("name", ""), "year": str(m.get("year") or ""),
                        "score": m.get("score"), "thumb": m.get("thumb", ""), "summary": (m.get("summary") or "")[:200]})
        return [m for m in out if m["guid"]][:12]

    def apply(self, key: str, guid: str, name: str, year: str = ""):
        params = {"guid": guid, "name": name}
        if year:
            params["year"] = year
        r = self.plex.s.put(f"{self.plex.url}/library/metadata/{key}/match", params=params, timeout=30)
        r.raise_for_status()
        self.forget(key)
