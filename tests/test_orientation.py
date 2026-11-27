"""Display rotation follows lettering, preserves the source, and keeps the full page."""

from hashlib import sha256
from struct import unpack

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from app import main
from app.figures import render_page
from app.orientation import upright_rotation
from app.rag import MANUALS


CAPTION = "Figure 12 - Synthetic bearing diagram"


def make_pdf(path, angle=0, metadata_rotation=0, body=False, only_numbers=False):
    writer = PdfWriter()
    page = writer.add_blank_page(300, 500)
    font = DictionaryObject({NameObject('/Type'): NameObject('/Font'),
                             NameObject('/Subtype'): NameObject('/Type1'),
                             NameObject('/BaseFont'): NameObject('/Helvetica')})
    page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'): DictionaryObject({NameObject('/F1'): font})})
    matrix = {0: '1 0 0 1 30 30', 90: '0 1 -1 0 240 30',
              180: '-1 0 0 -1 270 470', 270: '0 -1 1 0 30 470'}[angle]
    text = "1234567890" if only_numbers else CAPTION
    commands = f'q {matrix} cm BT /F1 10 Tf ({text}) Tj ET Q\n'
    if body:
        commands += 'BT /F1 10 Tf 20 250 Td (' + 'Upright header text. ' * 15 + ') Tj ET\n'
    stream = DecodedStreamObject()
    stream.set_data(commands.encode())
    page[NameObject('/Contents')] = stream
    if metadata_rotation:
        page.rotate(metadata_rotation)
    writer.write(path)


@pytest.mark.parametrize('angle,metadata,expected', [(0, 0, 0), (90, 0, 90),
                         (180, 0, 180), (270, 0, 270), (0, 90, 270), (90, 90, 0)])
def test_orientation_uses_content_direction_and_existing_page_rotation(tmp_path, angle, metadata, expected):
    path = tmp_path / 'synthetic.pdf'
    make_pdf(path, angle, metadata)
    assert upright_rotation(PdfReader(path).pages[0], CAPTION) == expected


def test_requested_caption_wins_over_unrelated_upright_header(tmp_path):
    path = tmp_path / 'synthetic.pdf'
    make_pdf(path, 90, body=True)
    page = PdfReader(path).pages[0]
    assert upright_rotation(page) == 0
    assert upright_rotation(page, CAPTION) == 90


def test_number_only_diagram_does_not_trigger_guessed_rotation(tmp_path):
    path = tmp_path / 'synthetic.pdf'
    make_pdf(path, 90, only_numbers=True)
    assert upright_rotation(PdfReader(path).pages[0]) == 0


def test_render_rotates_page_without_changing_original_and_manual_turn_is_additional(tmp_path):
    path = tmp_path / MANUALS[0].filename
    make_pdf(path, 90)
    digest = sha256(path.read_bytes()).hexdigest()
    automatic = render_page(str(tmp_path), path.name, 1, 600, caption=CAPTION)
    manual = render_page(str(tmp_path), path.name, 1, 600, caption=CAPTION, turn=90)
    width, height = unpack('>II', automatic[16:24])
    assert width == 600 and abs(height - 360) <= 1
    width, height = unpack('>II', manual[16:24])
    assert height == 600 and abs(width - 360) <= 1
    assert sha256(path.read_bytes()).hexdigest() == digest


def test_page_endpoint_rejects_non_cardinal_rotation(client, store):
    case = store.create_case(client.actor, 'M333YK47', 100000)
    store.save_agent_state(case['case_id'], 'test', {'sources': {'S1': {'filename': MANUALS[0].filename}}})
    assert client.get(f"/api/source/{case['case_id']}/S1/page?turn=45").status_code == 422


@pytest.mark.skipif(not (main.MANUALS_DIR / MANUALS[1].filename).is_file(), reason='private PDF is local only')
def test_real_sideways_drawing_is_displayed_with_horizontal_caption():
    path = main.MANUALS_DIR / MANUALS[1].filename
    assert upright_rotation(PdfReader(path).pages[225]) == 90
