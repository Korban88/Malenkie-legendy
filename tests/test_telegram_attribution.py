"""Attribution belongs to a durable invoice, not the child's generation inputs."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from threading import Barrier

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.app.models import Order
from backend.app.services import story_service
from backend.app.services.telegram_checkout import (
    accept_telegram_receipt, check_telegram_invoice, create_telegram_invoice,
)
from backend.app.telegram_checkout_schemas import TelegramInvoiceCreate
from test_telegram_checkout import checkout_engine, checkout_postgres, questionnaire
from test_series_explicit import FIRST, manuscripts, publish

CODES = ('clip_01a', 'clip_01b', 'clip_02a', 'clip_02b', 'clip_03a', 'clip_03b')
BASE = {'external_user_id': 'synthetic-parent', 'child_id': 3, 'client_request_id': 'a'*32}


@pytest.mark.parametrize('code', CODES)
@pytest.mark.parametrize('mode', ['new', 'continue'])
def test_source_choice(code, mode):
    p = {**BASE, 'story_mode': mode, 'source_code': code}
    if mode == 'continue':
        p['source_story_id'] = 1
    assert TelegramInvoiceCreate.model_validate(p).model_dump(exclude_unset=True) == p


@pytest.mark.parametrize('p', [
    {'source_code': 'clip_04a'}, {'source_code': 'CLIP_01A'}, {'source_code': 1},
    {'source_code': 'https://example.invalid'},
    {'source_code': 'clip_01a', 'client_request_id': None},
    {'source_code': 'clip_01a', 'story_mode': None},
])
def test_bad_source(p):
    with pytest.raises(ValidationError):
        TelegramInvoiceCreate.model_validate({**BASE, 'story_mode': 'new', **p})


@pytest.mark.parametrize('mode', [None, 'new', 'continue'])
def test_legacy_without_source(mode):
    p = {**BASE, 'story_mode': mode}
    if mode == 'continue':
        p['source_story_id'] = 1
    assert TelegramInvoiceCreate.model_validate(p).source_code is None


@pytest.mark.parametrize('mode', [None, 'new'])
def test_legacy_invoice_digest_and_replay(checkout_engine, mode):
    payload = questionnaire()
    if mode:
        payload['story_mode'] = mode
    request = TelegramInvoiceCreate.model_validate(payload)
    old_dump = (request.model_dump(exclude_unset=True, exclude={'source_code'})
                if mode else request.model_dump(exclude={'story_mode', 'source_story_id', 'source_code'}))
    old_digest = hashlib.sha256(json.dumps(
        {key: value for key, value in old_dump.items() if key != 'client_request_id'},
        sort_keys=True, ensure_ascii=False, separators=(',', ':'),
    ).encode('utf-8')).hexdigest()
    with Session(checkout_engine) as db:
        invoice = create_telegram_invoice(db, payload)
    with Session(checkout_engine) as db:
        order = db.get(Order, invoice['order_id'])
        assert order.meta['telegram_invoice_v1']['request_sha256'] == old_digest
        assert 'attribution_v1' not in order.meta
        assert create_telegram_invoice(db, {**payload, 'source_code': None}) == invoice


@pytest.mark.parametrize('code', CODES)
@pytest.mark.parametrize('mode', ['new', 'continue'])
def test_source_survives_selected_book_and_paid_replay(checkout_engine, manuscripts, code, mode):
    with Session(checkout_engine) as db:
        source_id = None
        payload = dict(FIRST)
        if mode == 'continue':
            first, _ = publish(db, FIRST)
            neighbor, _ = publish(db, {**FIRST, 'child_id': first.child_id, 'favorite_animal': 'fox'})
            source_id = first.id
            assert neighbor.id != source_id
            payload = {'external_user_id': FIRST['external_user_id'], 'child_id': first.child_id,
                       'source_story_id': source_id}
        payload.update(story_mode=mode, source_code=code, client_request_id='f' * 32)
        invoice = create_telegram_invoice(db, payload)
    event = {'external_user_id': FIRST['external_user_id'], 'currency': 'XTR',
             'total_amount': invoice['total_amount'], 'invoice_payload': invoice['invoice_payload']}
    paid = {**event, 'telegram_payment_charge_id': 'synthetic-attributed-charge'}
    with Session(checkout_engine) as db:
        order = db.get(Order, invoice['order_id'])
        assert order.meta['attribution_v1'] == {'source_code': code}
        assert order.meta['series_v1']['parent_story_id'] == source_id
        assert 'source_code' not in order.meta['questionnaire_v1']
        assert create_telegram_invoice(db, payload) == invoice
        changed = next(item for item in CODES if item != code)
        with pytest.raises(ValueError, match='cannot change'):
            create_telegram_invoice(db, {**payload, 'source_code': changed})
    with Session(checkout_engine) as db:
        with pytest.raises(ValueError, match='cannot change'):
            create_telegram_invoice(db, {k: v for k, v in payload.items() if k != 'source_code'})
    with Session(checkout_engine) as db:
        assert check_telegram_invoice(db, event)['ok']
    with Session(checkout_engine) as db:
        receipt = accept_telegram_receipt(db, paid)
        assert not receipt['replayed']
        assert 'source_code' not in receipt['generation_payload']
        book = story_service.generate_story(db, receipt['generation_payload'])
        book_id = book.id
    count = len(manuscripts)
    with Session(checkout_engine) as db:
        replay = accept_telegram_receipt(db, paid)
        assert replay['replayed'] and replay['ready_story_id'] == book_id
        assert story_service.generate_story(db, replay['generation_payload']).id == book_id
        order = db.get(Order, invoice['order_id'])
        assert order.meta['attribution_v1'] == {'source_code': code}
        assert order.meta['series_v1']['parent_story_id'] == source_id
        assert order.status == 'paid'
        assert len(manuscripts) == count


@pytest.mark.parametrize('conflict', [False, True])
def test_postgres_attributed_invoice_retries(checkout_postgres, conflict):
    barrier = Barrier(2)
    codes = ('clip_01a', 'clip_01b' if conflict else 'clip_01a')

    def attempt(code):
        with Session(checkout_postgres) as db:
            barrier.wait(timeout=5)
            try:
                return ('saved', create_telegram_invoice(db, questionnaire(story_mode='new', source_code=code)))
            except ValueError as exc:
                assert 'cannot change' in str(exc)
                return ('conflict', None)

    with ThreadPoolExecutor(max_workers=2) as workers:
        outcomes = list(workers.map(attempt, codes))
    assert sorted(result[0] for result in outcomes) == (['conflict', 'saved'] if conflict else ['saved', 'saved'])
    saved = [result[1] for result in outcomes if result[0] == 'saved']
    assert len({invoice['order_id'] for invoice in saved}) == 1
    with Session(checkout_postgres) as db:
        assert db.scalar(select(func.count()).select_from(Order)) == 1
        assert db.get(Order, saved[0]['order_id']).meta['attribution_v1']['source_code'] in codes
