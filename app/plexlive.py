"""Plex's live change messages: Plex tells us the moment it adds or removes something, so nothing has to walk the
folders to find out. A new movie gets its subtitle check and search at once; a new album updates the album list.

Uses Plex's event stream (/:/eventsource/notifications), a plain long-running HTTP request: no extra package, and the
server does nothing while nothing changes."""
import json
import logging
import threading
import time

log = logging.getLogger("plexlive")

LIBRARY = "com.plexapp.plugins.library"
MOVIE, SHOW, ARTIST, ALBUM, TRACK = 1, 2, 8, 9, 10
DONE, DELETED = 5, 9          # timeline states: 5 = Plex finished adding/updating the item, 9 = removed
QUIET_S = 45                  # wait for a quiet moment, so a whole new album is handled once, not per track


def _entries(data: dict, name: str) -> list[dict]:
    """The messages come as {"NotificationContainer": {...}} or bare; each list may also be a single object."""
    box = data.get("NotificationContainer", data) if isinstance(data, dict) else {}
    got = box.get(name) or []
    return [got] if isinstance(got, dict) else [g for g in got if isinstance(g, dict)]


class PlexLive:
    def __init__(self, plex, on_batch):
        self.plex, self.on_batch = plex, on_batch
        self.status = {"connected": False, "since": "", "last_event": "", "error": ""}
        self.lock = threading.Lock()
        self.added: dict[str, int] = {}     # rating key -> type
        self.removed: dict[str, int] = {}
        self.changed_at = 0.0
        self.scans_done = 0

    # ---------- reading the stream ----------
    def run_forever(self, stop: threading.Event):
        threading.Thread(target=self._flusher, args=(stop,), daemon=True).start()
        wait = 5
        while not stop.is_set():
            if not self.plex.configured:
                stop.wait(60)
                continue
            try:
                self._listen(stop)
                wait = 5
            except Exception as e:
                self.status.update(connected=False, error=str(e)[:150])
                log.debug("Plex event stream dropped: %s", e)
            self.status["connected"] = False
            stop.wait(wait)
            wait = min(wait * 2, 300)     # Plex off or restarting: try again, less and less often

    def _listen(self, stop: threading.Event):
        url = f"{self.plex.url}/:/eventsource/notifications"
        with self.plex.s.get(url, params={"filters": "timeline,activity"}, stream=True, timeout=(6, 180),
                             headers={"Accept": "text/event-stream"}) as r:
            r.raise_for_status()
            self.status.update(connected=True, since=time.strftime("%Y-%m-%d %H:%M"), error="")
            log.info("Listening to Plex's live change messages")
            event, data = "", []
            for raw in r.iter_lines(decode_unicode=True):
                if stop.is_set():
                    return
                line = raw or ""
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:"):
                    data.append(line[5:].strip())
                elif not line:                      # blank line = end of one message
                    if data:
                        self._handle(event, "\n".join(data))
                    event, data = "", []

    def _handle(self, event: str, text: str):
        try:
            data = json.loads(text)
        except ValueError:
            return
        for e in _entries(data, "TimelineEntry"):
            if e.get("identifier") not in (None, LIBRARY):
                continue
            key, typ, state = str(e.get("itemID") or ""), int(e.get("type") or 0), int(e.get("state") or -1)
            if not key or typ not in (MOVIE, SHOW, ARTIST, ALBUM, TRACK):
                continue
            with self.lock:
                if state == DONE:
                    self.added[key] = typ
                    self.removed.pop(key, None)
                elif state == DELETED:
                    self.removed[key] = typ
                    self.added.pop(key, None)
                else:
                    continue
                self.changed_at = time.time()
            self.status["last_event"] = time.strftime("%Y-%m-%d %H:%M")
        for a in _entries(data, "ActivityNotification"):
            act = a.get("Activity") or {}
            if a.get("event") == "ended" and str(act.get("type", "")).startswith("library.update"):
                with self.lock:
                    self.scans_done += 1
                    self.changed_at = time.time()

    # ---------- acting on a batch ----------
    def _flusher(self, stop: threading.Event):
        while not stop.is_set():
            stop.wait(10)
            with self.lock:
                if not (self.added or self.removed or self.scans_done) or time.time() - self.changed_at < QUIET_S:
                    continue
                added, removed, scans = self.added, self.removed, self.scans_done
                self.added, self.removed, self.scans_done = {}, {}, 0
            try:
                self.on_batch(added, removed, scans)
            except Exception:
                log.exception("Handling Plex changes failed")
