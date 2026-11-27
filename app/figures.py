"""Caption search and original PDF pages; private derived data stays in INDEX_DIR."""

from __future__ import annotations

import os
import pickle
import re
import subprocess
import xml.etree.ElementTree as ET
from functools import lru_cache
from io import BytesIO
from pathlib import Path

import numpy as np
from pypdf import PdfReader, PdfWriter
from pypdf.errors import PdfReadError
from sklearn.feature_extraction.text import TfidfVectorizer

from app.rag import MANUALS
from app.orientation import ANGLES, detect_rotation, upright_rotation


NS = {"p": "http://www.w3.org/1999/xhtml"}
CAPTION = re.compile(
    r"^(?:Рисунок|Рис\.)\s*(\d+(?:[.-]\d+)*[а-яa-z]?)(?=[\s.:–—-]|$)[\s.:–—-]*(.*)", re.I,
)
LEGEND = re.compile(r"(?:^|[;\s])\d{1,3}\s*[–—−-]\s*[а-яА-ЯA-Za-z]")
REQUEST_WORDS = re.compile(
    r"\b(?:покаж\w*|найд\w*|рисун\w*|схем\w*|изображ\w*|фот\w*|"
    r"пожалуйста|инструкци\w*|руководств\w*|двигател\w*)\b", re.I,
)


def caption_applies(engine: str, caption: str) -> bool:
    """Shared manuals also contain drawings explicitly marked for other engines."""
    named = re.findall(r"(?:ЯМЗ|ЗМЗ)\s*[-–]\s*(\d{3,5}(?:\.\d+)?)", caption, re.I)
    if named and not any(engine.split("-", 1)[-1].startswith(model) for model in named):
        return False
    # The 236/238 shared repair manual contains a dedicated eight-cylinder
    # crankshaft drawing. Do not pass it off as the six-cylinder assembly.
    if engine == "ЯМЗ-236М2" and re.search(r"вал\s+коленчатый\s+238-", caption, re.I):
        return False
    return True


def normalize_query(query: str) -> str:
    query = re.sub(r"\bколенвал\w*", "коленчатый вал", query.casefold())
    query = re.sub(r"\bраспредвал\w*", "распределительный вал", query)
    return " ".join(REQUEST_WORDS.sub(" ", query).split())


def extract_figures(xml: bytes, manual) -> list[dict]:
    """Use actual caption lines, not inline references such as '(рис. 12)'.

    Keep the full original page for display: automatic diagram cropping could
    cut off callouts or neighbouring warnings. Coordinates separate columns
    when collecting multiline captions and numbered legends.
    """
    records = []
    for page_number, page in enumerate(ET.fromstring(xml).findall(".//p:page", NS), 1):
        lines = []
        for line in page.findall(".//p:line", NS):
            text = " ".join(w.text or "" for w in line.findall("p:word", NS)).strip()
            if text:
                lines.append({"text": text, **{k: float(line.attrib[k]) for k in ("xMin", "xMax", "yMin", "yMax")}})
        lines.sort(key=lambda row: (row["yMin"], row["xMin"]))
        for line in lines:
            match = CAPTION.match(line["text"])
            if not match:
                continue
            caption = line["text"]
            below = [other for other in lines
                     if line["yMax"] - 2 <= other["yMin"] <= line["yMax"] + 110
                     and other["xMax"] > line["xMin"] - 30
                     and other["xMin"] < line["xMax"] + 30]
            legend = []
            previous_y = line["yMax"]
            for other in below:
                if CAPTION.match(other["text"]) or other["yMin"] - previous_y > 16:
                    break
                if not legend and LEGEND.search(other["text"]):
                    legend.append(other["text"])
                elif legend:
                    # A blank gap or paragraph indent usually marks the body text.
                    if other["yMin"] - previous_y > 8:
                        break
                    legend.append(other["text"])
                elif len(caption) < 260 and other["yMin"] - previous_y < 6:
                    caption += " " + other["text"]
                else:
                    break
                previous_y = other["yMax"]
            text = " ".join(legend)[:1800]
            # A number without a title/legend isn't a useful caption match.
            if not match[2] and not text and caption == line["text"]:
                continue
            records.append({"kind": "figure", "manual": manual.title,
                            "filename": manual.filename, "engines": manual.engines,
                            "pdf_page": page_number, "figure_number": match[1],
                            "caption": caption[:500], "text": (caption + "\n" + text).strip()})
    return records


