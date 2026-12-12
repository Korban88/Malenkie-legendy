"""Pre-payment web checkout regressions; no external payment calls."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.app.models import Child, Order, User
from backend.app.routers.payment import OrderCreateRequest, create_order_endpoint, confirm_order_endpoint, OrderConfirmRequest
from test_telegram_checkout import checkout_engine, checkout_postgres
from test_family_library import books_dir, family, illustrated_pdf, purchase


CODES = ('clip_01a', 'clip_01b', 'clip_02a', 'clip_02b', 'clip_03a', 'clip_03b')


def seed(engine, books_dir):
    with Session(engine) as db:
        parent, child = family(db, 'synthetic-web-parent')
        other, stranger = family(db, 'synthetic-other-parent')
        first = purchase(db, parent, child, 'Earlier synthetic book')
        second = purchase(db, parent, child, 'Later synthetic book')
        for book in (first, second):
            book.story_text = 'Synthetic story'
            book.episode_number = 1
            (books_dir / book.pdf_url.rsplit('/', 1)[1]).write_bytes(illustrated_pdf())
        values = child.id, stranger.id, first.id, second.id
        db.commit()
        return values


def checkout_request(child, **changes):
    return OrderCreateRequest.model_validate({
        'external_user_id': 'synthetic-web-parent',
        'child_id': child, 'tariff': 'story', 'provider': 'link',
        'story_mode': 'new', 'client_request_id': 'b' * 32,
        **changes,
    })


@pytest.mark.parametrize('code', CODES)
@pytest.mark.parametrize('mode', ['new', 'continue'])
def test_web_source_and_series_replay(checkout_engine, books_dir, code, mode):
    child, stranger, first, second = seed(checkout_engine, books_dir)
    parent = first if mode == 'continue' else None
    req = checkout_request(child, story_mode=mode, source_story_id=parent, utm_content=code)
    with Session(checkout_engine) as db:
        result = create_order_endpoint(req, db)
    with Session(checkout_engine) as db:
        assert create_order_endpoint(req, db) == result
        order = db.get(Order, result['order_id'])
        assert order.status == 'created'
        assert order.meta['attribution_v1'] == {'source_code': code}
        assert order.meta['series_v1']['parent_story_id'] == parent
        assert order.meta['series_v1']['episode_number'] == (2 if parent else 1)
        assert db.scalar(select(func.count()).select_from(Order)) == 3
        with pytest.raises(HTTPException) as exc:
            create_order_endpoint(checkout_request(child, source_code=next(c for c in CODES if c != code)), db)
        assert exc.value.status_code == 400
        with pytest.raises(HTTPException) as exc:
            confirm_order_endpoint(result['order_id'], OrderConfirmRequest(), db)
        assert exc.value.status_code == 503
        assert db.get(Order, result['order_id']).status == 'created'


def test_web_rejects_foreign_profile(checkout_engine, books_dir):
    child, stranger, first, second = seed(checkout_engine, books_dir)
    with Session(checkout_engine) as db:
        with pytest.raises(HTTPException) as exc:
            create_order_endpoint(checkout_request(stranger, source_code=CODES[0]), db)
        assert exc.value.status_code == 404
    with Session(checkout_engine) as db:
        assert db.scalar(select(func.count()).select_from(Order)) == 2


def test_unconfigured_payment_is_not_offered_and_paid_replay_never_prompts(checkout_engine, books_dir):
    child, *_ = seed(checkout_engine, books_dir)
    req = checkout_request(child)
    with Session(checkout_engine) as db:
        draft = create_order_endpoint(req, db)
        assert draft['payment_url'] is None
        assert draft['instructions'] == 'Заказ сохранён. Оплата пока недоступна.'
        stored = db.get(Order, draft['order_id'])
        assert stored.meta['payment_url'].startswith('https://pay.example/')
        stored.status = 'paid'
        db.commit()
    with Session(checkout_engine) as db:
        paid = create_order_endpoint(req, db)
        assert paid['order_id'] == draft['order_id']
        assert paid['payment_url'] is None
        assert paid['instructions'] == 'Заказ уже оплачен. Повторный платёж не требуется.'


@pytest.mark.parametrize('saved_text, expected', [
    ('Инструкция провайдера', 'Инструкция провайдера'),
    ('После оплаты вызовите /api/payments/confirm', None),
])
def test_existing_payment_link_keeps_usable_details(checkout_engine, books_dir, saved_text, expected):
    child, *_ = seed(checkout_engine, books_dir)
    req = checkout_request(child)
    with Session(checkout_engine) as db:
        draft = create_order_endpoint(req, db)
        stored = db.get(Order, draft['order_id'])
        stored.meta = {**stored.meta, 'payment_url': 'https://sandbox.invalid/test-invoice',
                       'instructions': saved_text}
        db.commit()
    with Session(checkout_engine) as db:
        replay = create_order_endpoint(req, db)
        assert replay['payment_url'] == 'https://sandbox.invalid/test-invoice'
        assert replay['instructions'] == expected


@pytest.mark.parametrize('fixture', ['checkout_engine', 'checkout_postgres'])
@pytest.mark.parametrize('conflict', [False, True])
def test_concurrent_web_selected_book(request, books_dir, fixture, conflict):
    engine = request.getfixturevalue(fixture)
    child, stranger, first, second = seed(engine, books_dir)
    barrier = Barrier(2)
    codes = (CODES[0], CODES[1] if conflict else CODES[0])

    def attempt(code):
        with Session(engine) as db:
            barrier.wait(timeout=5)
            try:
                result = create_order_endpoint(checkout_request(child, story_mode='continue',
                    source_story_id=first, source_code=code), db)
                return ('saved', result['order_id'], code)
            except HTTPException as exc:
                assert exc.status_code == 400
                return ('conflict', None, code)

    with ThreadPoolExecutor(max_workers=2) as workers:
        outcomes = list(workers.map(attempt, codes))
    assert sorted(row[0] for row in outcomes) == (['conflict', 'saved'] if conflict else ['saved', 'saved'])
    saved = [row for row in outcomes if row[0] == 'saved']
    assert len({row[1] for row in saved}) == 1
    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(Order)) == 3
        order = db.get(Order, saved[0][1])
        assert order.meta['series_v1']['parent_story_id'] == first
        assert order.meta['attribution_v1']['source_code'] == saved[0][2]
