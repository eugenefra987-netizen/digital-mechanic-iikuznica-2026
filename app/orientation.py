"""Determine a lossless display rotation from the PDF's actual text directions."""

from collections import Counter, defaultdict
from functools import lru_cache
from math import atan2, degrees
from pathlib import Path
import re

from pypdf import PdfReader
from pypdf.errors import PdfReadError


ANGLES = (0, 90, 180, 270)


def _key(text: str) -> str:
    return re.sub(r"[^a-zа-яё0-9]", "", text.casefold())


def upright_rotation(page, caption: str = "") -> int:
    """Return the additional clockwise rotation needed for readable lettering.

    PDF text matrices use counterclockwise angles; /Rotate is clockwise.
    Prefer the requested figure caption to an unrelated upright page header.
    Don't guess when the PDF lacks letters or has competing orientations.
    """
    votes = Counter()
    texts = defaultdict(list)

    def visit(text, cm, tm, font, size):
        letters = sum(character.isalpha() for character in text)
        if not letters:
            return
        # The first row of tm * cm is the text's baseline in page space.
        a = tm[0] * cm[0] + tm[1] * cm[2]
        b = tm[0] * cm[1] + tm[1] * cm[3]
        if abs(a) + abs(b) < 1e-9:
            return
        angle = degrees(atan2(b, a)) % 360
        cardinal = round(angle / 90) * 90 % 360
        if abs((angle - cardinal + 180) % 360 - 180) > 12:
            return
        votes[cardinal] += letters
        texts[cardinal].append(text)

    try:
        page.extract_text(visitor_text=visit)
    except (PdfReadError, ValueError, KeyError):
        return 0
    if not votes or sum(votes.values()) < 12:
        return 0
    caption_key = _key(caption)[:100]
    matching = [angle for angle, fragments in texts.items()
                if len(caption_key) >= 10 and caption_key in _key("".join(fragments))]
    if len(matching) == 1:
        best = matching[0]
    else:
        best, count = votes.most_common(1)[0]
        if count / sum(votes.values()) < .7:
            return 0
    return (best - int(page.rotation or 0)) % 360


@lru_cache(maxsize=128)
def detect_rotation(path: str, pdf_page: int, caption: str = "") -> int:
    try:
        reader = PdfReader(Path(path))
        if not 1 <= pdf_page <= len(reader.pages):
            raise ValueError("Страница за пределами PDF")
        return upright_rotation(reader.pages[pdf_page - 1], caption)
    except PdfReadError:
        # Leave the source as-is; the viewer still offers manual rotation.
        return 0
