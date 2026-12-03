"""Subtitle translation with DeepL, for movies where no subtitle in your language could be found.

Uses a subtitle that's already next to the movie (English first), keeps every timing as it is and only translates the
text. Needs a DeepL API key (the free one allows about 500,000 characters a month: roughly 8 to 10 films)."""
import logging
import re
from pathlib import Path

import requests

from .subdrop import decode

log = logging.getLogger("translate")

TIMING = re.compile(r"^\s*\d+:\d{2}:\d{2}[,.]\d{1,3}\s*-->\s*\d+:\d{2}:\d{2}[,.]\d{1,3}")
BATCH = 50
SOURCE_ORDER = ["en", "sv", "de", "fr", "es"]   # which existing subtitle to translate from, best first


class QuotaUsed(Exception):
    """The DeepL key has used up this month's characters."""


def _endpoint(key: str) -> str:
    return "https://api-free.deepl.com/v2/translate" if key.strip().endswith(":fx") else "https://api.deepl.com/v2/translate"


def _cues(text: str) -> list[dict]:
    """SRT -> [{"head": index+timing lines, "text": the spoken lines}]."""
    out = []
    for block in re.split(r"\r?\n\s*\r?\n", text.strip()):
        lines = block.splitlines()
        t = next((i for i, l in enumerate(lines) if TIMING.match(l)), None)
        if t is None:
            continue
        out.append({"head": "\n".join(lines[:t + 1]), "text": "\n".join(lines[t + 1:]).strip()})
    return out


def translate_srt(text: str, target: str, key: str, source: str = "") -> str:
    cues = _cues(text)
    if not cues:
        raise ValueError("Not an SRT subtitle.")
    s = requests.Session()
    s.headers["Authorization"] = f"DeepL-Auth-Key {key.strip()}"
    url = _endpoint(key)
    done = []
    for i in range(0, len(cues), BATCH):
        part = cues[i:i + BATCH]
        body = {"text": [c["text"].replace("\n", "<br>") for c in part], "target_lang": target.upper(), "tag_handling": "html",
                "model_type": "prefer_quality_optimized"}
        if source:
            body["source_lang"] = source.upper()
        r = s.post(url, json=body, timeout=60)
        if r.status_code == 456:
            raise QuotaUsed("DeepL: this month's free characters are used up.")
        if r.status_code == 403:
            raise QuotaUsed("DeepL didn't accept the API key.")
        r.raise_for_status()
        done += [t.get("text", "") for t in r.json().get("translations", [])]
    out = []
    for c, t in zip(cues, done):
        t = re.sub(r"\s*<br\s*/?>\s*", "\n", t, flags=re.I).strip()
        out.append(f"{c['head']}\n{t}")
    return "\n\n".join(out) + "\n"


def source_for(video: Path, target: str) -> tuple[Path, str] | None:
    """An .srt next to the movie in another language to translate from (English first)."""
    from .subcheck import lang_in_name
    found = {}
    try:
        for p in video.parent.iterdir():
            if p.suffix.lower() == ".srt" and p.stem.lower().startswith(video.stem.lower()):
                lang = lang_in_name(p, video.stem)
                if lang and lang != target:
                    found.setdefault(lang, p)
    except OSError:
        return None
    for lang in SOURCE_ORDER + sorted(found):
        if lang in found:
            return found[lang], lang
    return None


def translate_for(video: Path, target: str, key: str) -> tuple[Path, str] | None:
    """Write <movie>.<target>.srt translated from a subtitle already there. Returns (file, from language) or None."""
    src = source_for(video, target)
    if not src:
        return None
    path, lang = src
    text = decode(path.read_bytes())
    out = translate_srt(text, target, key, lang if len(lang) == 2 else "")
    dest = video.with_name(f"{video.stem}.{target}.srt")
    dest.write_text(out, encoding="utf-8-sig")
    log.info("Translated %s -> %s", path.name, dest.name)
    return dest, lang
