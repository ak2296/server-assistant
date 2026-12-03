"""Director and country collections, made in Plex itself (they live in Plex's Collections tab, not in this app).

They're Plex *smart* collections: Plex fills and updates them by itself as films are added or removed, so this only has
to create a collection once, when a director or country first reaches the minimum number of films. A collection you
delete in Plex is remembered and never made again. Every film stays visible in the library as before (each collection
is set to "show this collection and its items")."""
import logging
import threading
import time

from .db import now

log = logging.getLogger("collections")

KINDS = {"director": "director_collections", "country": "country_collections"}
SHOW_ITEMS = 2      # collectionMode: keep the films visible in the library too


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
                self.plex.s.put(f"{self.plex.url}/library/metadata/{key}/prefs", params={"collectionMode": SHOW_ITEMS}, timeout=10)
            except Exception:
                pass
        return key
