"""Download missing subtitles for movies from the sources set up in Settings (sites and APIs)."""
import logging
import re
import struct
import time
from datetime import datetime, timedelta
from pathlib import Path

import requests

from . import subsources, translate
from .db import DB

log = logging.getLogger("subtitles")

API = "https://api.opensubtitles.com/api/v1"
VIDEO_EXT = {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".wmv", ".ts", ".m2ts", ".mpg", ".mpeg", ".webm"}
SUB_EXT = {".srt", ".ass", ".ssa", ".sub", ".vtt"}
RETRY_AFTER = timedelta(days=7)
MAX_TRANSLATE = 3      # translated subtitles per run at most (the free DeepL key has a monthly limit)  # don't search again for a film with no subs for a week


def movie_hash(path: Path) -> str:
    """OpenSubtitles hash: file size + 64-bit sums of the first and last 64 KB."""
    chunk = 65536
    size = path.stat().st_size
    if size < chunk * 2:
        return ""
    h = size
    with open(path, "rb") as f:
        for offset in (0, size - chunk):
            f.seek(offset)
            buf = f.read(chunk)
            for (v,) in struct.iter_unpack("<Q", buf):
                h = (h + v) & 0xFFFFFFFFFFFFFFFF
    return f"{h:016x}"


def parse_title(path: Path) -> tuple[str, str]:
    """'The.Matrix.1999.1080p.BluRay.mkv' -> ('The Matrix', '1999')."""
    name = path.stem
    m = re.search(r"^(.*?)[\s._\(\[-]+((?:19|20)\d{2})(?:[\s._\)\]-]|$)", name)
    if m:
        title, year = m.group(1), m.group(2)
    else:
        title, year = re.split(r"[\s._-](?:1080p|720p|2160p|4k|bluray|web|dvdrip|x264|x265)", name, 1, re.I)[0], ""
    return re.sub(r"[._]+", " ", title).strip(), year


def has_subtitle(video: Path, lang: str) -> bool:
    stem = video.stem.lower()
    for p in video.parent.iterdir():
        if p.suffix.lower() not in SUB_EXT:
            continue
        s = p.stem.lower()
        if s == f"{stem}.{lang}" or s.startswith(f"{stem}.{lang}.") or (lang == "en" and s == stem):
            return True
    return False


def find_videos(folders: list[str]) -> list[Path]:
    out = []
    for folder in folders:
        root = Path(folder)
        if root.is_dir():
            out.extend(
                p for p in root.rglob("*")
                if p.suffix.lower() in VIDEO_EXT and "sample" not in p.stem.lower() and p.is_file()
            )
    return sorted(out)


# Older subtitle files often use a Windows code page instead of UTF-8
# (Persian/Arabic: cp1256). Plex shows those as gibberish, so convert them.
CODEPAGES = {"fa": "cp1256", "ar": "cp1256", "ru": "cp1251", "el": "cp1253", "tr": "cp1254", "he": "cp1255"}


def to_utf8(content: bytes, dest: Path) -> bytes:
    if content.startswith(b"\xef\xbb\xbf"):
        return content
    try:
        content.decode("utf-8")
        return content
    except UnicodeDecodeError:
        pass
    lang = dest.stem.rsplit(".", 1)[-1].lower()
    for enc in (CODEPAGES.get(lang), "cp1252"):
        if not enc:
            continue
        try:
            return b"\xef\xbb\xbf" + content.decode(enc).encode("utf-8")
        except UnicodeDecodeError:
            continue
    return content


class QuotaReached(Exception):
    pass


def make_movie(video: Path, index: dict) -> subsources.Movie:
    info = index.get(str(video).replace("\\", "/").lower())
    title, year = parse_title(video)
    if info:
        title, year = info["title"] or title, info["year"] or year
    try:
        size = video.stat().st_size
    except OSError:
        size = 0
    return subsources.Movie(path=video, title=title, year=year, imdb=(info or {}).get("imdb", ""),
                            hash=movie_hash(video) if size else "", size=size)


def find_one(movie: subsources.Movie, lang: str, sources: list, blocked: dict, trace: list | None = None):
    """Try each source in order. Returns (bytes, ext, source name, release) or None, plus notes."""
    notes = []
    for src in sources:
        if src.name in blocked:
            notes.append(f"{src.name}: {blocked[src.name]}")
            continue
        try:
            cands = src.search(movie, lang)
        except subsources.Blocked as e:
            blocked[src.name] = str(e)
            notes.append(f"{src.name}: {e}")
            continue
        except Exception as e:
            notes.append(f"{src.name}: error {str(e)[:120]}")
            continue
        if not cands:
            notes.append(f"{src.name}: nothing")
            continue
        for c in sorted(cands, key=lambda c: -c.score)[:3]:
            try:
                data = src.download(c)
            except subsources.Blocked as e:
                blocked[src.name] = str(e)
                notes.append(f"{src.name}: {e}")
                break
            except Exception as e:
                notes.append(f"{src.name}: download failed {str(e)[:100]}")
                continue
            got = subsources.extract_subtitle(data, movie)
            if got:
                return (got[0], got[1], src.name, c.name), notes
            notes.append(f"{src.name}: file wasn't a subtitle (maybe RAR or a web page)")
    return None, notes


MAX_PER_LANGUAGE = 3   # different subtitles that fit the movie, per language (Movie.fa.srt, Movie.2.fa.srt, Movie.3.fa.srt)


