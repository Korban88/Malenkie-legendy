"""New briefs, interruption and review via the same paths used by the private desk."""
from contextlib import closing
import json
import sqlite3
import sys
from types import SimpleNamespace

from PIL import Image
import pytest
from sqlalchemy import select

from backend.app import book_operator as desk, book_production as production
from backend.app.book_pilot import BookPilot, _authorization
from backend.app.models import Order, Story
from backend.app.services.web_fulfillment import ApprovedBookWorker
from e2e_pdf_smoke import CHAPTERS
from test_book_operator import accept, read, write
from test_telegram_checkout import checkout_engine, checkout_postgres
from test_web_fulfillment import checkout, assert_untouched, publish


def test_editorial_workspace_rejects_unreviewed_legacy_package(job, checkout, monkeypatch):
    args, folder, target = job
    cfg, factory, order_id, workspace = args
    monkeypatch.setattr(cfg, 'web_editorial_workspace', str(workspace))
    publish(target)
    ApprovedBookWorker(cfg, factory).tick()
    assert_untouched(checkout[0], order_id)


def test_worker_advances_new_order_only_after_bound_review(job, monkeypatch):
    args, folder, target = job
    cfg, factory, order_id, workspace = args
    monkeypatch.setattr(cfg, 'web_editorial_workspace', str(workspace))
    worker = ApprovedBookWorker(cfg, factory)
    worker.tick()
    job = read(folder / 'writer.json')
    write(folder / 'manuscript.json', {'request_sha256': job['request_sha256'],
                                      'result': response('Лена')})
    worker.tick()
    scenes = read(folder / 'illustrations.json')['scenes']
    for i, scene in enumerate(scenes):
        Image.new('RGB', (260, 320), (40 * i, 50, 30)).save(folder / scene['file'])
    worker.tick()
    worker.tick()
    assert not target.exists()
    cover = folder / '01.png'
    original = cover.read_bytes()
    Image.new('RGB', (260, 320), 'red').save(cover)
    with pytest.raises(desk.DeskError, match='Материалы'):
        production.produce(*args)
    accept(folder)
    worker.tick()
    assert not target.exists()
    cover.write_bytes(original)
    ApprovedBookWorker(cfg, factory).tick()
    assert target.is_dir()
    with factory() as db:
        assert db.scalars(select(Story).where(Story.order_id == order_id)).one().status == 'ready'


def response(name):
    return {
        'title': f'{name} и лесной фонарь',
        'story_text': '\n\n'.join(f'{title}\n\n{text}' for title, text in CHAPTERS).replace('Лена', name),
        'next_hook': 'Откуда на дорожке взялся крошечный фонарь с ручкой из соломинки?',
        'recap': ['Друзья зажгли фонарь.'],
        'memory': {'world_state': {'resolved': ['Осветили тропинку.']}},
        'image_prompts': ['Lantern on the cover', 'On the porch', 'In the grove',
                          'Lighting the lamp', 'At the window'],
    }


@pytest.fixture
def job(checkout, tmp_path):
    module, body, target = checkout
    work = tmp_path / 'work'
    work.mkdir()
    args = module.settings, module.SessionLocal, body['order_id'], work
    return args, work / str(body['order_id']), target


def test_resume_from_first_unfinished_scene_and_render_only_after_approval(job, checkout):
    args, folder, target = job
    calls = []

    def author(prompt, quote):
        assert 'Лена' in prompt and quote == target.name
        calls.append('author')
        return response('Лена')

    def artist(prompt, reference, output, quote):
        calls.append(output.name)
        assert quote == target.name
        if output.stem == '01':
            assert reference is None and 'Lantern on the cover' in prompt
        else:
            assert reference == folder / '01.png' and reference.is_file()
        if output.stem == '03' and calls.count(output.name) == 1:
            output.write_bytes(b'interrupted')
            raise TimeoutError
        Image.new('RGB', (260, 320), (int(output.stem) * 40, 20, 80)).save(output)

    pilot = SimpleNamespace(write=author, draw=artist)
    with pytest.raises(TimeoutError):
        production.produce(*args, pilot=pilot)
    assert not (folder / '03.png').exists() and not target.exists()
    assert production.produce(*args, pilot=pilot) == 'review'
    assert production.produce(*args, pilot=pilot) == 'review'
    assert calls == ['author', '01.png', '02.png', '03.png', '03.png', '04.png', '05.png']
    assert not target.exists()
    assert_untouched(checkout[0], args[2])
    with pytest.raises(ValueError):
        desk.process_order(*args, action='publish')
    accept(folder)
    desk.process_order(*args, action='publish')
    ApprovedBookWorker(*args[:2]).tick()
    with args[1]() as db:
        saved = db.scalars(select(Story)).one()
        assert saved.status == 'ready' and saved.title == response('Лена')['title']
        assert saved.memory['editorial_brief']['purpose'] == 'friendship'


