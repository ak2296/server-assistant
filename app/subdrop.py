"""Subtitle inbox: drop subtitle files with any name into one folder; each one is matched to a movie in Plex,
saved next to it as <movie file>.<lang>.<ext> (so Plex picks it up) and Plex is asked to rescan that folder.

Light on purpose: one directory listing a minute, and matching only when a new file is there.
Files the app can't place with confidence go to "Not matched" and wait for the person to pick the movie.
"""
from __future__ import annotations

import difflib
import json
import logging
import os
import re
import shutil
import time
import zipfile
from pathlib import Path

from . import sevenzip

log = logging.getLogger("subdrop")

SUB_EXT = {".srt", ".ass", ".ssa", ".vtt", ".sub"}
ARCHIVE_EXT = {".zip", ".rar", ".7z"}
TEXT_EXT = {".srt", ".ass", ".ssa", ".vtt"}
DONE, UNMATCHED = "Done", "Not matched"
LANG_NAMES = {"fa": "Persian", "en": "English", "ar": "Arabic", "sv": "Swedish", "de": "German", "fr": "French", "es": "Spanish"}
SETTLE_SECONDS = 15          # a file still being copied is left alone this long
MAX_BYTES = 5_000_000

# words in a file name that say which language the subtitle is
LANG_WORDS = {
    "fa": {"fa", "fas", "per", "persian", "farsi", "parsi", "فارسی"},
    "en": {"en", "eng", "english"},
}
# release words: everything from the first of these on is not part of the title
JUNK = re.compile(r"\b(2160p|1080p|720p|480p|4k|uhd|bluray|blu ray|brrip|bdrip|webrip|web dl|webdl|web|hdtv|dvdrip|"
                  r"hdrip|x264|x265|h264|h265|hevc|aac|ac3|dts|remux|proper|repack|extended|unrated|imax|yify|yts|"
                  r"rarbg|subtitle|subtitles|subs?)\b")


