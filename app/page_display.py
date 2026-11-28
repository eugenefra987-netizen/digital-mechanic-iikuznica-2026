"""Attach cited source pages when the assistant omitted the display tool."""
import re


PAGE_REQUEST = re.compile(r"(?:покаж\w*|откр\w*|вывед\w*).*(?:страниц\w*|\bpdf\b|где.*(?:напис\w*|опис\w*|указ\w*|инструкц\w*|руководств\w*))|(?:е[её]|страниц\w*|схем\w*)\s+не\s+вижу|не\s+вижу\s+(?:е[её]|страниц\w*|схем\w*)", re.I|re.S)
PAGE_NUMBER = re.compile(r"(?:\bpdf\s*[-–—‑]?\s*(?:стр\w*\.?\s*)?|\bстр(?:аниц\w*)?\.?\s*)(\d{1,4})\b|\b(\d{1,4})\s+pdf\b", re.I)


def normalized(value):
    return re.sub(r"[\s‐‑–—−*-]+", "", value.casefold())


def cited_display_pages(message, answer, sources, engine):
    """Never guess a file/page from model text or mix same-number citations.

    Match only real sources of the current engine and an explicit page citation
    in the answer. If a page number appears in multiple manuals, require the
    document title in that same paragraph. At most two original pages are shown.
    """
    if not PAGE_REQUEST.search(message):
        return []
    sources = [s for s in sources if s.get("engine_model") == engine]
    selected, seen = [], set()
    for paragraph in answer.split("\n"):
        numbers = {int(a or b) for a, b in PAGE_NUMBER.findall(paragraph)}
        for number in numbers:
            candidates = [s for s in sources if s.get("pdf_page") == number]
            named = [s for s in candidates if s.get("manual") and normalized(s["manual"]) in normalized(paragraph)]
            if named:
                candidates = named
            if len({(s["filename"], s["pdf_page"]) for s in candidates}) != 1:
                continue
            source = candidates[0]
            key = (source["filename"], source["pdf_page"])
            if key not in seen:
                selected.append(source)
                seen.add(key)
            if len(selected) == 2:
                return selected
    return selected