def find_many(movie: subsources.Movie, lang: str, sources: list, blocked: dict, duration_ms: int, limit: int):
    """Up to `limit` different subtitles that fit the movie's length, best first, from every source.
    Returns ([(bytes, ext, source, release, note)], notes). Without the movie's length only one is taken,
    since extra ones couldn't be checked."""
    from . import subdrop
    notes, found, prints = [], [], set()
    if duration_ms < 600000:
        limit = 1
    for src in sources:
        if len(found) >= limit:
            break
        if src.name in blocked:
            notes.append(f"{src.name}: {blocked[src.name]}")
            continue
        try:
            cands = src.search(movie, lang)
        except subsources.Blocked as e:
            blocked[src.name] = str(e)
            notes.append(f"{src.name}: {e}")
            continue
        except Exception as e:
            notes.append(f"{src.name}: error {str(e)[:120]}")
            continue
        if not cands:
            notes.append(f"{src.name}: nothing")
            continue
        for c in sorted(cands, key=lambda c: -c.score)[:5]:
            if len(found) >= limit:
                break
            try:
                data = src.download(c)
            except subsources.Blocked as e:
                blocked[src.name] = str(e)
                notes.append(f"{src.name}: {e}")
                break
            except Exception as e:
                notes.append(f"{src.name}: download failed {str(e)[:100]}")
                continue
            got = subsources.extract_subtitle(data, movie)
            if not got:
                notes.append(f"{src.name}: file wasn't a subtitle (maybe RAR or a web page)")
                continue
            body, ext = got
            text = subdrop.decode(body) if ext in subdrop.TEXT_EXT else None
            fp = subdrop.fingerprint(body, text)
            if fp in prints:
                continue                         # the same subtitle again (sites share files)
            try:
                body, fit_note = subdrop.SubDrop.fits(body, ext, duration_ms, strict=True)
            except ValueError as e:
                notes.append(f"{src.name}: {c.name[:60]}: {str(e).split(':')[0]}")
                continue
            prints.add(fp)
            found.append((body, ext, src.name, c.name, fit_note))
    return found, notes


def run(db: DB, cfg: dict, sources_conf: list[dict], plex=None, only: list[Path] | None = None, info: dict | None = None) -> int:
    """only: just these video files (a movie Plex has just added), with info = {lower-case path: title/year/imdb} from Plex."""
    s = cfg["subtitles"]
    if not s.get("enabled"):
        return 0
    todo = []
    for video in (only if only is not None else find_videos(s.get("roots", []))):
        for lang in s["languages"]:
            if has_subtitle(video, lang):
                continue
            prev = db.subtitle_attempt(video, lang)
            if prev and prev["status"] != "downloaded" and \
               datetime.fromisoformat(prev["at"]) > datetime.now() - RETRY_AFTER:
                continue
            todo.append((video, lang))
    if not todo:
        return 0

    index = dict(info or {})
    if not index and plex is not None and plex.configured:
        try:
            index = plex.movie_index()
        except Exception as e:
            log.info("Couldn't read movie list from Plex: %s", e)

    session = requests.Session()
    sources = [subsources.build(c, session) for c in sources_conf if c.get("enabled", True)]
    if not sources:
        return 0
    blocked: dict[str, str] = {}
    got = 0
    key = (s.get("deepl_key") or "").strip()
    translated, quota_note = 0, ""
    for video, lang in todo:
        if got >= int(s["max_downloads_per_run"]):
            break
        if len(blocked) == len(sources):
            break
        movie = make_movie(video, index)
        dur = db.query("SELECT COALESCE(duration, 0) d FROM movie_subs WHERE lower(replace(path, '\\', '/')) = ?",
                       (str(video).replace("\\", "/").lower(),))
        results, notes = find_many(movie, lang, sources, blocked, dur[0]["d"] if dur else 0,
                                   min(MAX_PER_LANGUAGE, max(1, int(s["max_downloads_per_run"]) - got)))
        if not results:
            if key and translated < MAX_TRANSLATE and not quota_note:   # none to be found: translate one that's there
                try:
                    got_t = translate.translate_for(video, lang, key)
                    if got_t:
                        db.log_subtitle(video, lang, "downloaded", f"translated from {got_t[1]} by DeepL (none found online)")
                        translated += 1
                        got += 1
                        continue
                except translate.QuotaUsed as e:
                    quota_note = str(e)
                except Exception as e:
                    notes.append(f"translation failed: {str(e)[:100]}")
            if quota_note:
                notes.append(quota_note)
            db.log_subtitle(video, lang, "not_found", "; ".join(notes)[:300])
            continue
        saved = []
        for data, ext, src_name, release, fit_note in results:
            dest = video.with_name(f"{video.stem}.{lang}{ext}")
            n = 2
            while dest.exists():
                dest = video.with_name(f"{video.stem}.{n}.{lang}{ext}")
                n += 1
            dest.write_bytes(to_utf8(data, dest))
            saved.append(f"{dest.name} from {src_name}" + (f" ({release[:60]})" if release else "") + (f", {fit_note}" if fit_note else ""))
            got += 1
            log.info("Subtitle %s from %s -> %s", lang, src_name, dest.name)
        db.log_subtitle(video, lang, "downloaded", "; ".join(saved)[:300])
    return got