class FigureIndex:
    def __init__(self, manuals_dir: Path, index_dir: Path):
        self.manuals_dir, self.index_dir = Path(manuals_dir), Path(index_dir)
        self.records = []
        self.vectorizer = self.matrix = None

    def build(self) -> dict:
        records, counts = [], {}
        for manual in MANUALS:
            source = self.manuals_dir / manual.filename
            xml = subprocess.run(["pdftotext", "-bbox-layout", str(source), "-"],
                                 check=True, capture_output=True, timeout=120).stdout
            found = extract_figures(xml, manual)
            reader = PdfReader(source)
            for record in found:
                record["rotation"] = upright_rotation(reader.pages[record["pdf_page"] - 1], record["caption"])
            records.extend(found)
            counts[manual.filename] = len(found)
        if not records:
            raise ValueError("В руководствах не найдены текстовые подписи рисунков")
        vectorizer = TfidfVectorizer(analyzer="char", ngram_range=(3, 5),
                                     sublinear_tf=True, dtype=np.float32)
        matrix = vectorizer.fit_transform([r["caption"] + " " + r["text"] for r in records])
        self.index_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        temp = self.index_dir / "figure_index.pkl.tmp"
        with temp.open("wb") as file:
            pickle.dump((records, vectorizer, matrix), file, protocol=pickle.HIGHEST_PROTOCOL)
        temp.chmod(0o600)
        temp.replace(self.index_dir / "figure_index.pkl")
        self.records, self.vectorizer, self.matrix = records, vectorizer, matrix
        return {"figures": len(records), "by_manual": counts,
                "rotated_figures": sum(bool(r["rotation"]) for r in records)}

    def load(self):
        with (self.index_dir / "figure_index.pkl").open("rb") as file:
            self.records, self.vectorizer, self.matrix = pickle.load(file)

    def search(self, engine: str, query: str, limit: int = 3) -> list[dict]:
        if self.matrix is None:
            self.load()
        query = normalize_query(query)
        if not query:
            return []
        eligible = np.array([i for i, r in enumerate(self.records)
                             if engine in r["engines"] and caption_applies(engine, r["caption"])], dtype=np.int32)
        if not len(eligible):
            return []
        scores = (self.matrix[eligible] @ self.vectorizer.transform([query]).T).toarray().ravel()
        hits = []
        for position in np.argsort(scores)[::-1]:
            if scores[position] < 0.12:
                break
            record = self.records[int(eligible[position])]
            hits.append({**record, "score": round(float(scores[position]), 3)})
            if len(hits) == limit:
                break
        return hits


@lru_cache(maxsize=16)
def render_page(manuals_dir: str, filename: str, pdf_page: int, scale: int = 1500,
                jpeg: bool = False, caption: str = "", rotation: int | None = None,
                turn: int = 0) -> bytes:
    """Only allow known manuals, never arbitrary paths supplied by the LLM/client."""
    if filename not in {m.filename for m in MANUALS} or pdf_page < 1:
        raise ValueError("Неизвестное руководство или страница")
    manual = Path(manuals_dir) / filename
    if not manual.is_file():
        raise FileNotFoundError(manual)
    if turn not in ANGLES or (rotation is not None and rotation not in ANGLES):
        raise ValueError("Допустимы повороты 0, 90, 180 и 270 градусов")
    automatic = detect_rotation(str(manual), pdf_page, caption) if rotation is None else rotation
    correction = (automatic + turn) % 360
    format_args = ["-jpeg", "-jpegopt", "quality=88"] if jpeg else ["-png"]
    data = None
    source, page_number = str(manual), str(pdf_page)
    if correction:
        try:
            reader = PdfReader(manual)
            if not 1 <= pdf_page <= len(reader.pages):
                raise ValueError("Страница за пределами PDF")
            writer = PdfWriter()
            page = writer.add_page(reader.pages[pdf_page - 1], excluded_keys=["/Annots", "/B"])
            page.rotate(correction)
            buffer = BytesIO()
            writer.write(buffer)
            data = buffer.getvalue()
            source, page_number = "-", "1"
        except PdfReadError as exc:
            raise ValueError("Не удалось повернуть страницу PDF") from exc
    return subprocess.run(["pdftoppm", "-f", page_number, "-l", page_number,
                           "-scale-to", str(scale), "-singlefile", *format_args, source],
                          input=data, capture_output=True, check=True, timeout=20).stdout
