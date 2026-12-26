"""The last page carries one typeset continuation line, above its folio."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from pypdf import PdfReader

from backend.app.services import pdf_service


NOTICE = 'Продолжение — в следующей сказке.'
HOOK = 'Утром из-под скамьи раздался знакомый звон.'


@pytest.fixture
def render_book(tmp_path, monkeypatch):
    monkeypatch.setattr(pdf_service, 'settings', SimpleNamespace(
        stories_dir=str(tmp_path), images_dir=str(tmp_path), public_base_url='https://example.invalid'))

    def render(story, **fields):
        locator = pdf_service.generate_pdf('Лодка', story, [], **fields)
        return PdfReader(tmp_path / Path(locator).name, strict=True).pages

    return render


@pytest.mark.parametrize(('crowded', 'hook', 'already_in_manuscript'), [
    (False, '', False),
    (False, HOOK, False),
    (True, '', False),
    (True, HOOK + '\n\n' + NOTICE, True),
    (False, NOTICE, True),
])
def test_last_page_notice_appears_once_after_the_story(render_book, crowded, hook, already_in_manuscript):
    words = ['Глава 1. Утро', 'На берегу лежала лодка.', 'Глава 2. Весло', 'Рядом нашлось весло.',
             'Глава 3. Верёвка', 'Лодку привязали к столбику.', 'Глава 4. Причал']
    if crowded:
        words.extend(['По реке плыли листья.'] * 16)
    words.append('Лодка осталась у причала.')
    if already_in_manuscript:
        words.insert(2, NOTICE)  # A sign-off copied from an earlier draft section.
        words[-1] += ' ' + NOTICE
        words.append(NOTICE)
    pages = render_book('\n\n'.join(words), next_hook=hook)
    texts = [page.extract_text() or '' for page in pages]
    assert len(pages) >= 5
    assert all(abs(float(p.mediabox.width) - 148 * 72 / 25.4) < .02 for p in pages)
    assert sum(page.count(NOTICE) for page in texts) == 1
    assert NOTICE in texts[-1]
    all_text = '\n'.join(texts)
    assert all_text.index('Лодка осталась у причала.') < all_text.index(NOTICE)
    # A5 can wrap the artistic hook over physical lines. Preserve the exact
    # one-line notice check above; normalize whitespace only for prose.
    normalized = ' '.join(all_text.split())
    assert normalized.count(HOOK) == int(HOOK in hook)
    if HOOK in hook:
        final = ' '.join(texts[-1].split())
        assert HOOK in final and final.index(HOOK) < final.index(NOTICE)
    assert all_text.count('По реке плыли листья.') == 16 * int(crowded)

    placements = {}

    def collect(text, cm, tm, font, size):
        for label in [f'— {len(pages)} —', NOTICE, 'До встречи в будущих приключениях!']:
            if label in text:
                placements[label] = (tm[5], size)

    pages[-1].extract_text(visitor_text=collect)
    # PDF coordinates grow from the bottom. Keep clear of both farewell and page number.
    folio_y, folio_size = placements[f'— {len(pages)} —']
    notice_y, notice_size = placements[NOTICE]
    farewell_y, farewell_size = placements['До встречи в будущих приключениях!']
    assert folio_y + 12 < notice_y < farewell_y - 12
    assert folio_size < notice_size == 12 < farewell_size
    assert not pages[-1].get('/Annots')


def test_crowded_page_keeps_a_wrapped_personal_farewell_with_the_notice(render_book, monkeypatch):
    monkeypatch.setattr(pdf_service, '_ensure_fairy_font', lambda: None)
    name = ('Широкая Шура Любомира ' * 6).strip()[:120]
    story = '\n\n'.join(['Глава 1. Причал'] + ['Лодка ждёт у берега.'] * 14)
    pages = render_book(story, child_name=name)
    assert len(pages) >= 2
    assert sum(p.extract_text().count('Лодка ждёт у берега.') for p in pages) == 14
    final_page = ' '.join(pages[-1].extract_text().split())
    assert name in final_page and 'Конец' in final_page and NOTICE in final_page


@pytest.mark.parametrize('name', ['Павел', 'Лев', 'Любовь', 'Анна-Мария', ''])
def test_book_addresses_child_by_the_entered_name(render_book, name):
    pages = render_book('Глава 1. Причал\n\nЛодка ждёт у берега.', child_name=name)
    cover = ' '.join(pages[0].extract_text().split())
    ending = ' '.join(pages[-1].extract_text().split())
    if name:
        assert f'{name}, эта сказка для тебя.' in cover
        assert f'{name}, до встречи в будущих приключениях!' in ending
    else:
        assert 'Персональная сказка' in cover
        assert 'До встречи в будущих приключениях!' in ending
