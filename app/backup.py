"""Small, optional backup of Plex's database and settings (not the posters/metadata cache), together with this app's
own database and settings (your skips, pins, "I have it" marks, subtitle sources...).

Plex already writes its own dated copy of the library database every few days; this zips the newest
one together with Preferences.xml and the app's files, keeps only the last few zips, and tells you the size beforehand.
"""
import logging
import os
import sqlite3
import sys
import tempfile
import time
import zipfile
from pathlib import Path

log = logging.getLogger("backup")


def plex_base() -> Path:
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA", "")) / "Plex Media Server"
    return Path("/var/lib/plexmediaserver/Library/Application Support/Plex Media Server")


def _db_dir() -> Path:
    return plex_base() / "Plug-in Support" / "Databases"


def sources() -> list[tuple[Path, str]]:
    """[(file on disk, name inside the zip)]: the newest dated database copy (or the live one) and Preferences.xml."""
    out = []
    d = _db_dir()
    dated = sorted(d.glob("com.plexapp.plugins.library.db-*"), key=lambda p: p.stat().st_mtime) if d.is_dir() else []
    dated = [p for p in dated if not p.name.endswith(("-wal", "-shm"))]
    live = d / "com.plexapp.plugins.library.db"
    if dated:
        out.append((dated[-1], "com.plexapp.plugins.library.db"))
    elif live.exists():
        out.append((live, "com.plexapp.plugins.library.db"))
    prefs = plex_base() / "Preferences.xml"
    if prefs.exists():
        out.append((prefs, "Preferences.xml"))
    return out


APP_FILES = ("server_assistant.db", "config.toml", "subtitle_sources.json", "unseen_ignore.json", "schedule.json", "release_check.json")


def app_sources(data_dir) -> list[tuple[Path, str]]:
    """This app's own database and settings, inside the zip under server-assistant/."""
    d = Path(data_dir) if data_dir else None
    return [(d / n, f"server-assistant/{n}") for n in APP_FILES if d and (d / n).exists()]


def estimate(data_dir=None) -> int:
    """About how big one backup zip will be (databases compress to roughly a third)."""
    return int(sum(p.stat().st_size for p, _ in sources() + app_sources(data_dir)) * 0.4)


def existing(folder: str) -> list[Path]:
    f = Path(folder) if folder else None
    return sorted(f.glob("plex-backup-*.zip"), key=lambda p: p.stat().st_mtime) if f and f.is_dir() else []


def _copy_db(path: Path, z: zipfile.ZipFile, arc: str):
    """A database that's in use: copy it safely first."""
    with tempfile.TemporaryDirectory() as td:
        copy = Path(td) / "db"
        src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        dst = sqlite3.connect(copy)
        src.backup(dst)
        src.close()
        dst.close()
        z.write(copy, arc)


def run(folder: str, keep: int = 2, data_dir=None) -> Path:
    srcs = sources() + app_sources(data_dir)
    if not srcs:
        raise RuntimeError("Couldn't find Plex's database or the app's settings on this PC.")
    dest = Path(folder)
    dest.mkdir(parents=True, exist_ok=True)
    name = dest / time.strftime("plex-backup-%Y%m%d-%H%M%S.zip")
    tmp = name.with_suffix(".part")
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            for path, arc in srcs:
                if path.name in ("com.plexapp.plugins.library.db", "server_assistant.db"):  # live databases
                    _copy_db(path, z, arc)
                else:
                    z.write(path, arc)
        tmp.replace(name)
    finally:
        tmp.unlink(missing_ok=True)
    for old in existing(folder)[:-max(1, int(keep))]:  # keep only the newest few
        old.unlink(missing_ok=True)
    log.info("Backup written: %s (%d bytes)", name, name.stat().st_size)
    return name


def status(folder: str, data_dir=None) -> dict:
    files = existing(folder)
    return {"estimate": estimate(data_dir), "found": bool(sources()),
            "last": time.strftime("%Y-%m-%d %H:%M", time.localtime(files[-1].stat().st_mtime)) if files else "",
            "last_size": files[-1].stat().st_size if files else 0, "copies": len(files)}
