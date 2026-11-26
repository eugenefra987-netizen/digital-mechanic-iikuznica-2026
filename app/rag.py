"""Private, page-accurate search over the customer's engine manuals."""

from __future__ import annotations

import os
import pickle
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer


@dataclass(frozen=True)
class Manual:
    filename: str
    title: str
    engines: tuple[str, ...]


MANUALS = (
    Manual("ЯМЗ_236_руководство по эксплуатации.pdf", "236-3902150-Б РЭ", ("ЯМЗ-236М2",)),
    Manual("ЯМЗ_236_руководство по РЕМОНТУ.pdf", "236.01.01 РК", ("ЯМЗ-236М2",)),
    Manual("yamz-536_re_2016.pdf", "536.3902150 РЭ", ("ЯМЗ-536",)),
    Manual("yamz-536_rk_2013.pdf", "536.01.02 РК", ("ЯМЗ-536",)),
    Manual("zmz-5234_rk_2025.pdf", "Двигатели ЗМЗ-5234.10 со сцеплением. Руководство по ремонту", ("ЗМЗ-5234.10",)),
    Manual("zmz-40904-40905_rk_2025.pdf", "Руководство по эксплуатации, техническому обслуживанию и ремонту ЗМЗ-40904.10 и ЗМЗ-40905.10", ("ЗМЗ-40904.10", "ЗМЗ-40905.10")),
)

NORM_QUERY = re.compile(r"момент|затяж|давлен|зазор|температур|длин|размер|допуск|сколько|норм", re.IGNORECASE)
NUMBER_WITH_UNIT = re.compile(r"\d[\d,.…±\-\s]{0,18}\s*(?:Н\s*[·•]?\s*м|кПа|МПа|мм|°\s*[СC]|кгс(?:/см[²2])?|об/мин)", re.IGNORECASE)
TORQUE_UNIT = re.compile(r"Н\s*[·•]?\s*м|кгс\s*[·•]?\s*м", re.IGNORECASE)
PRESSURE_UNIT = re.compile(r"кПа|МПа|кгс/см[²2]", re.IGNORECASE)
LENGTH_UNIT = re.compile(r"мм", re.IGNORECASE)
TEMPERATURE_UNIT = re.compile(r"°\s*[СC]", re.IGNORECASE)


def _numeric_bonus(query: str, page_text: str) -> float:
    """Prefer a unit and number near the component named in a normative question."""
    if not NORM_QUERY.search(query):
        return 0.0
    stems = {word[:5] for word in re.findall(r"[а-яёa-z]{5,}", query.casefold())}
    if not stems:
        return 0.0
    q = query.casefold()
    expected_unit = (TORQUE_UNIT if re.search(r"момент|затяж", q) else
                     PRESSURE_UNIT if "давлен" in q else
                     TEMPERATURE_UNIT if "температур" in q else
                     LENGTH_UNIT if re.search(r"зазор|длин|размер", q) else
                     NUMBER_WITH_UNIT)
    best = 0
    normalized = " ".join(page_text.split()).casefold()
    for match in NUMBER_WITH_UNIT.finditer(normalized):
        if not expected_unit.search(match.group()):
            continue
        window = normalized[max(0, match.start() - 230):match.end() + 80]
        overlap = sum(stem in window for stem in stems)
        best = max(best, overlap)
    return min(best * 0.06, 0.24)


def _chunks(page: str, size: int = 1800, overlap: int = 180) -> list[str]:
    page = " ".join(page.split())
    if len(page) < 40:
        return []
    out = []
    start = 0
    while start < len(page):
        end = min(start + size, len(page))
        if end < len(page):
            split = page.rfind(" ", start + size // 2, end)
            if split > start:
                end = split
        out.append(page[start:end].strip())
        if end == len(page):
            break
        start = max(start + 1, end - overlap)
    return out


class ManualIndex:
    def __init__(self, manuals_dir: str | Path, index_dir: str | Path):
        self.manuals_dir = Path(manuals_dir)
        self.index_dir = Path(index_dir)
        self.records: list[dict] = []
        self.vectorizer = None
        self.matrix = None

    def build(self) -> dict:
        records = []
        page_count = 0
        for manual in MANUALS:
            source = self.manuals_dir / manual.filename
            if not source.is_file():
                raise FileNotFoundError(source)
            proc = subprocess.run(
                ["pdftotext", "-layout", str(source), "-"],
                check=True, capture_output=True, text=True,
            )
            pages = proc.stdout.split("\f")
            if not pages[-1].strip():
                pages.pop()
            page_count += len(pages)
            for pdf_page, page in enumerate(pages, 1):
                for chunk in _chunks(page):
                    records.append({
                        "manual": manual.title,
                        "filename": manual.filename,
                        "engines": manual.engines,
                        "pdf_page": pdf_page,
                        "text": chunk,
                    })
        vectorizer = TfidfVectorizer(
            analyzer="char", ngram_range=(3, 5), min_df=2,
            max_features=180_000, sublinear_tf=True, dtype=np.float32,
        )
        matrix = vectorizer.fit_transform([r["text"] for r in records])
        self.index_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.index_dir, 0o700)
        dest = self.index_dir / "manual_index.pkl"
        temp = self.index_dir / "manual_index.pkl.tmp"
        with temp.open("wb") as file:
            pickle.dump((records, vectorizer, matrix), file, protocol=pickle.HIGHEST_PROTOCOL)
        os.chmod(temp, 0o600)
        temp.replace(dest)
        self.records, self.vectorizer, self.matrix = records, vectorizer, matrix
        return {"pages": page_count, "chunks": len(records), "size_bytes": dest.stat().st_size}

    def load(self) -> None:
        with (self.index_dir / "manual_index.pkl").open("rb") as file:
            self.records, self.vectorizer, self.matrix = pickle.load(file)

    def search(self, engine: str, query: str, limit: int = 5) -> list[dict]:
        if self.matrix is None:
            self.load()
        if not query.strip():
            return []
        q = self.vectorizer.transform([query])
        scores = (self.matrix @ q.T).toarray().ravel()
        eligible = np.array([i for i, r in enumerate(self.records) if engine in r["engines"]], dtype=np.int32)
        if len(eligible) == 0:
            return []
        if NORM_QUERY.search(query):
            shortlist = eligible[np.argsort(scores[eligible])[-80:]]
            for i in shortlist:
                scores[i] += _numeric_bonus(query, self.records[int(i)]["text"])
        ranked = eligible[np.argsort(scores[eligible])[::-1]]
        hits = []
        used = set()
        for i in ranked:
            r = self.records[int(i)]
            key = (r["manual"], r["pdf_page"])
            score = float(scores[i])
            if score < 0.075 or key in used:
                continue
            used.add(key)
            hits.append({"id": f"S{len(hits)+1}", "manual": r["manual"], "filename": r["filename"],
                         "pdf_page": r["pdf_page"], "text": r["text"],
                         "score": round(score, 3)})
            if len(hits) >= limit:
                break
        return hits