def test_work_handoff_rejects_old_brief_wrong_protagonist_and_duplicate_scene(job):
    args, folder, target = job
    assert production.produce(*args) == 'writer'
    request = read(folder / 'writer.json')
    manuscript = {'request_sha256': '0' * 64, 'result': response('Лена')}
    source = folder / 'manuscript.json'
    write(source, manuscript)
    with pytest.raises(desk.DeskError, match='другой анкете'):
        production.produce(*args)
    manuscript.update(request_sha256=request['request_sha256'], result=response('Соня'))
    write(source, manuscript)
    with pytest.raises(ValueError, match='имя'):
        production.produce(*args)
    manuscript['result'] = response('Лена')
    manuscript['result']['image_prompts'][2] = ' on the porch '
    write(source, manuscript)
    with pytest.raises(desk.DeskError, match='разных сцен'):
        production.produce(*args)
    assert not (folder / 'draft.json').exists()
    manuscript['result'] = response('Лена')
    write(source, manuscript)
    assert production.produce(*args) == 'illustrator'
    assert len(read(folder / 'illustrations.json')['scenes']) == 5
    assert not target.exists()


def test_refund_after_writing_stops_illustration(job):
    args, folder, target = job

    def refunded(prompt, quote):
        with args[1]() as db:
            db.get(Order, args[2]).status = 'refunded'
            db.commit()
        return response('Лена')

    with pytest.raises(ValueError):
        production.produce(*args, pilot=SimpleNamespace(write=refunded, draw=pytest.fail))
    assert not (folder / '01.png').exists() and not target.exists()


def test_another_child_and_selected_story_are_bound_to_author_and_art():
    brief = dict(child_name='Миша', age=7, gender='male', style='adventure', image_style='watercolor',
                 purpose='brave', story_mode='continue', favorite_animal='барсук')
    previous = dict(title='На реке', story_text='Миша вернул весло.', next_hook='Чей это плот?')
    context = dict(questionnaire=brief, episode_number=2, previous=previous,
                   previous_memory={'char_desc': 'A child wearing a yellow coat. Constant animal companion: fox'},
                   previous_recap=['Нашёл весло.'], series_notes='', quote_digest='a' * 64)
    payload, job = production._writer_input(context)
    assert 'Чей это плот?' in job['prompt'] and 'Миша' in job['prompt']
    with pytest.raises(ValueError, match='повторяет'):
        production.require_story_identity(previous['story_text'], brief, previous)
    draft, art = production._prepare_materials(
        {'request_sha256': job['request_sha256'], 'result': response('Миша')}, payload, context)
    assert draft['memory']['editorial_brief']['previous_sha256']
    assert all('yellow coat' in scene['prompt'] and 'fox' not in scene['prompt'] for scene in art['scenes'])
    brief['story_mode'] = 'new'
    payload, fresh = production._writer_input(context)
    assert fresh['request_sha256'] != job['request_sha256']
    assert 'Чей это плот?' not in fresh['prompt'] and not payload['previous_memory']


