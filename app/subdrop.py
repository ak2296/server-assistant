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
from .subcontent import ContentMatch

log = logging.getLogger("subdrop")

SUB_EXT = {".srt", ".ass", ".ssa", ".vtt", ".smi", ".sub", ".txt", ".idx"}   # .txt only counts when it holds subtitles
ARCHIVE_EXT = {".zip", ".rar", ".7z"}
TEXT_EXT = {".srt", ".ass", ".ssa", ".vtt", ".smi"}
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
    """Text of a subtitle whatever it was saved as: UTF-8, UTF-16 (with or without its marker), or the old
    Windows encodings (Persian/Arabic 1256, then Western)."""
    if data[:3] == b"\xef\xbb\xbf":
        return data[3:].decode("utf-8", errors="replace")
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", errors="replace")
    head = data[:4000]
    if head.count(b"\x00") > len(head) // 4:      # UTF-16 saved without its marker
        odd = head[1::2].count(b"\x00")
        return data.decode("utf-16-le" if odd > head[0::2].count(b"\x00") else "utf-16-be", errors="replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        return data.decode("cp1256")           # old Persian/Arabic subtitles
    except UnicodeDecodeError:
        return data.decode("latin-1")


def to_utf8(data: bytes, ext: str) -> bytes:
    """Text subtitles are saved as UTF-8 so Persian shows correctly in Plex; other formats are kept as they are."""
    if ext not in TEXT_EXT:
        return data
    return decode(data).encode("utf-8")


MICRODVD = re.compile(r"^\{(\d+)\}\{(\d*)\}(.*)$")
SRT_TIME = re.compile(r"\d{1,2}:\d{2}:\d{2}[,.]\d{1,3}\s*-->\s*\d{1,2}:\d{2}:\d{2}[,.]\d{1,3}")
IDX_TIME = re.compile(r"timestamp:\s*(\d+):(\d{2}):(\d{2}):(\d{3})")
IDX_LANG = re.compile(r"^id:\s*([a-z]{2,3})\b", re.M)
FPS_CHOICES = (23.976, 24.0, 25.0, 29.97)


def _srt_time(ms: int) -> str:
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"


def microdvd_to_srt(text: str, duration_ms: int = 0) -> tuple[str, float]:
    """MicroDVD ("{1025}{1100}Hello|there", counted in video frames) to SRT. The frame rate is taken from the file
    when it says so ({1}{1}23.976), otherwise the one that makes it end closest to the movie's length."""
    rows = []
    fps = 0.0
    for line in text.splitlines():
        m = MICRODVD.match(line.strip())
        if not m:
            continue
        a, b, t = int(m.group(1)), int(m.group(2) or 0), m.group(3)
        if a in (0, 1) and b in (0, 1) and re.fullmatch(r"\d{2}(\.\d+)?", t.strip()):
            fps = float(t.strip())
            continue
        rows.append((a, b or a + 50, re.sub(r"\{[^}]*\}", "", t).replace("|", "\n").strip()))
    if not rows:
        return "", 0.0
    if not fps:
        last = max(b for _, b, _ in rows)
        fps = min(FPS_CHOICES, key=lambda f: abs(last / f * 1000 - duration_ms)) if duration_ms > 600000 else 23.976
    out = [f"{i}\n{_srt_time(int(a / fps * 1000))} --> {_srt_time(int(b / fps * 1000))}\n{t}\n" for i, (a, b, t) in enumerate(rows, 1)]
    return "\n".join(out), fps


MPL2 = re.compile(r"^\[(\d+)\]\[(\d*)\](.*)$")
TMPLAYER = re.compile(r"^(\d{1,2}):(\d{2}):(\d{2})[:=](.*)$")


def mpl2_to_srt(text: str) -> str:
    """MPL2 ("[123][145]Hello|there", in tenths of a second) to SRT."""
    rows = []
    for line in text.splitlines():
        m = MPL2.match(line.strip())
        if m:
            a = int(m.group(1)) * 100
            b = int(m.group(2)) * 100 if m.group(2) else a + 3000
            rows.append((a, b, m.group(3).lstrip("/").replace("|", "\n").strip()))
    return "\n".join(f"{i}\n{_srt_time(a)} --> {_srt_time(b)}\n{t}\n" for i, (a, b, t) in enumerate(rows, 1))


def tmplayer_to_srt(text: str) -> str:
    """TMPlayer ("00:01:02:Hello|there": only a start time; each line lasts until the next, at most 5 s) to SRT."""
    rows = []
    for line in text.splitlines():
        m = TMPLAYER.match(line.strip())
        if m and m.group(4).strip():
            rows.append((((int(m.group(1)) * 60 + int(m.group(2))) * 60 + int(m.group(3))) * 1000, m.group(4).replace("|", "\n").strip()))
    out = []
    for i, (a, t) in enumerate(rows):
        nxt = rows[i + 1][0] if i + 1 < len(rows) else a + 4000
        out.append(f"{i + 1}\n{_srt_time(a)} --> {_srt_time(max(a + 500, min(nxt - 100, a + 5000)))}\n{t}\n")
    return "\n".join(out)


def read_sub(f: Path, duration_ms: int = 0) -> dict | None:
    """What a file really is, ready to save next to a movie:
    {"ext": the type to save as, "data": bytes, "text": its text (None for picture subtitles), "end": last line in ms,
     "lang": a language the file itself names (VobSub .idx), "pair": the .sub that goes with an .idx, "note": ...}
    Plex reads .srt, .ass/.ssa, .vtt, .smi and .idx+.sub. Anything else is converted to .srt: a .txt holding SRT,
    MicroDVD, MPL2 or TMPlayer subtitles, and a text .sub (MicroDVD). A picture .sub goes with its .idx (both are
    saved). None when it isn't a subtitle at all (a readme .txt, a picture .sub without its .idx)."""
    from .subcheck import last_time_ms
    ext = f.suffix.lower()
    data = f.read_bytes()
    if ext == ".idx":
        text = decode(data)
        pair = f.with_suffix(".sub")
        if not pair.exists():
            pair = next((x for x in f.parent.iterdir() if x.stem == f.stem and x.suffix.lower() == ".sub"), None)
        if not pair:
            return None
        times = IDX_TIME.findall(text)
        end = max(((int(h) * 60 + int(m)) * 60 + int(sec)) * 1000 + int(ms) for h, m, sec, ms in times) if times else 0
        langs = IDX_LANG.findall(text)
        return {"ext": ".idx", "data": data, "text": None, "end": end, "lang": langs[0] if langs else "", "pair": pair, "note": ""}
    if ext == ".sub" and any(x.stem == f.stem and x.suffix.lower() == ".idx" for x in f.parent.iterdir()):
        return None                          # the picture half of an .idx pair: handled with its .idx
    text = decode(data)
    if ext in (".srt", ".vtt", ".ass", ".ssa", ".smi") and last_time_ms(text):
        return {"ext": ext, "data": data, "text": text, "end": last_time_ms(text), "lang": "", "pair": None, "note": ""}
    if ext in (".txt", ".sub", ".srt", ".vtt"):      # what's inside decides, not the name
        if SRT_TIME.search(text):
            return {"ext": ".srt", "data": text.encode("utf-8"), "text": text, "end": last_time_ms(text), "lang": "", "pair": None,
                    "note": f"was a {ext} file" if ext != ".srt" else ""}
        if "Dialogue:" in text and "[Events]" in text:
            return {"ext": ".ass", "data": text.encode("utf-8"), "text": text, "end": last_time_ms(text), "lang": "", "pair": None,
                    "note": "an .ass subtitle inside"}
        srt, fps = microdvd_to_srt(text, duration_ms)
        note = f"converted from MicroDVD at {fps:g} fps"
        lines = [l.strip() for l in text.splitlines() if l.strip()][:80]
        if not srt and sum(1 for l in lines if MPL2.match(l)) > len(lines) / 2:
            srt, note = mpl2_to_srt(text), "converted from MPL2"
        if not srt and sum(1 for l in lines if TMPLAYER.match(l)) > len(lines) / 2:
            srt, note = tmplayer_to_srt(text), "converted from TMPlayer"
        if srt:      # Plex can't read these formats: saved as .srt, which it can
            return {"ext": ".srt", "data": srt.encode("utf-8"), "text": srt, "end": last_time_ms(srt), "lang": "", "pair": None, "note": note}
        if ext in (".txt", ".sub"):
            return None
    # a subtitle type Plex reads whose timings couldn't be read: still offered, the length check then says why
    return {"ext": ext, "data": data, "text": text, "end": last_time_ms(text), "lang": "", "pair": None, "note": ""}


LANG_ALIASES = {"fa": ("fa", "fas", "per", "persian", "farsi"), "en": ("en", "eng", "english"), "sv": ("sv", "swe"), "de": ("de", "ger", "deu"),
                "fr": ("fr", "fre", "fra"), "es": ("es", "spa"), "ar": ("ar", "ara")}


def glob_escape(name: str) -> str:
    return re.sub(r"([\[\]*?])", r"[\1]", name)


def fingerprint(data: bytes, text: str | None) -> str:
    """Two subtitles are "the same" when their text is the same, whatever the encoding, line endings or spacing."""
    import hashlib
    if text is None:
        return hashlib.sha1(data).hexdigest()
    words = []
    for line in text.splitlines():           # only what is said: no numbers, timings, styles or tags
        line = line.strip()
        if not line or line.isdigit() or SRT_TIME.search(line) or line.startswith(("WEBVTT", "[", "Style:", "Format:", ";")):
            continue
        if line.startswith("Dialogue:"):
            line = line.split(",", 9)[-1]
        elif ":" in line.split(" ")[0] and not line.startswith("Dialogue"):
            if re.match(r"^[A-Za-z]+:", line):   # other ASS header lines
                continue
        words.append(re.sub(r"\{[^}]*\}|<[^>]*>|\\N", " ", line))
    return hashlib.sha1(re.sub(r"\W+", "", " ".join(words)).lower().encode("utf-8")).hexdigest()


def sub_lang(f: Path, info: dict | None = None) -> tuple[str, bool]:
    """(language, read from the content?) for any subtitle file, picture ones included (their .idx names it)."""
    try:
        info = info or read_sub(f)
    except OSError:
        info = None
    if info and info.get("text"):
        g = guess_lang(info["text"])
        if g:
            return g, True
    if info and info.get("lang"):
        code = info["lang"]
        code = {"per": "fa", "fas": "fa", "eng": "en", "swe": "sv", "ger": "de", "fre": "fr", "spa": "es", "ara": "ar"}.get(code, code)
        return code, True
    return lang_from_name(f.name) or "en", False


class SubDrop:
    def __init__(self, db, plex, data_dir: Path, cfg: dict):
        self.db, self.plex, self.cfg = db, plex, cfg
        self.data_dir = Path(data_dir)
        self.log_path = self.data_dir / "subtitle_inbox.json"
        try:
            self.recent = json.loads(self.log_path.read_text(encoding="utf-8"))
        except Exception:
            self.recent = []
        # where each file came from: the folder or archive it was in ("After.the.Storm.2016.Subjoo" for "1.srt")
        self.handled_path = self.data_dir / "subtitle_inbox_handled.json"   # files in a folder already dealt with
        try:
            self.handled = set(json.loads(self.handled_path.read_text(encoding="utf-8")))
        except Exception:
            self.handled = set()
        self.content = ContentMatch(db, plex, self.data_dir)    # which movie, read from the subtitle's own text
        self._text_tried: dict[str, int] = {}
        self.origin_path = self.data_dir / "subtitle_inbox_origins.json"
        try:
            self.origins = json.loads(self.origin_path.read_text(encoding="utf-8"))
        except Exception:
            self.origins = {}

    def _set_origin(self, name: str, origin: str):
        if origin:
            self.origins[name] = origin
        else:
            self.origins.pop(name, None)
        if len(self.origins) > 2000:
            self.origins = dict(list(self.origins.items())[-1000:])
        try:
            self.origin_path.write_text(json.dumps(self.origins, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass

    def origin(self, p: Path) -> str:
        """The folder or archive name a file came out of. Files taken out by 1.5.44 have no note: their folder is
        found in Done by the file's content."""
        o = self.origins.get(p.name)
        if o is not None:
            return o
        done = self.folder() / DONE
        try:
            size, data = p.stat().st_size, None
            for d in done.iterdir() if done.is_dir() else []:
                if not d.is_dir():
                    continue
                for f in d.rglob("*"):
                    if f.is_file() and f.suffix.lower() in SUB_EXT and f.stat().st_size == size:
                        data = data if data is not None else p.read_bytes()
                        if f.read_bytes() == data:
                            self._set_origin(p.name, d.name)
                            return d.name
        except OSError:
            pass
        self.origins[p.name] = ""      # looked: nothing (not saved to disk, so a later folder can still be found)
        return ""

    def _mark(self, label: str):
        self.handled.add(label)
        if len(self.handled) > 3000:
            self.handled = set(list(self.handled)[-1500:])
        try:
            self.handled_path.write_text(json.dumps(sorted(self.handled), ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass

    def wanted_langs(self) -> list[str]:
        return [l for l in (self.cfg["subtitles"].get("languages") or []) if l]

    def match(self, p: Path, movies: list[dict], n: int = 3) -> list[dict]:
        """Movies this file most likely belongs to, from its own name and the folder/archive it came in."""
        best = self.candidates(p.name, movies, n)
        o = self.origin(p)
        if o:
            c2 = self.candidates(o + p.suffix, movies, n)
            if c2 and (not best or c2[0]["score"] > best[0]["score"]):
                best = c2
        return best

    def by_text(self, f: Path, movies: list[dict]) -> tuple[list[dict], bool]:
        """When the names say nothing: the movie read from the subtitle's text (title in the credits, character
        names, length)."""
        try:
            info = read_sub(f)
        except OSError:
            return [], False
        return self.content.guess(info or {}, movies)

    def _sure(self, f: Path, c: list[dict], movies: list[dict]) -> list[dict] | None:
        """The movie to save f for without asking, from its name or else its text; None = ask."""
        if self.confident(c):
            return c
        t, sure = self.by_text(f, movies)
        return t if sure else None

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
        return [dict(r) for r in self.db.query("SELECT rating_key, title, year, path, langs, duration FROM movie_subs") if r["path"]]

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
            raise ValueError("No subtitle timings could be read in this file (it may be damaged, empty, or a web page saved "
                             "with a subtitle name).")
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
        dur = int(rows[0]["duration"] or 0)
        info = read_sub(src, dur)
        if not info:
            raise ValueError("This isn't a subtitle file (or it's a picture .sub without its .idx).")
        ext = info["ext"]
        # the same subtitle is never added twice; a different one is added next to it (Movie.2.fa.srt, Movie.3.fa.srt)
        mine = fingerprint(info["data"], info["text"])
        codes = LANG_ALIASES.get(lang, (lang,))
        for other in video.parent.glob(glob_escape(video.stem) + ".*"):
            parts = other.name[len(video.stem):].lower().split(".")
            if other.suffix.lower() in SUB_EXT and any(c in parts for c in codes):
                try:
                    oi = read_sub(other)
                except OSError:
                    oi = None
                if oi and fingerprint(oi["data"], oi["text"]) == mine:
                    raise ValueError(f"The same {LANG_NAMES.get(lang, lang)} subtitle is already next to {video.name}; not needed.")
        dest = video.with_name(f"{video.stem}.{lang}{ext}")
        n = 2
        while dest.exists() or (ext == ".idx" and dest.with_suffix(".sub").exists()):
            dest = video.with_name(f"{video.stem}.{n}.{lang}{ext}")
            n += 1
        if ext == ".idx":                        # picture subtitles: the .idx and its .sub go together, can't be retimed
            if strict and info["end"] and dur > 600000 and (info["end"] > dur * 1.065 or info["end"] < dur * 0.6):
                from .subcheck import fmt
                raise ValueError(f"Doesn't fit this movie: its last picture is at {fmt(info['end'])} but the movie is {fmt(dur)} long.")
            dest.write_bytes(info["data"])
            dest.with_suffix(".sub").write_bytes(info["pair"].read_bytes())
            note = "picture subtitle (.idx + .sub)"
        else:
            data, note = self.fits(info["data"], ext, dur, strict)
            note = ", ".join(x for x in (info["note"], note) if x)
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
            dest = folder / f"{src.stem} ({i}){src.suffix}" if src.is_file() else folder / f"{src.name} ({i})"
            i += 1
        shutil.move(str(src), str(dest))
        try:
            os.utime(dest)        # the 30 days in Done count from now, not from when the file was downloaded
        except OSError:
            pass
        return dest

    def _unpack(self, a: Path, inbox: Path):
        """Subtitles often come zipped or as .rar: unpack into a folder named after the archive (so "1.srt" still
        sits in "After.the.Storm.2016.Subjoo"), then put the archive in Done. The folder is then read like any
        folder you drop in. .zip is opened directly; .rar and .7z need 7-Zip, fetched the first time one shows up."""
        dest = inbox / a.stem
        i = 1
        while dest.exists():
            dest = inbox / f"{a.stem} ({i})"
            i += 1
        ok = False
        if a.suffix.lower() == ".zip":
            try:
                with zipfile.ZipFile(a) as zf:
                    for info in zf.infolist():
                        rel = Path(info.filename)
                        if rel.suffix.lower() in SUB_EXT and 0 < info.file_size <= MAX_BYTES and ".." not in rel.parts:
                            out = dest / rel
                            out.parent.mkdir(parents=True, exist_ok=True)
                            out.write_bytes(zf.read(info))
                            ok = True
                self._move(a, inbox / DONE)
                if not ok:
                    self._note({"file": a.name, "ok": False, "message": "No subtitle file found inside."})
                return
            except (zipfile.BadZipFile, OSError) as e:
                log.info("Couldn't open %s as a zip (%s), trying 7-Zip", a.name, e)
        exe = sevenzip.ensure(self.data_dir)
        if not exe:
            self._move(a, inbox / UNMATCHED)
            self._note({"file": a.name, "ok": False, "message": "This archive needs 7-Zip, which couldn't be set up. Unpack it yourself and drop the folder in."})
            return
        ok = sevenzip.extract(exe, a, dest)
        if ok and any(f.suffix.lower() in SUB_EXT for f in dest.rglob("*")):
            self._move(a, inbox / DONE)
        else:
            shutil.rmtree(dest, ignore_errors=True)
            self._move(a, inbox / UNMATCHED)
            self._note({"file": a.name, "ok": False, "message": "No subtitle file found inside (or the archive is damaged or has a password)."})

    def _subs_in(self, d: Path) -> list[Path]:
        """Subtitle files in a folder. Whether a file is a subtitle is read once and remembered until it changes
        (the page and the background ask often; reading every file each time is too much for the server)."""
        out = []
        known = self.__dict__.setdefault("_is_sub", {})
        for f in sorted(d.rglob("*")):
            try:
                st = f.stat()
                if not (f.is_file() and f.suffix.lower() in SUB_EXT and 0 < st.st_size <= MAX_BYTES):
                    continue
                k = (str(f), st.st_mtime, st.st_size)
                if k not in known:
                    if len(known) > 5000:
                        known.clear()
                    known[k] = bool(read_sub(f))     # not a readme .txt, not the picture half of an .idx pair
                if known[k]:
                    out.append(f)
            except OSError:
                pass
        return out

    def _match_in(self, f: Path, top: Path, movies: list[dict], n: int = 3) -> list[dict]:
        """Movies a subtitle inside a folder belongs to: from its own name, its folder and the folders above it
        (up to the one you dropped), whichever is surest."""
        best = self.candidates(f.name, movies, n)
        d = f.parent
        while True:
            c2 = self.candidates(d.name + f.suffix, movies, n)
            if c2 and (not best or c2[0]["score"] > best[0]["score"]):
                best = c2
            if d == top or d.parent == d:
                break
            d = d.parent
        return best

    def _handle(self, groups: dict, rows: dict, label) -> tuple[int, list]:
        """Each movie + language once: the movie already has it → not needed; otherwise the file that fits the
        movie best is saved, the others are left. Returns (saved, files that need you)."""
        placed, need = 0, []
        for (key, lang), items in groups.items():
            mv = rows.get(key) or {}
            c = items[0][1]
            saved_any = False
            for f, _ in self._rank([f for f, _ in items], int(mv.get("duration") or 0)):
                try:
                    saved = self.place(f, key, lang)      # every subtitle that fits and isn't a copy is kept
                    self._mark(label(f))
                    self._note({"file": label(f), "ok": True, "lang": lang, "movie": c["title"], "year": c["year"],
                                "message": f"Saved as {saved}"})
                    placed += 1
                    saved_any = True
                except ValueError as e:
                    msg = str(e)
                    misfit = msg.startswith("Doesn't fit")
                    if misfit and saved_any:              # another file for this movie fitted: this one is for another version
                        self._mark(label(f))
                        self._note({"file": label(f), "ok": False, "lang": lang, "movie": c["title"],
                                    "message": msg + " Another file for this movie fitted and was saved."})
                        continue
                    if not misfit:
                        self._mark(label(f))              # a copy of one already there, or can't be saved
                    self._note({"file": label(f), "ok": False, "lang": lang, "movie": c["title"],
                                "message": msg + (" Pick the right movie below, or discard it." if misfit else "")})
                    if misfit:
                        need.append(f)
                except OSError as e:
                    log.info("Subtitle inbox: %s: %s", f, e)
        return placed, need

    def run(self) -> int:
        """One look at the inbox. Loose files are matched one by one; a folder (an unpacked download) is read where
        it is: nothing is taken out of it. Once all its subtitles are dealt with the whole folder goes to Done;
        when some need you to pick the movie, the whole folder goes to "Not matched". Returns how many were saved."""
        inbox = self._ensure()
        if inbox is None:
            return 0
        now = time.time()
        files = [p for p in inbox.iterdir() if p.is_file() and now - p.stat().st_mtime > SETTLE_SECONDS]
        for z in [p for p in files if p.suffix.lower() in ARCHIVE_EXT]:
            self._unpack(z, inbox)
        loose = [p for p in inbox.iterdir() if p.is_file() and p.suffix.lower() in SUB_EXT and now - p.stat().st_mtime > SETTLE_SECONDS]
        folders = []
        for d in inbox.iterdir():
            if d.is_dir() and d.name not in (DONE, UNMATCHED) and not d.name.startswith("."):
                inside = [f for f in d.rglob("*") if f.is_file()]
                if inside and all(now - f.stat().st_mtime > SETTLE_SECONDS for f in inside):
                    folders.append(d)
        um0 = inbox / UNMATCHED
        old_loose = um0.is_dir() and any(p.is_file() and f"retried:{p.name}" not in self.handled for p in um0.iterdir())
        if not loose and not folders and not old_loose:
            return 0
        movies = self.movies()
        rows = {m["rating_key"]: m for m in movies}
        placed = 0
        # loose files
        groups: dict[tuple, list] = {}
        for p in loose:
            try:
                if p.stat().st_size > MAX_BYTES:
                    self._to(p, inbox / UNMATCHED)
                    self._note({"file": p.name, "ok": False, "message": "Too big for a subtitle file."})
                    continue
                if not read_sub(p):
                    if p.suffix.lower() == ".sub" and p.with_suffix(".idx").exists():
                        continue                     # moves together with its .idx
                    self._to(p, inbox / DONE)        # a readme .txt or a lone picture .sub: not a subtitle
                    continue
                lang = sub_lang(p)[0]
                c = self._sure(p, self.match(p, movies), movies)
                if c:
                    groups.setdefault((c[0]["key"], lang), []).append((p, c[0]))
                    continue
                self._to(p, inbox / UNMATCHED)
                self._note({"file": p.name, "ok": False, "lang": lang,
                            "message": "Couldn't tell which movie this is. Pick it below." if movies else
                            "No movie list yet: Plex hasn't been scanned. Pick the movie once it is."})
            except OSError as e:
                log.info("Subtitle inbox: %s: %s", p.name, e)
        n, need = self._handle(groups, rows, lambda f: f.name)
        placed += n
        for p in [f for items in groups.values() for f, _ in items]:
            if p.exists():
                self._to(p, inbox / (UNMATCHED if p in need else DONE))
        # loose waiting files whose folder is known go back into a folder with that name, so you can see what they are
        for p in list(um0.iterdir()) if um0.is_dir() else []:
            if p.is_file() and p.suffix.lower() in SUB_EXT:
                o = self.origin(p)
                if o and f"retried:{p.name}" in self.handled:
                    try:
                        home = um0 / o
                        home.mkdir(exist_ok=True)
                        if not (home / p.name).exists():
                            shutil.move(str(p), str(home / p.name))
                    except OSError:
                        pass
        # files that 1.5.44 took out of their folders and that waited for a movie: try once more, now that the
        # folder they came from is known again (found in Done by their content)
        um = inbox / UNMATCHED
        retry: dict[tuple, list] = {}
        for p in (um.iterdir() if um.is_dir() else []):
            if p.is_file() and p.suffix.lower() in SUB_EXT and f"retried:{p.name}" not in self.handled:
                self._mark(f"retried:{p.name}")
                if not self.origin(p):
                    continue
                try:
                    c = self._sure(p, self.match(p, movies), movies)
                    if c:
                        retry.setdefault((c[0]["key"], sub_lang(p)[0]), []).append((p, c[0]))
                except OSError:
                    pass
        if retry:
            n, need = self._handle(retry, rows, lambda f: f.name)
            placed += n
            for p in [f for items in retry.values() for f, _ in items]:
                if p.exists() and p not in need:
                    self._to(p, inbox / DONE)
        # folders, read in place
        for d in folders:
            try:
                subs = self._subs_in(d)
                if not subs:
                    self._move(d, inbox / DONE)
                    self._note({"file": d.name, "ok": False, "message": "This folder had no subtitle file in it."})
                    continue
                label = lambda f, d=d: f"{d.name}/{f.relative_to(d).as_posix()}"
                groups, lost = {}, []
                for f in subs:
                    lang = sub_lang(f)[0]
                    c = self._sure(f, self._match_in(f, d, movies), movies)
                    if c:
                        groups.setdefault((c[0]["key"], lang), []).append((f, c[0]))
                    else:
                        lost.append(f)
                        self._note({"file": label(f), "ok": False, "lang": lang, "message": "Couldn't tell which movie this is. Pick it below."})
                n, need = self._handle(groups, rows, label)
                placed += n
                self._move(d, inbox / (UNMATCHED if lost or need else DONE))
            except OSError as e:
                log.info("Subtitle inbox folder %s: %s", d.name, e)
        self._tidy(inbox / DONE)
        return placed

    def _to(self, p: Path, folder: Path) -> Path:
        """Move a file and keep its "came from" note under its new name. An .idx takes its .sub along."""
        o = self.origins.get(p.name, "")
        pair = p.with_suffix(".sub") if p.suffix.lower() == ".idx" else None
        dest = self._move(p, folder)
        if pair and pair.exists():
            pair_dest = dest.with_suffix(".sub")
            if not pair_dest.exists():
                shutil.move(str(pair), str(pair_dest))
        if o and dest.name != p.name:
            self._set_origin(dest.name, o)
        return dest

    def _rank(self, files: list[Path], duration_ms: int) -> list[tuple[Path, str]]:
        """Several subtitles for the same movie and language (an .srt and an .ass, or versions for other releases):
        the one whose length fits the movie best first, text formats before picture-based .sub."""
        scored = []
        for p in files:
            gap = 10 ** 9
            try:
                info = read_sub(p, duration_ms)
            except OSError:
                info = None
            ext = info["ext"] if info else p.suffix.lower()
            end = info["end"] if info else 0
            if end and duration_ms > 600000:
                gap = abs(duration_ms - end)
                if end > duration_ms * 1.065 or end < duration_ms * 0.6:
                    gap += 10 ** 8          # doesn't fit at all: last resort
            elif end:
                gap = 0
            scored.append((gap, {".srt": 0, ".ass": 1, ".ssa": 1, ".vtt": 2, ".idx": 3}.get(ext, 4), p))
        scored.sort(key=lambda x: (x[0], x[1]))
        return [(p, "") for _, _, p in scored]

    def _tidy(self, done: Path, days: int = 30):
        """Done keeps everything for 30 days from the day it was put there (recorded here; a file's own date says
        when it was downloaded, which can be years ago)."""
        if not done.is_dir():
            return
        path = self.data_dir / "subtitle_inbox_done.json"
        try:
            seen = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            seen = {}
        now, cut, keep = time.time(), time.time() - days * 86400, {}
        for p in done.iterdir():
            at = seen.get(p.name, now)
            if at < cut:
                try:
                    if p.is_file():
                        p.unlink()
                    else:
                        shutil.rmtree(p, ignore_errors=True)
                    continue
                except OSError:
                    pass
            keep[p.name] = at
        try:
            path.write_text(json.dumps(keep, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass

    # ---------------------------------------------------------------- for the page
    def waiting_count(self, fresh: bool = False) -> int:
        """How many files wait for you. The page asks every few seconds: it gets the number counted by the
        background job (once a minute, and after each pick or remove)."""
        if not fresh:
            return getattr(self, "_wait_n", 0) or 0     # never counted inside a page request
        self._wait_n = self._count_waiting()
        return self._wait_n

    def _count_waiting(self) -> int:
        um = self.folder() / UNMATCHED
        try:
            if not um.is_dir():
                return 0
            n = 0
            for p in um.iterdir():
                if p.is_file() and p.suffix.lower() in SUB_EXT:
                    n += 1
                elif p.is_dir():
                    n += sum(1 for f in self._subs_in(p) if f"{p.name}/{f.relative_to(p).as_posix()}" not in self.handled)
            return n
        except OSError:
            return 0

    def waiting(self) -> list[dict]:
        """Files in "Not matched", each with the movies it most likely belongs to. Only movies that still miss the
        file's language are suggested. A file's language and suggestions are worked out once and kept until the
        file or the movie list changes (the page asks every few seconds)."""
        um = self.folder() / UNMATCHED
        if not um.is_dir():
            return []
        movies = None
        cache = getattr(self, "_wait_cache", {})
        fresh = {}
        out = []
        from .plexlib import has_lang
        found = []
        for p in sorted(um.iterdir(), key=lambda x: -x.stat().st_mtime):
            if p.is_file() and p.suffix.lower() in SUB_EXT:
                try:
                    if read_sub(p):
                        found.append((p, p.name, None))
                except OSError:
                    pass
            elif p.is_dir():                         # a folder: its subtitles that still need a movie, read in place
                for f in self._subs_in(p):
                    lbl = f"{p.name}/{f.relative_to(p).as_posix()}"
                    if lbl not in self.handled:
                        found.append((f, lbl, p))
            if len(found) >= 40:
                break
        for p, lbl, top in found[:40]:
                st = p.stat()
                if movies is None:
                    movies = self.movies()
                k = (lbl, st.st_mtime, st.st_size, len(movies), self.content.known() // 100)
                if k not in cache:
                    try:
                        origin = top.name if top else self.origin(p)
                        lang, sure = sub_lang(p)
                        if not sure:
                            lang = lang_from_name(p.name) or lang_from_name(origin) or lang
                        text_lang = lang if sure else ""
                    except OSError:
                        text_lang, lang, origin = "", "en", ""
                    lacking = [m for m in movies if not has_lang([x for x in (m.get("langs") or "").split(",") if x], lang)]
                    sug = self._match_in(p, top, lacking, 5) if top else self.match(p, lacking, 5)
                    if not sug or sug[0]["score"] < 0.82:            # the name says little: what the text says first
                        t = self.by_text(p, lacking)[0]
                        seen = {x["key"] for x in t}
                        sug = (t + [x for x in sug if x["key"] not in seen])[:5]
                    cache[k] = {"file": lbl, "lang": lang, "lang_sure": bool(text_lang), "origin": origin if not top else
                                (top.name + ("/" + p.parent.relative_to(top).as_posix() if p.parent != top else "")), "suggest": sug}
                fresh[k] = cache[k]
                why = next((r.get("message", "") for r in self.recent if r.get("file") == lbl and not r.get("ok")), "")
                out.append({**cache[k], "why": why})
        self._wait_cache = fresh
        return out

    def text_pass(self, limit: int = 20) -> int:
        """In the background: files waiting in "Not matched" are read again as more character names arrive from
        Plex. One that clearly belongs to a movie (and fits its length) is saved, as if you had picked it."""
        um = self.folder() / UNMATCHED
        if not um.is_dir():
            return 0
        known, movies, placed, tried = self.content.known(), None, 0, 0
        items = []
        for p in um.iterdir():
            if p.is_file() and p.suffix.lower() in SUB_EXT:
                items.append((p, p.name, None))
            elif p.is_dir():
                items += [(f, f"{p.name}/{f.relative_to(p).as_posix()}", p) for f in self._subs_in(p)]
        for f, lbl, top in items:
            if lbl in self.handled or not f.exists():
                continue
            last = self._text_tried.get(lbl)
            if last is not None and known - last < 100:
                continue                                 # nothing new to compare with since the last look
            if tried >= limit:
                break
            tried += 1
            self._text_tried[lbl] = known
            movies = movies if movies is not None else self.movies()
            c, sure = self.by_text(f, movies)
            if not sure:
                continue
            lang = sub_lang(f)[0]
            try:
                saved = self.place(f, c[0]["key"], lang)
                self._note({"file": lbl, "ok": True, "lang": lang, "movie": c[0]["title"], "year": c[0]["year"],
                            "message": f"Saved as {saved} (recognised from the subtitle's text)"})
                placed += 1
            except ValueError as e:
                if "already next to" not in str(e):
                    continue                             # stays waiting for you
                self._note({"file": lbl, "ok": False, "lang": lang, "movie": c[0]["title"], "message": str(e)})
            except OSError as e:
                log.info("Subtitle inbox: %s: %s", lbl, e)
                continue
            if top:
                self._mark(lbl)
                self._finish_folder(top)
            else:
                self._to(f, self.folder() / DONE)
        return placed

    def movies_lacking(self) -> list[dict]:
        """Movies still missing at least one of your subtitle languages: the only ones worth offering in the picker."""
        from .plexlib import has_lang
        want = self.wanted_langs()
        return [m for m in self.movies() if not want or any(not has_lang([x for x in (m.get("langs") or "").split(",") if x], l) for l in want)]

    def _waiting_file(self, file: str) -> tuple[Path, Path | None]:
        """A waiting file from the page: "1.srt" (loose) or "Folder/sub/1.srt" (inside a folder). Never outside."""
        um = (self.folder() / UNMATCHED).resolve()
        p = (um / file).resolve()
        if um not in p.parents or not p.is_file():
            raise ValueError("That file isn't waiting any more.")
        top = um / Path(file).parts[0] if len(Path(file).parts) > 1 else None
        return p, top

    def _finish_folder(self, top: Path | None):
        """All subtitles in a waiting folder dealt with: the whole folder goes to Done."""
        if top and top.is_dir() and all(f"{top.name}/{f.relative_to(top).as_posix()}" in self.handled for f in self._subs_in(top)):
            for f in self._subs_in(top):
                self.handled.discard(f"{top.name}/{f.relative_to(top).as_posix()}")
            self._mark("")
            self.handled.discard("")
            self._move(top, self.folder() / DONE)

    def assign(self, file: str, key: str, lang: str, force: bool = False) -> str:
        """The person picked the movie. The subtitle is still checked against it (timings, length);
        force = they saw why it doesn't seem to fit and want it saved anyway. A file in a folder stays in it."""
        p, top = self._waiting_file(file)
        saved = self.place(p, key, lang, strict=not force)
        mv = self.db.query("SELECT title, year FROM movie_subs WHERE rating_key=?", (key,))
        self._note({"file": file, "ok": True, "lang": lang, "movie": mv[0]["title"] if mv else "", "message": f"Saved as {saved}"})
        if top:
            self._mark(file)
            self._finish_folder(top)
        else:
            self._to(p, self.folder() / DONE)
        self._wait_n = max(0, (getattr(self, "_wait_n", 0) or 1) - 1)
        return saved

    def discard(self, file: str):
        try:
            p, top = self._waiting_file(file)
        except ValueError:
            return
        if top:
            self._mark(file)
            self._finish_folder(top)
        else:
            self._move(p, self.folder() / DONE)
        self._wait_n = max(0, (getattr(self, "_wait_n", 0) or 1) - 1)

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
