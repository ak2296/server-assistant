"""Check the subtitle files that are already next to your movies.

For every subtitle file beside a movie (in the languages you chose) it checks, once per file:
- the text is readable: old Persian files in a Windows code page are converted to UTF-8 (fixed automatically);
- the file name tells Plex the language and belongs to the movie: "movie.srt" with Persian text, "movie.persian.srt",
  or a name that doesn't start with the movie's name are renamed to "<movie>.<lang>.srt" (fixed automatically);
- the language in the name matches the text (a ".fa" file with English text is reported);
- the timing fits the movie: if the last line comes far after the movie ends, or the subtitle stops long before
  the end, it is for another version. When the lengths differ by exactly the 25 / 23.976 frame-rate ratio the
  speed can be fixed with one tap; otherwise "Find another" puts it aside so the app downloads a new one.

The original of every changed file is kept in DATA\\subtitle-backups. Light: a file is read again only when it changes,
and the check pauses briefly between movies.
"""
from __future__ import annotations

import logging
import re
import shutil
import threading
import time
from pathlib import Path

from .subdrop import LANG_WORDS, decode

log = logging.getLogger("subcheck")

TEXT_EXT = {".srt", ".ass", ".ssa", ".vtt"}
SUB_EXT = TEXT_EXT | {".sub"}
FPS = 25 / (24000 / 1001)   # 1.0427: a subtitle timed for 25 fps on a 23.976 fps video, or the other way round
NAMES = {"fa": "Persian", "en": "English"}
TIME = re.compile(r"(\d{1,2}):(\d{2}):(\d{2})[,.](\d{1,3})")


def guess_lang(text: str) -> str:
    letters = [c for c in text[:30000] if c.isalpha()]
    if not letters:
        return ""
    if sum(1 for c in letters if "؀" <= c <= "ۿ") / len(letters) > 0.3:
        return "fa"
    words = re.findall(r"[a-z']+", text[:30000].lower())
    common = {"the", "you", "and", "to", "is", "it", "that", "what", "of", "in", "me", "this", "i", "a"}
    if words and sum(1 for w in words if w in common) / len(words) > 0.12:
        return "en"
    return "?"


def lang_in_name(sub: Path, video_stem: str) -> str:
    """The language a subtitle file's name gives, as a code ('' if none)."""
    rest = sub.stem[len(video_stem):] if sub.stem.lower().startswith(video_stem.lower()) else sub.stem
    for tok in reversed(re.split(r"[.\s_-]+", rest.lower())):
        for code, words in LANG_WORDS.items():
            if tok in words:
                return code
    return ""


def last_time_ms(text: str) -> int:
    best = 0
    for h, m, s, ms in TIME.findall(text[-6000:]):
        best = max(best, ((int(h) * 60 + int(m)) * 60 + int(s)) * 1000 + int(ms.ljust(3, "0")))
    return best


def scale_srt(text: str, factor: float) -> str:
    def f(m):
        t = ((int(m.group(1)) * 60 + int(m.group(2))) * 60 + int(m.group(3))) * 1000 + int(m.group(4).ljust(3, "0"))
        t = int(round(t * factor))
        sep = "," if "," in m.group(0) else "."
        return f"{t // 3600000:02d}:{t // 60000 % 60:02d}:{t // 1000 % 60:02d}{sep}{t % 1000:03d}"
    return TIME.sub(f, text)


def fmt(ms: int) -> str:
    return f"{ms // 3600000}:{ms // 60000 % 60:02d}"


