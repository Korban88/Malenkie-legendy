"""Closed checkout: receipt validation, PDF assembly and owner-only delivery."""
import hashlib
import json
from contextlib import closing
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from threading import Event

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select
from sqlalchemy.orm import sessionmaker

from backend.app import book_release, db as db_module
from backend.app.config import get_settings
from backend.app.models import Order, Story
from backend.app.services import pdf_service, story_service, web_fulfillment
from backend.app.services.web_fulfillment import ApprovedBookWorker
from backend.app.services.web_test_invoice import bind_test_invoice
from e2e_pdf_smoke import CHAPTERS, _synthetic_image
from test_browser_parent_checkout import bind_form
from test_telegram_checkout import checkout_engine, checkout_postgres
from test_web_test_invoice import PAYMENT, _mock_invoice_readback


ORIGIN = 'https://closed.example.invalid'
HEADERS = {'Origin': ORIGIN}


def login(client, cfg, subject):
    client.post('/api/internal/web/parent-session',
                headers={'X-Legend-Web-Issuer-Key': cfg.web_session_issuer_token},
                json={'parent_subject': subject}).raise_for_status()
    bind_form(client, HEADERS)


@pytest.fixture(params=['checkout_engine', 'checkout_postgres'])
def checkout(request, tmp_path, monkeypatch):
    engine = request.getfixturevalue(request.param)
    cfg = get_settings()
    root = tmp_path / 'approved'
    root.mkdir()
    for key, value in {
        'backend_internal_token': 'a' * 32, 'web_session_issuer_token': 'b' * 32,
        'web_yookassa_test_readback_enabled': True, 'web_yookassa_test_account_id': '12345',
        'web_yookassa_test_secret': 'test_synthetic', 'web_checkout_origin': ORIGIN,
        'web_approved_books_dir': str(root), 'public_base_url': ORIGIN,
        'images_dir': str(tmp_path / 'images'), 'stories_dir': str(tmp_path / 'stories'),
        'payment_identity_registry_required': False,
    }.items():
        monkeypatch.setattr(cfg, key, value)
    monkeypatch.setattr(pdf_service, 'settings', cfg)
    monkeypatch.setattr(book_release, 'get_settings', lambda: cfg)

    def forbidden(*args, **kwargs):
        pytest.fail('A test payment must not start paid generation')

    monkeypatch.setattr(story_service, 'generate_story_payload', forbidden)
    monkeypatch.setattr(story_service, 'generate_images', forbidden)
    factory = sessionmaker(bind=engine, autoflush=False)
    monkeypatch.setattr(db_module, 'engine', engine)
    monkeypatch.setattr(db_module, 'SessionLocal', factory)
    spec = spec_from_file_location('backend.app._isolated_fulfillment_main',
                                   Path(db_module.__file__).with_name('main.py'))
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    # Prepare and confirm via the actual HTTP routes, before the next worker startup.
    with closing(TestClient(module.app, base_url=ORIGIN)) as owner:
        login(owner, cfg, '1' * 32)
        child = owner.post('/api/web/first-profile', headers=HEADERS,
                           json={'name': 'Лена', 'age': 7, 'gender': 'female'})
        child.raise_for_status()
        prepared = owner.post('/api/web/prepare', headers=HEADERS, json={
            'child_id': child.json()['child_id'], 'tariff': 'story', 'story_mode': 'new',
            'client_request_id': 'a' * 32,
            'questionnaire': {'purpose': 'friendship', 'style': 'adventure', 'image_style': 'watercolor'},
        })
        prepared.raise_for_status()
        body = {'order_id': prepared.json()['order_id']}
        digest = prepared.json()['checkout_digest']
        with factory() as db:
            order = db.get(Order, body['order_id'])
            args = dict(**body, owner_id=order.user_id, account_id=cfg.web_yookassa_test_account_id,
                        payment_id=PAYMENT, quote_digest=digest)
        with factory() as db:
            bind_test_invoice(db, **args)
        calls = _mock_invoice_readback(monkeypatch, args)
        paid = owner.post('/api/web/confirm-test-payment', headers=HEADERS, json=body)
        assert paid.json() == {**body, 'status': 'paid'}
    yield module, body, root / digest
    assert len(calls) == 1


def publish(folder):
    folder.mkdir()
    hashes = []
    for slot in range(5):
        path = folder / f'{slot + 1:02}.png'
        _synthetic_image(path, slot)
        hashes.append(hashlib.sha256(path.read_bytes()).hexdigest())
    manifest = {
        'version': 1, 'quote_digest': folder.name, 'title': 'Лена и фонарь',
        'story_text': '\n\n'.join(title + '\n\n' + text for title, text in CHAPTERS),
        'next_hook': 'Кто оставил фонарь у двери?', 'image_sha256': hashes,
    }
    (folder / 'book.json').write_text(json.dumps(manifest), encoding='utf-8')
    return manifest


