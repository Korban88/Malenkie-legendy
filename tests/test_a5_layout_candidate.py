"""Offline regression for the A5 compositor; no checkout or provider calls."""
import re

import pytest
from fpdf import FPDF
from PIL import Image
from pypdf import PdfReader

from backend.app.services import pdf_service
from backend.app.services.a5_layout import render_a5, SIGNOFF

COLORS = {'BG': (252, 248, 233), 'TTL': (68, 32, 10), 'BODY': (28, 16, 8),
          'RHD': (95, 65, 30), 'ACC': (148, 108, 40)}
TITLE = 'Лена и тихий фонарь'


def make_book(tmp_path, ratio=(960, 540), long=False):
    pdf = FPDF()
    pdf.add_font('DejaVu', '', pdf_service._find_font(pdf_service._REGULAR_CANDIDATES, 'regular'))
    pdf.add_font('DejaVu', 'B', pdf_service._find_font(pdf_service._BOLD_CANDIDATES, 'bold'))
    images = []
    for i in range(5):
        path = tmp_path / f'{i}.png'
        Image.new('RGB', ratio, (40+i*30, 90, 120)).save(path)
        images.append(path)
    paragraphs = [f'Лена заметила свет. Друг помог найти дорогу. Метка номер {i}.'
                  for i in range(1, 5)]
    if long:
        paragraphs[2] = ' '.join(f'Слово{i:03d} осталось в книге.' for i in range(180))
    chapters = [(f'Глава {i}. Свет', [p]) for i, p in enumerate(paragraphs, 1)]
    if long:
        chapters[0][1].insert(0, 'У пруда было темно.')
        chapters.insert(0, ('', ['Сначала герои встретились у дома.']))
    render_a5(pdf, title=TITLE, chapters=chapters, images=images,
              episode_number=2, dedication='Персональная сказка для Лены',
              farewell='До встречи в будущих приключениях!',
              hook='За окном мерцал новый огонёк.', colors=COLORS)
    path = tmp_path / 'book.pdf'
    pdf.output(str(path))
    return PdfReader(path, strict=True)


@pytest.mark.parametrize('ratio', [(960, 540), (540, 960), (600, 600)])
def test_a5_layout_has_nine_pages_and_five_scene_slots(tmp_path, ratio):
    reader = make_book(tmp_path, ratio=ratio)
    assert len(reader.pages) == 9
    assert [len(p.images) for p in reader.pages] == [1, 1, 0, 1, 0, 1, 0, 1, 0]
    for page in reader.pages:
        assert float(page.mediabox.width) == pytest.approx(148*72/25.4, abs=.02)
        assert float(page.mediabox.height) == pytest.approx(210*72/25.4, abs=.02)
    text = '\n'.join(p.extract_text() for p in reader.pages)
    assert text.count(SIGNOFF) == 1
    assert SIGNOFF in reader.pages[-1].extract_text()
    assert text.index('За окном мерцал новый огонёк.') < text.index('Конец') < text.index(SIGNOFF)
    sizes = {}
    def visit(text, cm, tm, font, size):
        for label in ('Метка номер 4.', SIGNOFF):
            if label in text:
                sizes[label] = size
    reader.pages[-1].extract_text(visitor_text=visit)
    assert sizes == {'Метка номер 4.': 16, SIGNOFF: 12}


def test_long_a5_chapter_flows_without_dropping_words_or_reusing_art(tmp_path):
    reader = make_book(tmp_path, long=True)
    assert len(reader.pages) > 10
    assert sum(len(p.images) for p in reader.pages) == 5
    assert len(reader.pages[2].images) == 1
    assert 'У пруда было темно.' in reader.pages[2].extract_text()
    assert 'Лена заметила свет.' in reader.pages[3].extract_text()
    text = ' '.join(' '.join(line for line in page.extract_text().splitlines()
                             if line.strip() != TITLE and not re.fullmatch(r'— \d+ —', line.strip()))
                    for page in reader.pages)
    assert re.findall(r'Слово\d{3}', text) == [f'Слово{i:03d}' for i in range(180)]
    assert len(re.findall(r'осталось\s+в\s+книге\.', text)) == 180
    assert text.count(SIGNOFF) == 1
    assert SIGNOFF in reader.pages[-1].extract_text()
