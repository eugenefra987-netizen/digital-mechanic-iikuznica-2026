"""Figure retrieval must retain provenance and never expose another session's pages."""

from copy import deepcopy
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient
from sklearn.feature_extraction.text import TfidfVectorizer

from app import main
from app.figures import FigureIndex, caption_applies, extract_figures
from app.rag import MANUALS


def test_catalogue_extracts_captions_but_not_inline_references():
    xml = b'''<html xmlns="http://www.w3.org/1999/xhtml"><doc><page>
    <line xMin="20" xMax="200" yMin="10" yMax="20"><word>See figure 2.</word></line>
    <line xMin="20" xMax="200" yMin="60" yMax="70"><word>Figure 2.</word></line>
    </page></doc></html>'''
    # Use synthetic Cyrillic captions; customer extracts aren't committed.
    xml = xml.decode().replace('See figure 2.', 'См. рисунок 2 в тексте.').replace('Figure 2.', 'Рисунок 2 – Учебный насос').encode()
    manual = SimpleNamespace(title="Учебный документ", filename="synthetic.pdf", engines=("TEST-A",))
    records = extract_figures(xml, manual)
    assert len(records) == 1
    assert records[0]["figure_number"] == "2"
    assert records[0]["pdf_page"] == 1
    assert records[0]["engines"] == ("TEST-A",)


def test_figure_search_filters_engine_before_ranking_and_rejects_no_match(tmp_path):
    index = FigureIndex(tmp_path, tmp_path)
    index.records = [
        {"engines": ("A",), "caption": "Учебный насос", "text": "Учебный насос", "pdf_page": 1},
        {"engines": ("B",), "caption": "Коленчатый вал", "text": "Коленчатый вал вкладыши", "pdf_page": 2},
    ]
    index.vectorizer = TfidfVectorizer(analyzer="char", ngram_range=(3, 5), dtype=np.float32)
    index.matrix = index.vectorizer.fit_transform([r["text"] for r in index.records])
    assert index.search("B", "покажи коленвал со вкладышами")[0]["pdf_page"] == 2
    assert index.search("A", "коленвал со вкладышами") == []
    assert index.search("B", "квантовый левитатор") == []
    assert not caption_applies("ЯМЗ-236М2", "Рисунок 1. Сцепление ЯМЗ-238")
    assert not caption_applies("ЯМЗ-236М2", "Рисунок 2. Вал коленчатый 238-1005008")


def test_unknown_figure_cannot_request_an_arbitrary_page(monkeypatch):
    state = {"vehicle_id": "M333YK47", "sources": {}}
    monkeypatch.setattr(main, "render_page", lambda *args: pytest.fail("must not render"))
    assert "error" in main._inspect_figure(state, "../../etc/passwd")
    state["sources"]["wrong-engine"] = {"kind": "figure", "engines": ("ЗМЗ-40905.10",)}
    assert "error" in main._inspect_figure(state, "wrong-engine")
    main.AGENT_SESSIONS["figure-private-session"] = {"sources": {}}
    assert TestClient(main.app).get("/api/source/figure-private-session/unknown/page").status_code == 404


def test_inspect_supplies_original_image_to_gateway_only_in_current_turn(monkeypatch):
    monkeypatch.setattr(main, "GATEWAY_URL", "https://gateway.example")
    monkeypatch.setattr(main, "GATEWAY_TOKEN", "test-token")
    rendered = []
    def fake_render(*args):
        rendered.append(args)
        return b"original-jpeg-fixture"
    monkeypatch.setattr(main, "render_page", fake_render)
    browser_id = "figure-gateway-roundtrip"
    state = main._state(browser_id, "M333YK47", "S-0005")
    state["sources"] = {"S1": {"kind": "figure", "engines": ("ЯМЗ-236М2",),
                              "manual": "Synthetic manual", "filename": MANUALS[0].filename,
                              "pdf_page": 2, "caption": "Учебный рисунок", "rotation": 90,
                              "text": "Учебные обозначения"}}
    replies = iter([
        {"status": "completed", "output": [{"type": "function_call", "call_id": "figure_call",
         "name": "inspect_figure", "arguments": '{"source_id":"S1"}'}]},
        {"status": "completed", "output": [{"type": "message", "role": "assistant",
         "content": [{"type": "output_text", "text": "Разбор оригинального рисунка."}]}]},
    ])
    requests = []

    class FakeClient:
        def __init__(self, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def post(self, url, **kwargs):
            requests.append(deepcopy(kwargs["json"]))
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: next(replies))

    monkeypatch.setattr(main.httpx, "Client", FakeClient)
    result = main.agent(main.AgentRequest(browser_id=browser_id, vehicle_id="M333YK47",
                                        session_id="S-0005", message="Объясни позиции схемы S1"))
    image = requests[1]["input"][-1]["content"][-1]
    assert image["type"] == "input_image"
    assert image["image_url"].startswith("data:image/jpeg;base64,")
    assert image["detail"] == "high"
    assert rendered[0][-2:] == ("Учебный рисунок", 90)
    assert result["figures"][0]["caption"] == "Учебный рисунок"
    assert state["pending_images"] == {}
    assert "base64" not in str(state["history"])


@pytest.mark.skipif(not (main.INDEX_DIR / "figure_index.pkl").is_file(), reason="private figure catalogue is local only")
def test_real_catalogue_finds_crankshaft_with_bearings_and_correct_page():
    for engine, expected_page in (("ЯМЗ-536", 92), ("ЗМЗ-40905.10", 165)):
        hit = main.FIGURE_INDEX.search(engine, "коленчатый вал вкладыши", 1)[0]
        assert hit["pdf_page"] == expected_page
        assert engine in hit["engines"]
    # Eight-cylinder drawing from a shared manual must not be shown as a 236.
    assert main.FIGURE_INDEX.search("ЯМЗ-236М2", "коленчатый вал вкладыши") == []