def assert_untouched(module, order_id):
    with module.SessionLocal() as db:
        order = db.get(Order, order_id)
        assert order.meta['rub_production_v1'] == 'unstarted'
        assert 'rub_production_attempt_v1' not in order.meta
        assert db.scalar(select(Story.id)) is None


def test_restart_recovers_paid_order_once_and_download_is_private(checkout, monkeypatch):
    module, body, folder = checkout
    cfg = module.settings
    worker = ApprovedBookWorker(cfg, module.SessionLocal)
    worker.tick()  # No package yet. A missing input must not consume the claim.
    assert_untouched(module, **body)
    manifest = publish(folder)

    # A failure after the atomic claim, before staging, cannot strand the order.
    def interrupted(*args, **kwargs):
        raise RuntimeError('interrupted')

    with monkeypatch.context() as scoped:
        scoped.setattr(story_service.series_memory, 'advance', interrupted)
        worker.tick()
    assert_untouched(module, **body)

    finished = Event()
    original_tick = ApprovedBookWorker.tick

    def observe_tick(self):
        result = original_tick(self)
        finished.set()
        return result

    monkeypatch.setattr(ApprovedBookWorker, 'tick', observe_tick)
    monkeypatch.setattr(web_fulfillment, 'POLL_SECONDS', 3600)
    with TestClient(module.app, base_url=ORIGIN) as client:
        assert finished.wait(timeout=30)
        with module.SessionLocal() as db:
            story = db.scalars(select(Story)).one()
            assert story.status == 'ready' and story.order_id == body['order_id']
            assert story.story_text == manifest['story_text'] and story.next_hook == manifest['next_hook']
            assert len(story.images_urls) == 5
            assert story_service.series_memory.SNAPSHOT_KEY in story.memory
            digest = book_release.require_complete_pdf(story.pdf_url)
        login(client, cfg, '2' * 32)
        assert client.post('/api/web/download-book', headers=HEADERS, json=body).status_code == 404
        login(client, cfg, '1' * 32)
        download = client.post('/api/web/download-book', headers=HEADERS, json=body)
        assert download.status_code == 200 and download.content.startswith(b'%PDF')
        assert hashlib.sha256(download.content).hexdigest() == digest
        assert download.headers['cache-control'] == 'private, no-store'
    ApprovedBookWorker(cfg, module.SessionLocal).tick()
    assert len(list(Path(cfg.stories_dir).glob('*.pdf'))) == 1
    assert len(list(Path(cfg.images_dir).glob('*.png'))) == 5


@pytest.mark.parametrize('case', ['wrong_order', 'tampered_image', 'wrong_shop', 'refund', 'manual'])
def test_unapproved_or_mismatched_inputs_cannot_start_generation(checkout, case, monkeypatch):
    module, body, folder = checkout
    cfg = module.settings
    manifest = publish(folder)
    if case == 'wrong_order':
        manifest['quote_digest'] = '0' * 64
        (folder / 'book.json').write_text(json.dumps(manifest), encoding='utf-8')
    elif case == 'tampered_image':
        (folder / '03.png').write_bytes((folder / '01.png').read_bytes())
    elif case == 'wrong_shop':
        monkeypatch.setattr(cfg, 'web_yookassa_test_account_id', '12346')
    elif case == 'refund':
        with module.SessionLocal() as db:
            db.get(Order, body['order_id']).status = 'refunded'
            db.commit()
    elif case == 'manual':
        with module.SessionLocal() as db, pytest.raises(ValueError, match='approved inputs'):
            story_service.generate_story(db, {**body, 'external_user_id': 'web:' + '1' * 32, 'channel': 'web'})
        assert_untouched(module, **body)
        return
    ApprovedBookWorker(cfg, module.SessionLocal).tick()
    assert_untouched(module, **body)


def test_late_importer_never_renders_the_same_staged_book_twice(checkout):
    module, body, folder = checkout
    cfg = module.settings
    publish(folder)
    approved = web_fulfillment.load_approved_book(folder.parent, folder.name, cfg)
    payload = {**body, 'external_user_id': 'web:' + '1' * 32, 'channel': 'web'}
    replayed = []

    def replay_after_staging(session):
        # A second dispatcher already has its handoff. Replay just after
        # the durable staging commit, before the first importer reacquires
        # its order lock. A nested call during rendering would deadlock on PG.
        if not any(isinstance(row, Story) and row.status == 'pdf_pending'
                   for row in session.identity_map.values()):
            return
        with module.SessionLocal() as db:
            saved = story_service.generate_story(db, payload, approved_book=approved)
            assert saved.status == 'pdf_pending'
            replayed.append(saved.id)

    with module.SessionLocal() as first:
        event.listen(first, 'after_commit', replay_after_staging)
        story = story_service.generate_story(first, payload, approved_book=approved)
        assert replayed == [story.id]
    assert len(list(Path(cfg.stories_dir).glob('*.pdf'))) == 1
    with module.SessionLocal() as db:
        assert db.scalars(select(Story)).one().status == 'ready'