class SubCheck:
    def __init__(self, db, data_dir: Path, cfg: dict, plex=None):
        self.db, self.cfg, self.plex = db, cfg, plex
        self.backup = Path(data_dir) / "subtitle-backups"
        self.progress = {"running": False, "done": 0, "total": 0, "last_run": "", "fixed": 0}
        self.stop = threading.Event()

    def _langs(self) -> list[str]:
        v = self.cfg["subtitles"].get("languages", [])
        return [l.strip().lower() for l in (v if isinstance(v, list) else str(v).split(",")) if l.strip()]

    def _keep(self, p: Path):
        self.backup.mkdir(parents=True, exist_ok=True)
        dest = self.backup / f"{int(time.time())}-{p.name}"
        shutil.copy2(p, dest)

    def _subs_for(self, video: Path) -> list[Path]:
        """Subtitle files that belong to this video: named after it, or any subtitle when it is the only video there."""
        try:
            files = list(video.parent.iterdir())
        except OSError:
            return []
        videos = [f for f in files if f.suffix.lower() in {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".wmv", ".ts", ".mpg"}]
        subs = [f for f in files if f.is_file() and f.suffix.lower() in SUB_EXT]
        if len(videos) <= 1:
            return subs
        return [f for f in subs if f.stem.lower().startswith(video.stem.lower())]

    def check_file(self, sub: Path, video: Path, duration_ms: int, langs: list[str]) -> dict:
        res = {"lang": "", "status": "ok", "message": "", "fix": ""}
        fixes = []
        if sub.suffix.lower() not in TEXT_EXT:
            res["lang"] = lang_in_name(sub, video.stem)
            return res
        raw = sub.read_bytes()
        try:
            raw.decode("utf-8")
            text, converted = raw.decode("utf-8-sig"), False
        except UnicodeDecodeError:
            text, converted = decode(raw), True
        content = guess_lang(text)
        named = lang_in_name(sub, video.stem)
        lang = content if content in ("fa", "en") else named
        res["lang"] = lang
        if langs and lang and lang not in langs:
            return res                       # not a language you asked for: left alone
        mislabelled = bool(named and content in ("fa", "en") and named != content)
        # readable text
        if converted:
            self._keep(sub)
            sub.write_bytes(text.encode("utf-8"))
            fixes.append("converted to UTF-8")
        # a name Plex links to the movie, with the language in it
        want = video.with_name(f"{video.stem}.{lang}{sub.suffix.lower()}") if lang in ("fa", "en") else None
        if want and sub.name != want.name and (named != lang or not sub.stem.lower().startswith(video.stem.lower())):
            if not want.exists():
                if not converted:
                    self._keep(sub)
                sub.rename(want)
                fixes.append(f"renamed to {want.name}" + (f" (the name said {NAMES.get(named, named)}, the text is {NAMES.get(content, content)})" if mislabelled else ""))
                sub = want
            elif mislabelled:
                res.update(status="problem", message=f"Named {NAMES.get(named, named)} but the text is {NAMES.get(content, content)}, "
                                                     f"and {want.name} already exists.")
        # timing
        end = last_time_ms(text)
        if duration_ms > 600000 and end > 0:
            if duration_ms + 60000 < end <= duration_ms * 1.065:
                # runs a few percent longer than the movie: timed for 23.976 fps on a 25 fps copy (a common PAL mix-up)
                res.update(status="problem", fix="speed",
                           message=f"Runs too long: the last line is at {fmt(end)}, the movie is {fmt(duration_ms)} (another frame rate).")
            elif end > duration_ms * 1.065:
                res.update(status="problem", message=f"Probably for another version: it runs to {fmt(end)}, the movie is {fmt(duration_ms)}.")
            elif end < duration_ms * 0.6:
                res.update(status="problem", message=f"Stops early: last line at {fmt(end)}, the movie is {fmt(duration_ms)}.")
        if fixes and res["status"] == "ok":
            msg = "; ".join(fixes)
            res.update(status="fixed", message=msg[:1].upper() + msg[1:] + ".")
        elif fixes:
            res["message"] += " (" + "; ".join(fixes) + ")"
        res["path"] = str(sub)
        return res

    def run(self, keys: list[str] | None = None):
        """keys: only these movies (just added to Plex); otherwise all of them."""
        if self.progress["running"]:
            return
        langs = self._langs()
        rows = [r for r in self.db.query("SELECT rating_key, title, path, COALESCE(duration, 0) AS duration FROM movie_subs") if r["path"]
                and (keys is None or r["rating_key"] in keys)]
        self.progress.update(running=True, done=0, total=len(rows), fixed=0)
        try:
            for i, r in enumerate(rows, 1):
                if self.stop.is_set():
                    break
                self.progress["done"] = i
                video = Path(r["path"])
                if not video.is_file():
                    continue
                for sub in self._subs_for(video):
                    try:
                        st = sub.stat()
                        sig = f"{st.st_size}:{int(st.st_mtime)}"
                        old = self.db.query("SELECT sig FROM sub_checks WHERE path=?", (str(sub),))
                        if old and old[0]["sig"] == sig:
                            continue
                        res = self.check_file(sub, video, int(r["duration"] or 0), langs)
                        p = Path(res.get("path") or sub)
                        st = p.stat()
                        if str(p) != str(sub):
                            self.db.execute("DELETE FROM sub_checks WHERE path=?", (str(sub),))
                        self.db.execute("INSERT OR REPLACE INTO sub_checks (path, sig, video, lang, status, message, fix, at) VALUES (?,?,?,?,?,?,?,?)",
                                        (str(p), f"{st.st_size}:{int(st.st_mtime)}", str(video), res["lang"], res["status"],
                                         res["message"], res["fix"], time.strftime("%Y-%m-%d %H:%M")))
                        if res["status"] == "fixed":
                            self.progress["fixed"] += 1
                        self._act(r, video, p, res, langs)
                    except OSError as e:
                        log.info("Subtitle check %s: %s", sub, e)
                time.sleep(0.05)   # gentle on the disk
            self.progress["last_run"] = time.strftime("%Y-%m-%d %H:%M")
        except Exception:
            log.exception("Subtitle check failed")
        finally:
            self.progress["running"] = False

    def _act(self, row, video: Path, sub: Path, res: dict, langs: list[str]):
        """Everything happens by itself: fix the timing when it's the frame-rate mix-up, put a subtitle for another
        version aside (the search then finds a new one), and count a good one as there, so it isn't searched for."""
        try:
            if res["status"] == "problem" and res["fix"] == "speed":
                self.fix_speed(str(sub))
                res["status"] = "fixed"
            elif res["status"] == "problem" and res["message"].startswith(("Probably for another version", "Stops early")):
                self.put_aside(str(sub))
                return
        except (OSError, ValueError) as e:
            log.info("Subtitle check %s: %s", sub, e)
            return
        lang = res["lang"]
        if res["status"] in ("ok", "fixed") and lang in ("fa", "en") and (not langs or lang in langs):
            cur = self.db.query("SELECT langs FROM movie_subs WHERE rating_key=?", (row["rating_key"],))
            have = [x for x in (cur[0]["langs"] if cur else "").split(",") if x]
            if lang not in have and {"fa": "fas", "en": "eng"}[lang] not in have:
                self.db.execute("UPDATE movie_subs SET langs=? WHERE rating_key=?", (",".join(sorted(set(have + [lang]))), row["rating_key"]))
                if self.plex:
                    try:
                        self.plex.scan_path(video.parent)   # so Plex shows it too
                    except Exception:
                        pass

    # ---------------------------------------------------------------- for the page
    def results(self) -> dict:
        rows = self.db.query("SELECT path, video, lang, status, message, fix, at FROM sub_checks WHERE status IN ('problem','fixed') ORDER BY status DESC, at DESC")
        return {"problems": [dict(r) for r in rows if r["status"] == "problem"],
                "fixed": [dict(r) for r in rows if r["status"] == "fixed"][:200],
                "checked": self.db.query("SELECT COUNT(*) n FROM sub_checks")[0]["n"], "progress": self.progress}

    def _row(self, path: str):
        r = self.db.query("SELECT * FROM sub_checks WHERE path=?", (path,))
        if not r:
            raise ValueError("That subtitle isn't in the list any more.")
        return r[0]

    def fix_speed(self, path: str) -> str:
        r = self._row(path)
        p = Path(path)
        dur = self.db.query("SELECT COALESCE(duration, 0) d FROM movie_subs WHERE path=?", (r["video"],))
        d = dur[0]["d"] if dur else 0
        text = decode(p.read_bytes())
        end = last_time_ms(text)
        if not (d and end):
            raise ValueError("The movie's length isn't known yet, so the timing can't be fixed.")
        if end <= d:
            raise ValueError("This subtitle doesn't run longer than the movie, so a speed fix wouldn't help. Try Find another.")
        factor = 1 / FPS
        self._keep(p)
        p.write_bytes(scale_srt(text, factor).encode("utf-8"))
        st = p.stat()
        self.db.execute("UPDATE sub_checks SET status='fixed', message=?, fix='', sig=? WHERE path=?",
                        (f"Timing fixed for the movie's frame rate (now ends at {fmt(int(end * factor))}).",
                         f"{st.st_size}:{int(st.st_mtime)}", path))
        return "fixed"

    def put_aside(self, path: str) -> str:
        """Move a wrong subtitle into the backup folder, so the app looks for a new one."""
        r = self._row(path)
        p = Path(path)
        self.backup.mkdir(parents=True, exist_ok=True)
        if p.exists():
            shutil.move(str(p), str(self.backup / f"{int(time.time())}-{p.name}"))
        self.db.execute("DELETE FROM sub_checks WHERE path=?", (path,))
        if r["lang"]:   # forget that the movie had this language, so the subtitle search picks it up
            for m in self.db.query("SELECT rating_key, langs FROM movie_subs WHERE path=?", (r["video"],)):
                langs = [x for x in (m["langs"] or "").split(",") if x and x not in (r["lang"], {"fa": "fas", "en": "eng"}.get(r["lang"], ""))]
                self.db.execute("UPDATE movie_subs SET langs=? WHERE rating_key=?", (",".join(langs), m["rating_key"]))
        return "aside"

    def keep(self, path: str):
        self.db.execute("UPDATE sub_checks SET status='ok', message='Kept as it is.', fix='' WHERE path=?", (path,))