def test_pilot_requires_single_use_bounded_per_slot_approval(tmp_path, monkeypatch):
    ledger = SimpleNamespace(connect=lambda: sqlite3.connect(tmp_path / 'ledger.sqlite'))
    quote = 'a' * 64
    with closing(ledger.connect()) as db:
        db.execute('CREATE TABLE pilot_authorizations(test_id TEXT PRIMARY KEY, provider TEXT,'
                   'cap INTEGER, max_requests INTEGER)')
        db.executemany('INSERT INTO pilot_authorizations VALUES (?, ?, ?, ?)', [
            (f'book-{quote}-text', 'deepseek', 150000, 1),
            (f'book-{quote}-01', 'gemini_image', 270000, 1),
            (f'book-{quote}-02', 'gemini_image', 270001, 1),
            (f'book-{quote}-03', 'gemini_image', 100, 2),
            (f'book-{quote}-04', 'deepseek', 100, 1),
        ])
        db.commit()
    for slot in ('02', '03', '04', '05'):
        with pytest.raises(desk.DeskError):
            _authorization(ledger, quote, slot)
    with pytest.raises(desk.DeskError):
        _authorization(ledger, 'b' * 64, 'text')

    def chat(messages, *, max_tokens, temperature, test_id):
        assert test_id == f'book-{quote}-text'
        return dict(reservation_id='synthetic', text=json.dumps(response('Лена')))

    def generate(prompt, path, *, reference, test_id):
        assert test_id == f'book-{quote}-01' and reference is None
        Image.new('RGB', (300, 300), 'blue').save(path, 'JPEG')
        return dict(reservation_id='synthetic', ok=True)

    providers = SimpleNamespace(budget_ledger=ledger,
                                DeepSeekClient=lambda: SimpleNamespace(available=True, chat=chat))
    monkeypatch.setitem(sys.modules, 'legend_ops', SimpleNamespace(
        providers=providers, gemini_image=SimpleNamespace(generate=generate)))
    pilot = BookPilot()
    assert pilot.write('story', quote) == response('Лена')
    pilot.draw('cover', None, tmp_path / '01.png', quote)
    with Image.open(tmp_path / '01.png') as image:
        assert image.format == 'PNG'


@pytest.mark.parametrize('defect', ['revise', 'missing_check', 'empty_evidence',
                                  'old_schema', 'wrong_criterion', 'empty_reviewer',
                                  'empty_art_evidence', 'invalid_card', 'complete'])
def test_desk_preflight_waits_for_complete_accepted_review(tmp_path, monkeypatch, defect):
    card = {
        'review_schema': production.REVIEW_SCHEMA,
        'reviewer': 'synthetic reviewer',
        'art_decision': 'pass',
        'art_evidence': 'synthetic evidence',
        'checks': {key: {'criterion': criterion, 'decision': 'pass',
                        'location': 'synthetic location', 'evidence': 'synthetic evidence'}
                   for key, criterion in production.CRITERIA.items()},
    }
    if defect == 'revise':
        card['checks']['speech']['decision'] = 'revise'
    elif defect == 'missing_check':
        del card['checks']['speech']
    elif defect == 'empty_evidence':
        card['checks']['speech']['evidence'] = ' '
    elif defect == 'old_schema':
        card['review_schema'] = 'obsolete'
    elif defect == 'wrong_criterion':
        card['checks']['speech']['criterion'] = 'obsolete'
    elif defect == 'empty_reviewer':
        card['reviewer'] = ' '
    elif defect == 'empty_art_evidence':
        card['art_evidence'] = ' '
    elif defect == 'invalid_card':
        card = []
    review = tmp_path / 'review.json'
    write(review, card)
    original = review.read_bytes()
    calls = []
    monkeypatch.setattr(production, '_folder', lambda *args: tmp_path)
    monkeypatch.setattr(production, 'process_order', lambda *args, **kw: calls.append(kw['action']))
    monkeypatch.setattr(production, 'produce', pytest.fail)
    for _ in range(3):
        production.advance_desk(None, None, 1, tmp_path)
    assert calls == (['publish'] * 3 if defect == 'complete' else [])
    assert review.read_bytes() == original


@pytest.mark.parametrize('missing,ready_images,expected_calls', [
    ((), 0, 0),
    ((), 1, 0),
    ((), 5, 1),
    (('draft.json',), 0, 1),
    (('writer.json',), 1, 1),
    (('writer.json', 'draft.json'), 0, 1),
    (('illustrations.json',), 0, 1),
    (('manuscript.json',), 0, 0),
    (('writer.json', 'manuscript.json'), 0, 1),
])
def test_restored_desk_routing(tmp_path, monkeypatch, missing, ready_images, expected_calls):
    for name in ('writer.json', 'manuscript.json', 'draft.json', 'illustrations.json'):
        if name not in missing:
            (tmp_path / name).write_bytes(b'{}')
    for slot in range(1, ready_images + 1):
        (tmp_path / f'{slot:02}.png').write_bytes(b'synthetic routing fixture')
    original = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    calls = []
    monkeypatch.setattr(production, '_folder', lambda *args: tmp_path)
    monkeypatch.setattr(production, 'produce', lambda *args: calls.append(args))
    monkeypatch.setattr(production, 'process_order', pytest.fail)
    production.advance_desk(None, None, 1, tmp_path)
    assert len(calls) == expected_calls
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == original