def norm(s: str) -> str:
    s = s.lower().replace("&", " and ")
    s = re.sub(r"[\._\-\[\]\(\)\{\},:;!?'\"]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def parse_name(filename: str) -> tuple[str, str]:
    """(title words, year) guessed from a subtitle or video file name."""
    stem = Path(filename).stem
    n = norm(stem)
    for words in LANG_WORDS.values():          # drop language words at the end ("movie.fa", "movie persian")
        n = re.sub(r"(\s(%s))+$" % "|".join(re.escape(w) for w in words), "", n)
    year = ""
    # the last year that isn't at the very start ("2001 a space odyssey 1968": 2001 is the title)
    years = [m for m in re.finditer(r"\b(19[2-9]\d|20[0-4]\d)\b", n) if m.start() > 0]
    if years:
        year = years[-1].group(1)
        n = n[:years[-1].start()]
    j = JUNK.search(n)
    if j and j.start() > 0:
        n = n[:j.start()]
    return n.strip(), year


STOPWORDS = {   # very common short words: enough to tell Latin-script languages apart in a whole subtitle
    "en": {"the", "you", "and", "to", "is", "it", "that", "what", "of", "in", "me", "this", "i", "a", "don't", "your", "be", "we", "no"},
    "sv": {"och", "det", "att", "jag", "du", "inte", "är", "en", "på", "har", "vad", "som", "med", "för", "kan", "så", "han", "hon", "vi"},
    "de": {"und", "der", "die", "das", "ich", "nicht", "ist", "du", "sie", "es", "was", "ein", "zu", "wir", "mit", "mir", "ja"},
    "fr": {"le", "la", "les", "et", "je", "tu", "vous", "pas", "est", "que", "un", "une", "de", "ce", "il", "ne", "qui"},
    "es": {"el", "la", "que", "de", "y", "no", "es", "en", "lo", "un", "por", "qué", "me", "se", "los", "con", "una"},
}
PERSIAN_ONLY = set("پچژگ")      # letters Persian has and Arabic doesn't


def _script_arabic(c: str) -> bool:
    return "\u0600" <= c <= "\u06ff" or "\ufb50" <= c <= "\ufdff" or "\ufe70" <= c <= "\ufeff"


def guess_lang(text: str) -> str:
    """The language of a subtitle from its text: 'fa', 'ar', 'en', 'sv', 'de', 'fr', 'es', or '' when it can't tell."""
    sample = text[:60000]
    letters = [c for c in sample if c.isalpha()]
    if not letters:
        return ""
    arabic = [c for c in letters if _script_arabic(c)]
    if len(arabic) / len(letters) > 0.15:          # Persian or Arabic script (tags and names in Latin don't matter)
        return "fa" if sum(1 for c in arabic if c in PERSIAN_ONLY) >= 3 else "ar"
    words = re.findall(r"[^\W\d_]+(?:'[^\W\d_]+)?", re.sub(r"<[^>]*>|\{[^}]*\}", " ", sample).lower())
    if len(words) < 30:
        return ""
    score = {l: sum(1 for w in words if w in ws) / len(words) for l, ws in STOPWORDS.items()}
    best = max(score, key=score.get)
    return best if score[best] > 0.08 else ""


def lang_from_name(filename: str) -> str:
    """A language named at the END of a file name ("Movie.2010.fa.srt", "Movie Farsi.srt").
    Words inside the title don't count: "En man som heter Ove" is not English."""
    toks = norm(Path(filename).stem).split()
    for i in range(len(toks) - 1, max(len(toks) - 4, 0), -1):   # the last three words, never the first one
        for lang, ws in LANG_WORDS.items():
            if toks[i] in ws:
                return lang
    return ""


def detect_lang(filename: str, data: bytes) -> str:
    """What the text is wins; the file name only decides when the text can't (a picture-based .sub, too little text)."""
    return guess_lang(decode(data)) or lang_from_name(filename) or "en"


def decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-16"):
        try:
            t = data.decode(enc)
            if enc == "utf-16" and not data[:2] in (b"\xff\xfe", b"\xfe\xff"):
                continue
            return t
        except UnicodeDecodeError:
            continue
    try:
        return data.decode("cp1256")           # old Persian/Arabic subtitles
    except UnicodeDecodeError:
        return data.decode("latin-1")


def to_utf8(data: bytes, ext: str) -> bytes:
    """Text subtitles are saved as UTF-8 so Persian shows correctly in Plex; other formats are kept as they are."""
    if ext not in TEXT_EXT:
        return data
    return decode(data).encode("utf-8")


class SubDrop:
    def __init__(self, db, plex, data_dir: Path, cfg: dict):
        self.db, self.plex, self.cfg = db, plex, cfg
        self.data_dir = Path(data_dir)
        self.log_path = self.data_dir / "subtitle_inbox.json"
        try:
            self.recent = json.loads(self.log_path.read_text(encoding="utf-8"))
        except Exception:
            self.recent = []

    # ---------------------------------------------------------------- folders
    def folder(self) -> Path:
        f = str(self.cfg["subtitles"].get("drop_folder") or "").strip()
        return Path(f) if f else self.data_dir / "Subtitle inbox"

    def _ensure(self) -> Path | None:
        f = self.folder()
        try:
            f.mkdir(parents=True, exist_ok=True)
            return f
        except OSError as e:
            log.info("Subtitle inbox %s can't be used: %s", f, e)
            return None

    # ---------------------------------------------------------------- matching
    def movies(self) -> list[dict]:
        return [dict(r) for r in self.db.query("SELECT rating_key, title, year, path, langs FROM movie_subs") if r["path"]]

    def _names(self, movies: list[dict]) -> list[tuple[dict, list[str], str]]:
        """Each movie's names to compare with (Plex title, file name, folder name), worked out once per movie list."""
        sig = (len(movies), movies[0]["rating_key"] if movies else "", movies[-1]["rating_key"] if movies else "")
        if getattr(self, "_names_sig", None) != sig:
            out = []
            for mv in movies:
                path = Path(mv["path"])
                t2, y2 = parse_name(path.name)            # the movie's file name
                t3, y3 = parse_name(path.parent.name)     # and its folder ("3-Iron (2004)" while the file is "Bin-jip.mkv")
                names = sorted({norm(mv["title"] or ""), t2, t3} - {""})
                out.append((mv, names, str(mv.get("year") or y2 or y3 or "")))
            self._names_cache, self._names_sig = out, sig
        return self._names_cache

    def candidates(self, filename: str, movies: list[dict] | None = None, n: int = 3) -> list[dict]:
        title, year = parse_name(filename)
        if not title:
            return []
        out = []
        flat = title.replace(" ", "")
        sm, smf = difflib.SequenceMatcher(None), difflib.SequenceMatcher(None)
        sm.set_seq2(title)
        smf.set_seq2(flat)
        for mv, names, my in self._names(movies if movies is not None else self.movies()):
            score = 0.0
            for t in names:
                sm.set_seq1(t)
                if sm.real_quick_ratio() > score and sm.quick_ratio() > score:   # cheap upper bounds first
                    score = max(score, sm.ratio())
                smf.set_seq1(t.replace(" ", ""))                                  # "3iron" = "3 iron"
                if smf.real_quick_ratio() > score and smf.quick_ratio() > score:
                    score = max(score, smf.ratio())
            if year and my:
                gap = abs(int(year) - int(my)) if year.isdigit() and my.isdigit() else 99
                score = score + 0.1 if gap == 0 else score - 0.05 if gap == 1 else score * 0.6   # a year off: festival vs release
            out.append({"key": mv["rating_key"], "title": mv["title"], "year": my, "score": round(min(score, 1.0), 3)})
        out.sort(key=lambda x: -x["score"])
        return out[:n]

    @staticmethod
    def confident(c: list[dict]) -> bool:
        if not c or c[0]["score"] < 0.82:
            return False
        return len(c) == 1 or c[0]["score"] - c[1]["score"] >= 0.08

    # ---------------------------------------------------------------- placing
    @staticmethod
    def fits(data: bytes, ext: str, duration_ms: int, strict: bool = True) -> tuple[bytes, str]:
        """Is this really a subtitle for this movie? Compares when its last line is with how long the movie is.
        Returns (data to save, note). A subtitle a few percent too long (made for another frame rate) is retimed.
        Raises ValueError when it clearly belongs to another version or another film (only when strict)."""
        if ext not in TEXT_EXT:
            return data, ""
        from .subcheck import FPS, fmt, last_time_ms, scale_srt   # here, so the two modules don't import each other at start
        text = decode(data)
        end = last_time_ms(text)
        if not end:
            raise ValueError("This file has no subtitle timings in it, so it isn't a subtitle.")
        if duration_ms < 600000:
            return data, ""                      # the movie's length isn't known: nothing to compare
        if duration_ms + 60000 < end <= duration_ms * 1.065:
            fixed = scale_srt(text, 1 / FPS)
            return fixed.encode("utf-8"), f"retimed for the movie's frame rate (it ran to {fmt(end)}, the movie is {fmt(duration_ms)})"
        if strict and end > duration_ms * 1.065:
            raise ValueError(f"Doesn't fit this movie: it runs to {fmt(end)} but the movie is {fmt(duration_ms)} long. "
                             "It's probably for another version or another film.")
        if strict and end < duration_ms * 0.6:
            raise ValueError(f"Doesn't fit this movie: the last line is at {fmt(end)} but the movie is {fmt(duration_ms)} long. "
                             "It may be only one part (CD1) or for another film.")
        return data, ""

    def place(self, src: Path, key: str, lang: str, strict: bool = True) -> str:
        """Save src next to the movie as <movie>.<lang><ext>. Returns the new file name. Raises ValueError with a
        message for the person when it can't. strict: refuse subtitles whose length doesn't fit the movie
        (off when the person picked the movie themselves)."""
        rows = self.db.query("SELECT * FROM movie_subs WHERE rating_key=?", (key,))
        if not rows or not rows[0]["path"]:
            raise ValueError("That movie isn't in the list any more.")
        video = Path(rows[0]["path"])
        if not video.parent.is_dir():
            raise ValueError(f"The movie's folder isn't reachable: {video.parent}")
        ext = src.suffix.lower()
        dest = video.with_name(f"{video.stem}.{lang}{ext}")
        if dest.exists():
            raise ValueError(f"{video.name} already has a {LANG_NAMES.get(lang, lang)} subtitle; it was not replaced.")
        data, note = self.fits(src.read_bytes(), ext, int(rows[0]["duration"] or 0), strict)
        dest.write_bytes(to_utf8(data, ext))
        self.db.log_subtitle(video, lang, "downloaded", "from the subtitle inbox" + (f", {note}" if note else ""))
        langs = [x for x in (rows[0]["langs"] or "").split(",") if x] + [lang]
        self.db.execute("UPDATE movie_subs SET langs=? WHERE rating_key=?", (",".join(sorted(set(langs))), key))
        try:
            self.plex.scan_path(video.parent)
        except Exception as e:
            log.info("Plex rescan after placing a subtitle failed: %s", e)
        return dest.name + (f" ({note})" if note else "")

    def _note(self, entry: dict):
        entry["at"] = time.strftime("%Y-%m-%d %H:%M")
        self.recent = [entry] + [r for r in self.recent if r.get("file") != entry.get("file")][:49]
        try:
            self.log_path.write_text(json.dumps(self.recent, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass

    @staticmethod
    def _move(src: Path, folder: Path) -> Path:
        folder.mkdir(exist_ok=True)
        dest = folder / src.name
        i = 1
        while dest.exists():
            dest = folder / f"{src.stem} ({i}){src.suffix}"
            i += 1
        shutil.move(str(src), str(dest))
        return dest

    def _take_subs(self, folder: Path, inbox: Path):
        for f in folder.rglob("*"):
            if f.is_file() and f.suffix.lower() in SUB_EXT and 0 < f.stat().st_size <= MAX_BYTES:
                out = inbox / f.name
                if out.exists():
                    out = inbox / f"{out.stem} ({int(time.time())}){out.suffix}"
                shutil.copyfile(f, out)

    def _open_folders(self, inbox: Path, now: float):
        """A folder dropped into the inbox (an unpacked download such as "After.the.Storm.2016.Subjoo"): take its
        subtitles and archives out, then put the folder in Done. A subtitle inside with a name that says nothing
        ("Subjoo.srt") is renamed after the folder, which usually names the movie."""
        movies = None
        for d in inbox.iterdir():
            if not d.is_dir() or d.name in (DONE, UNMATCHED) or d.name.startswith("."):
                continue
            try:
                inside = [f for f in d.rglob("*") if f.is_file()]
                if not inside or any(now - f.stat().st_mtime < SETTLE_SECONDS for f in inside):
                    continue      # empty, or still being copied
                if movies is None:
                    movies = self.movies()
                took = 0
                for f in inside:
                    ext = f.suffix.lower()
                    if ext not in SUB_EXT and ext not in ARCHIVE_EXT:
                        continue
                    if ext in SUB_EXT and not (0 < f.stat().st_size <= MAX_BYTES):
                        continue
                    name = f.name
                    if ext in SUB_EXT and not self.confident(self.candidates(f.name, movies)) \
                            and self.confident(self.candidates(d.name + ext, movies)):
                        name = d.name + ext
                    out = inbox / name
                    if out.exists():
                        out = inbox / f"{out.stem} ({int(time.time())}){out.suffix}"
                    shutil.copyfile(f, out)
                    os.utime(out, (now - SETTLE_SECONDS - 1, now - SETTLE_SECONDS - 1))   # ready to be matched now
                    took += 1
                self._move(d, inbox / DONE)
                if not took:
                    self._note({"file": d.name, "ok": False, "message": "This folder had no subtitle file in it."})
            except OSError as e:
                log.info("Subtitle inbox folder %s: %s", d.name, e)

    def _unpack(self, a: Path, inbox: Path):
        """Subtitles often come zipped or as .rar: take the subtitle files out, then put the archive in Done.
        .zip is opened directly; .rar and .7z need 7-Zip, which is fetched once the first time one shows up."""
        if a.suffix.lower() == ".zip":
            try:
                with zipfile.ZipFile(a) as zf:
                    for info in zf.infolist():
                        name = Path(info.filename).name
                        if Path(name).suffix.lower() in SUB_EXT and 0 < info.file_size <= MAX_BYTES:
                            out = inbox / name
                            if out.exists():
                                out = inbox / f"{out.stem} ({int(time.time())}){out.suffix}"
                            out.write_bytes(zf.read(info))
                self._move(a, inbox / DONE)
                return
            except (zipfile.BadZipFile, OSError) as e:
                log.info("Couldn't open %s as a zip (%s), trying 7-Zip", a.name, e)
        exe = sevenzip.ensure(self.data_dir)
        if not exe:
            self._move(a, inbox / UNMATCHED)
            self._note({"file": a.name, "ok": False, "message": "This archive needs 7-Zip, which couldn't be set up. Unpack it yourself and drop the subtitle in."})
            return
        tmp = self.data_dir / "tmp-subtitle-archive"
        shutil.rmtree(tmp, ignore_errors=True)
        ok = sevenzip.extract(exe, a, tmp)
        found = ok and any(f.suffix.lower() in SUB_EXT for f in tmp.rglob("*"))
        if found:
            self._take_subs(tmp, inbox)
            self._move(a, inbox / DONE)
        else:
            self._move(a, inbox / UNMATCHED)
            self._note({"file": a.name, "ok": False, "message": "No subtitle file found inside (or the archive is damaged or has a password)."})
        shutil.rmtree(tmp, ignore_errors=True)

    def run(self) -> int:
        """One look at the inbox. Returns how many subtitles were placed."""
        inbox = self._ensure()
        if inbox is None:
            return 0
        now = time.time()
        self._open_folders(inbox, now)
        files = [p for p in inbox.iterdir() if p.is_file() and now - p.stat().st_mtime > SETTLE_SECONDS]
        archives = [p for p in files if p.suffix.lower() in ARCHIVE_EXT]
        for z in archives:
            self._unpack(z, inbox)
        if archives:
            files = [p for p in inbox.iterdir() if p.is_file() and p.suffix.lower() not in ARCHIVE_EXT]
        subs = [p for p in files if p.suffix.lower() in SUB_EXT]
        if not subs:
            return 0
        movies = self.movies()
        placed = 0
        for p in subs:
            try:
                if p.stat().st_size > MAX_BYTES:
                    self._move(p, inbox / UNMATCHED)
                    self._note({"file": p.name, "ok": False, "message": "Too big for a subtitle file."})
                    continue
                lang = detect_lang(p.name, p.read_bytes())
                c = self.candidates(p.name, movies)
                if self.confident(c):
                    try:
                        saved = self.place(p, c[0]["key"], lang)
                        self._move(p, inbox / DONE)
                        self._note({"file": p.name, "ok": True, "lang": lang, "movie": c[0]["title"], "year": c[0]["year"],
                                    "message": f"Saved as {saved}"})
                        placed += 1
                        continue
                    except ValueError as e:
                        misfit = str(e).startswith("Doesn't fit")
                        self._move(p, inbox / (UNMATCHED if misfit else DONE))   # a misfit waits: maybe it's for another movie
                        self._note({"file": p.name, "ok": False, "lang": lang, "movie": c[0]["title"],
                                    "message": str(e) + (" Pick the right movie below, or discard it." if misfit else "")})
                        continue
                self._move(p, inbox / UNMATCHED)
                self._note({"file": p.name, "ok": False, "lang": lang,
                            "message": "Couldn't tell which movie this is. Pick it below." if movies else
                            "No movie list yet: Plex hasn't been scanned. Pick the movie once it is."})
            except OSError as e:
                log.info("Subtitle inbox: %s: %s", p.name, e)
        self._tidy(inbox / DONE)
        return placed

    @staticmethod
    def _tidy(done: Path, days: int = 30):
        if not done.is_dir():
            return
        cut = time.time() - days * 86400
        for p in done.iterdir():
            try:
                if p.stat().st_mtime < cut:
                    if p.is_file():
                        p.unlink()
                    elif p.is_dir():
                        shutil.rmtree(p, ignore_errors=True)
            except OSError:
                pass

    # ---------------------------------------------------------------- for the page
    def waiting_count(self) -> int:
        um = self.folder() / UNMATCHED
        try:
            return sum(1 for p in um.iterdir() if p.is_file() and p.suffix.lower() in SUB_EXT) if um.is_dir() else 0
        except OSError:
            return 0

    def waiting(self) -> list[dict]:
        """Files in "Not matched", each with the movies it most likely belongs to. A file's language and suggestions
        are worked out once and kept until the file or the movie list changes (the page asks every few seconds)."""
        um = self.folder() / UNMATCHED
        if not um.is_dir():
            return []
        movies = None
        cache = getattr(self, "_wait_cache", {})
        fresh = {}
        out = []
        for p in sorted(um.iterdir(), key=lambda x: -x.stat().st_mtime)[:40]:
            if p.is_file() and p.suffix.lower() in SUB_EXT:
                st = p.stat()
                if movies is None:
                    movies = self.movies()
                k = (p.name, st.st_mtime, st.st_size, len(movies))
                if k not in cache:
                    try:
                        lang = detect_lang(p.name, p.read_bytes())
                    except OSError:
                        lang = "en"
                    cache[k] = {"file": p.name, "lang": lang, "suggest": self.candidates(p.name, movies, 5)}
                fresh[k] = cache[k]
                why = next((r.get("message", "") for r in self.recent if r.get("file") == p.name and not r.get("ok")), "")
                out.append({**cache[k], "why": why})
        self._wait_cache = fresh
        return out

    def assign(self, file: str, key: str, lang: str, force: bool = False) -> str:
        """The person picked the movie. The subtitle is still checked against it (timings, length);
        force = they saw why it doesn't seem to fit and want it saved anyway."""
        p = self.folder() / UNMATCHED / Path(file).name
        if not p.is_file():
            raise ValueError("That file isn't waiting any more.")
        saved = self.place(p, key, lang, strict=not force)
        self._move(p, self.folder() / DONE)
        mv = self.db.query("SELECT title, year FROM movie_subs WHERE rating_key=?", (key,))
        self._note({"file": p.name, "ok": True, "lang": lang, "movie": mv[0]["title"] if mv else "",
                    "message": f"Saved as {saved}"})
        return saved

    def discard(self, file: str):
        p = self.folder() / UNMATCHED / Path(file).name
        if p.is_file():
            self._move(p, self.folder() / DONE)

    def add_upload(self, name: str, data: bytes):
        inbox = self._ensure()
        if inbox is None:
            raise ValueError(f"The subtitle inbox folder can't be used: {self.folder()}")
        name = Path(name or "subtitle.srt").name
        if Path(name).suffix.lower() not in SUB_EXT | ARCHIVE_EXT:
            raise ValueError("Choose subtitle files (.srt, .ass, .vtt, .sub) or a .zip / .rar / .7z of them.")
        out = inbox / name
        if out.exists():
            out = inbox / f"{out.stem} ({int(time.time())}){out.suffix}"
        out.write_bytes(data)
        # backdate so the next run picks it up without waiting for SETTLE_SECONDS
        t = time.time() - SETTLE_SECONDS - 1
        os.utime(out, (t, t))
