"""Which movie is a subtitle for, read from the subtitle's own text (for files called "1.srt" or with a name that
matches nothing). Three clues, all checked against your Plex movies:

  * length: the last line must fit the movie's running time, which leaves only a few films out of thousands;
  * the title: credit lines at the start or end often name the film ("Subtitles by X for After the Storm");
  * character names: people call each other by name, and Plex knows each film's character names.
    Persian and Arabic text is compared by its consonants ("ریوتا" ~ "Ryota"), which is rougher.

The character names come from Plex one film at a time, a few a minute in the background, and are kept on disk.
Nothing here is shown on the page: it only lets the inbox place more files by itself and suggest better movies."""
from __future__ import annotations

import json
import logging
import re
import time
import unicodedata
from collections import Counter
from pathlib import Path

log = logging.getLogger(__name__)

FILL_PER_PASS = 10          # films asked from Plex per minute: about 2,000 films in 3–4 hours, then only new ones
REFRESH_DAYS = 60

TIME_LINE = re.compile(r"\d+:\d+:\d+[,.:]\d+|^\s*\d+\s*$|\{\\[^}]*\}|<[^>]+>|^Dialogue:[^,]*(?:,[^,]*){8},", re.M)
WORD = re.compile(r"[^\W\d_]+(?:'[^\W\d_]+)?", re.U)
ARABIC = re.compile(r"[؀-ۿ]")
SKIP = {"mr", "mrs", "ms", "miss", "dr", "the", "man", "woman", "boy", "girl", "young", "old", "voice", "himself",
        "herself", "themselves", "uncredited", "officer", "police", "doctor", "nurse", "guard", "soldier", "driver",
        "waiter", "waitress", "child", "kid", "mother", "father", "son", "daughter", "wife", "husband", "brother",
        "sister", "friend", "student", "teacher", "girlfriend", "boyfriend", "narrator", "uncle", "aunt", "and",
        "with", "his", "her", "of", "a", "an", "in", "at", "on", "little", "big", "lady", "sir", "king", "queen",
        "captain", "sergeant", "agent", "detective", "professor", "reporter", "customer", "patient", "neighbor",
        "neighbour", "stranger", "passenger", "bartender", "receptionist", "secretary", "manager", "worker",
        "self", "archive", "footage", "member", "people", "person", "crowd", "extra"}

# consonant classes, so a name written in Persian or Arabic letters can be compared with the Latin one
FA = {"ب": "B", "پ": "P", "ت": "T", "ط": "T", "ث": "S", "س": "S", "ص": "S", "ج": "J", "چ": "C", "خ": "K",
      "د": "D", "ذ": "Z", "ز": "Z", "ض": "Z", "ظ": "Z", "ر": "R", "ژ": "J", "ش": "X", "غ": "G", "ق": "K",
      "ف": "F", "ک": "K", "ك": "K", "گ": "G", "ل": "L", "م": "M", "ن": "N"}
LAT2 = [("sch", "X"), ("sh", "X"), ("ch", "C"), ("kh", "K"), ("zh", "J"), ("ph", "F"), ("th", "T"), ("gh", "G"),
        ("ck", "K"), ("dj", "J")]
LAT = {"b": "B", "c": "K", "d": "D", "f": "F", "g": "G", "j": "J", "k": "K", "l": "L", "m": "M", "n": "N", "p": "P",
       "q": "K", "r": "R", "s": "S", "t": "T", "x": "KS", "z": "Z"}


def _plain(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))


def skel_latin(word: str) -> str:
    w = _plain(word).lower()
    for a, b in LAT2:
        w = w.replace(a, b)
    out = "".join(c if c.isupper() else LAT.get(c, "") for c in w)
    return re.sub(r"(.)\1+", r"\1", out)


def skel_arabic(word: str) -> str:
    return re.sub(r"(.)\1+", r"\1", "".join(FA.get(c, "") for c in word))


def norm_title(s: str) -> str:
    s = _plain(s or "").lower().replace("&", " and ")
    return " ".join(re.findall(r"[a-z0-9]+", s))


def spoken(text: str) -> list[str]:
    """The subtitle's lines without numbers, timings and formatting."""
    t = TIME_LINE.sub(" ", text or "")
    return [ln.strip() for ln in t.splitlines() if ln.strip() and "-->" not in ln]


class ContentMatch:
    def __init__(self, db, plex, data_dir: Path):
        self.db, self.plex = db, plex
        self.path = Path(data_dir) / "movie_characters.json"
        try:
            self.cast = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            self.cast = {}           # rating key -> {"names": [...], "orig": original title, "at": time}
        self._prep_sig = None

    # ---------------------------------------------------------------- the character names, slowly
    def fill(self, n: int = FILL_PER_PASS) -> int:
        """Ask Plex for the character names of a few films that aren't known yet (or not for a long time)."""
        ok = getattr(self.plex, "configured", False)
        if not (ok() if callable(ok) else ok):
            return 0
        keys = [r["rating_key"] for r in self.db.query("SELECT rating_key FROM movie_subs WHERE path IS NOT NULL AND path<>''")]
        old = time.time() - REFRESH_DAYS * 86400
        todo = [k for k in keys if k not in self.cast] + [k for k in keys if k in self.cast and self.cast[k].get("at", 0) < old]
        done = 0
        for k in todo[:n]:
            m = self.plex.item(k)
            if not m:
                continue
            names = sorted({r.get("role", "").strip() for r in m.get("Role") or [] if r.get("role")} - {""})
            self.cast[k] = {"names": names[:60], "orig": m.get("originalTitle", ""), "at": int(time.time())}
            done += 1
            time.sleep(0.3)
        if done:
            known = set(keys)
            self.cast = {k: v for k, v in self.cast.items() if k in known}
            try:
                self.path.write_text(json.dumps(self.cast, ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass
        return done

    def known(self) -> int:
        return len(self.cast)

    # ---------------------------------------------------------------- matching
    def _prep(self, movies: list[dict]):
        """Each movie's titles and name parts, worked out once per movie list and per growth of the names."""
        sig = (len(movies), len(self.cast))
        if self._prep_sig == sig:
            return self._prepped
        out = []
        for mv in movies:
            c = self.cast.get(mv["rating_key"]) or {}
            parts = set()
            for full in c.get("names") or []:
                full = re.sub(r"\(.*?\)|\".*?\"", " ", full)     # "John (voice)", nicknames in quotes
                for w in WORD.findall(full):
                    if len(w) >= 3 and w.lower() not in SKIP:
                        parts.add(w)
            titles = {t for t in (norm_title(mv["title"]), norm_title(c.get("orig", ""))) if len(t) >= 5 or " " in t}
            out.append((mv, titles, {p: skel_latin(p) for p in parts}))
        self._prepped, self._prep_sig = out, sig
        return out

    def guess(self, info: dict, movies: list[dict]) -> tuple[list[dict], bool]:
        """(the movies this text most likely belongs to, sure enough to save it without asking?)"""
        text, end = info.get("text"), int(info.get("end") or 0)
        if not text or not movies:
            return [], False
        lines = spoken(text)
        if len(lines) < 20:
            return [], False
        edge = " " + " ".join(norm_title(x) for x in lines[:15] + lines[-15:]) + " "
        words = [w for ln in lines for w in WORD.findall(ln)]
        latin = [w for w in words if not ARABIC.search(w)]
        arabic = Counter(skel_arabic(w) for w in words if ARABIC.search(w))
        caps, low = Counter(w for w in latin if w[:1].isupper()), Counter(w.lower() for w in latin)
        persian = len(latin) < len(words) * 0.4
        scored = []
        for mv, titles, parts in self._prep(movies):
            dur = int(mv.get("duration") or 0)
            if end and dur > 600000 and not (dur * 0.6 <= end <= dur * 1.065):
                continue                                     # can't be this film: the lengths don't match
            title = any(f" {t} " in edge for t in titles)
            hits = 0
            for p, sk in parts.items():
                if persian:
                    n = arabic.get(sk, 0)
                    if (len(sk) >= 3 and n >= 2) or (len(sk) == 2 and len(p) >= 4 and n >= 3):   # "Ryota" is only R-T
                        hits += 1
                elif caps.get(p, 0) >= 2 and caps[p] >= 0.8 * low.get(p.lower(), 0):   # "Will" the name, not "will"
                    hits += 1
            if title or hits:
                scored.append((hits + (4 if title else 0), title, hits, mv))
        if not scored:
            return [], False
        scored.sort(key=lambda x: -x[0])
        best, second = scored[0], (scored[1][0] if len(scored) > 1 else 0)
        margin = 3 if persian else 2                       # Persian/Arabic comparison is rougher: a clearer lead is needed
        sure = (best[1] and not (len(scored) > 1 and scored[1][1])) or (best[2] >= 3 and best[0] >= margin * second)
        out = [{"key": mv["rating_key"], "title": mv["title"], "year": str(mv.get("year") or ""),
                "score": round(min(0.99, 0.5 + 0.08 * s), 3), "by": "text"} for s, _, _, mv in scored[:5]]
        return out, bool(sure)
