"""Synthetic invoice binding; no provider call, payment or generation."""
import pytest
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from backend.app.models import Child, Order, User
from backend.app.money import Money
from backend.app.services.payment_service import confirm_order, prepared_input_digest
from backend.app.services.story_lineage import bind_series
from backend.app.services.web_test_invoice import bind_test_invoice
from test_telegram_checkout import checkout_engine, checkout_postgres


PAYMENT = '12345678-1234-1234-1234-123456789abc'
OTHER_PAYMENT = '22345678-1234-1234-1234-123456789abc'


@pytest.fixture(params=['checkout_engine', 'checkout_postgres'])
def prepared(request):
    engine = request.getfixturevalue(request.param)
    rows = []
    with Session(engine) as db:
        for i in (1, 2):
            user = User(external_id=f'synthetic-invoice-parent-{i}', channel='web')
            db.add(user)
            db.flush()
            child = Child(user_id=user.id, name='Synthetic', age=7)
            db.add(child)
            db.flush()
            order = Order(user_id=user.id, child_id=child.id, provider='link', tariff='story',
                          amount_rub=350, status='created', meta={
                              'money_v1': Money.from_rubles(350).to_metadata(),
                              'web_checkout_v1': {'client_request_id': str(i)*32},
                              'questionnaire_v1': {'purpose': 'friendship'},
                          })
            db.add(order)
            db.flush()
            bind_series(order, None, 1)
            digest = prepared_input_digest(order.meta, order_id=order.id, owner_id=user.id,
                child_id=child.id, tariff=order.tariff, amount_rub=order.amount_rub, provider=order.provider)
            order.meta = {**order.meta, 'prepared_input_v1': digest}
            rows.append(dict(order_id=order.id, owner_id=user.id, account_id='12345',
                             payment_id=PAYMENT, quote_digest=digest))
        db.commit()
    return engine, rows


def test_bind_reopen_retry_and_no_payment(prepared):
    engine, (first, _) = prepared
    with Session(engine) as db:
        saved = bind_test_invoice(db, **first)
        assert saved.amount_minor == 35000
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        assert order.status == 'created' and order.provider_payment_id == PAYMENT
        assert order.meta['yookassa_test_invoice_v1']['quote_digest'] == first['quote_digest']
    with Session(engine) as db:
        assert bind_test_invoice(db, **first) == saved


@pytest.mark.parametrize('change', [{'account_id': '67890'}, {'payment_id': OTHER_PAYMENT},
                                    {'quote_digest': '0'*64}])
def test_binding_cannot_change(prepared, change):
    engine, (first, _) = prepared
    with Session(engine) as db:
        bind_test_invoice(db, **first)
    with Session(engine) as db, pytest.raises(ValueError):
        bind_test_invoice(db, **{**first, **change})
    with Session(engine) as db:
        assert bind_test_invoice(db, **first).payment_id == PAYMENT


def test_other_family_and_duplicate_payment(prepared):
    engine, (first, second) = prepared
    with Session(engine) as db, pytest.raises(ValueError):
        bind_test_invoice(db, **{**first, 'owner_id': second['owner_id']})
    with Session(engine) as db:
        bind_test_invoice(db, **first)
    with Session(engine) as db, pytest.raises(ValueError):
        bind_test_invoice(db, **second)
    with Session(engine) as db:
        order = db.get(Order, second['order_id'])
        assert order.status == 'created' and order.provider_payment_id is None
        assert 'yookassa_test_invoice_v1' not in order.meta


@pytest.mark.parametrize('change', ['amount', 'questionnaire', 'money', 'provider', 'refunded',
                                    'paid', 'existing_id'])
def test_reject_invalid_prepared_order(prepared, change):
    engine, (first, _) = prepared
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        if change == 'amount':
            order.amount_rub = 500
        elif change == 'questionnaire':
            order.meta = {**order.meta, 'questionnaire_v1': {'purpose': 'fear'}}
        elif change == 'money':
            order.meta = {**order.meta, 'money_v1': Money('XTR', 350).to_metadata()}
        elif change == 'provider':
            order.provider = 'telegram_stars'
        elif change == 'existing_id':
            order.provider_payment_id = OTHER_PAYMENT
        else:
            order.status = change
        db.commit()
    with Session(engine) as db, pytest.raises(ValueError):
        bind_test_invoice(db, **first)
    with Session(engine) as db:
        assert 'yookassa_test_invoice_v1' not in db.get(Order, first['order_id']).meta


def test_no_commit_of_unrelated_transaction(prepared):
    engine, (first, _) = prepared
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        order.amount_rub = 999
        with pytest.raises(ValueError):
            bind_test_invoice(db, **first)
        db.rollback()
    with Session(engine) as db:
        assert db.get(Order, first['order_id']).amount_rub == 350

@pytest.mark.parametrize('identifier', [PAYMENT, OTHER_PAYMENT, None])
def test_reserved_invoice_requires_provider_readback(prepared, identifier):
    engine, (first, _) = prepared
    with Session(engine) as db:
        bind_test_invoice(db, **first)
    with Session(engine) as db, pytest.raises(ValueError):
        confirm_order(db, first['order_id'], identifier)
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        assert order.status == 'created'
        assert order.provider_payment_id == PAYMENT


def test_unbound_order_legacy_confirmation_unchanged(prepared):
    engine, (first, _) = prepared
    with Session(engine) as db:
        assert confirm_order(db, first['order_id'], PAYMENT).status == 'paid'
        assert confirm_order(db, first['order_id'], PAYMENT).status == 'paid'


def _mock_invoice_readback(monkeypatch, args, *, change=None, callback=None):
    import json
    from types import SimpleNamespace
    from backend.app.services import yookassa_test_readback as adapter

    data = dict(id=args['payment_id'], test=True, paid=True, status='succeeded',
                amount={'value': '350.00', 'currency': 'RUB'},
                refunded_amount={'value': '0.00', 'currency': 'RUB'},
                recipient={'account_id': args['account_id']},
                metadata={'order_id': str(args['order_id']),
                          'prepared_input_sha256': args['quote_digest']})
    data.update(change or {})
    calls = []

    def connection(*a, **kw):
        def request(method, path, headers):
            calls.append((method, path))
            if callback:
                callback()
        return SimpleNamespace(request=request,
            getresponse=lambda: SimpleNamespace(status=200, read=lambda n: json.dumps(data).encode()),
            close=lambda: None)

    monkeypatch.setattr(adapter.http.client, 'HTTPSConnection', connection)
    return calls


def _confirm_reserved(engine, args, **overrides):
    from backend.app.services.web_test_invoice import confirm_test_invoice

    with Session(engine) as db:
        return confirm_test_invoice(db, **{**{k: args[k] for k in ('order_id', 'owner_id', 'account_id')},
                                         'secret': 'synthetic-key', **overrides})


def test_verified_invoice_confirmation_and_retry(prepared, monkeypatch):
    engine, (first, _) = prepared
    with Session(engine) as db:
        bind_test_invoice(db, **first)
    calls = _mock_invoice_readback(monkeypatch, first)
    assert _confirm_reserved(engine, first) == _confirm_reserved(engine, first)
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        assert order.status == 'paid'
        assert order.meta['yookassa_test_receipt_v1'] == order.meta['yookassa_test_invoice_v1']
        assert order.meta['rub_production_v1'] == 'unstarted'
    assert calls == [('GET', '/v3/payments/' + first['payment_id'])] * 2


@pytest.mark.parametrize('change', [{'status': 'pending'}, {'test': False},
    {'refunded_amount': {'value': '1.00', 'currency': 'RUB'}},
    {'amount': {'value': '1.00', 'currency': 'RUB'}}])
def test_verified_invoice_provider_rejection(prepared, monkeypatch, change):
    engine, (first, _) = prepared
    with Session(engine) as db:
        bind_test_invoice(db, **first)
    _mock_invoice_readback(monkeypatch, first, change=change)
    with pytest.raises(ValueError):
        _confirm_reserved(engine, first)
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        assert order.status == 'created'
        assert 'yookassa_test_receipt_v1' not in order.meta


@pytest.mark.parametrize('wrong', ['owner', 'shop'])
def test_verified_invoice_wrong_binding(prepared, monkeypatch, wrong):
    engine, (first, second) = prepared
    with Session(engine) as db:
        bind_test_invoice(db, **first)
    calls = _mock_invoice_readback(monkeypatch, first)
    overrides = {'owner_id': second['owner_id']} if wrong == 'owner' else {'account_id': '999'}
    with pytest.raises(ValueError):
        _confirm_reserved(engine, first, **overrides)
    assert calls == []


@pytest.mark.parametrize('change', ['refund', 'price', 'questionnaire', 'payment', 'receipt'])
def test_verified_invoice_change_during_readback(prepared, monkeypatch, change):
    engine, (first, _) = prepared
    with Session(engine) as db:
        bind_test_invoice(db, **first)

    def mutate():
        with Session(engine) as db:
            order = db.get(Order, first['order_id'])
            if change == 'refund':
                order.status = 'refunded'
            elif change == 'price':
                order.amount_rub = 500
            elif change == 'questionnaire':
                order.meta = {**order.meta, 'questionnaire_v1': {'purpose': 'fear'}}
            elif change == 'payment':
                order.provider_payment_id = OTHER_PAYMENT
            else:
                order.meta = {**order.meta, 'yookassa_test_receipt_v1': {'fake': True}}
            db.commit()

    _mock_invoice_readback(monkeypatch, first, callback=mutate)
    with pytest.raises(ValueError):
        _confirm_reserved(engine, first)
    with Session(engine) as db:
        assert db.get(Order, first['order_id']).status != 'paid'


def test_verified_invoice_paid_without_receipt_rejected(prepared, monkeypatch):
    engine, (first, _) = prepared
    with Session(engine) as db:
        bind_test_invoice(db, **first)
    _mock_invoice_readback(monkeypatch, first)
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        order.status = 'paid'
        db.commit()
    with pytest.raises(ValueError):
        _confirm_reserved(engine, first)


@pytest.mark.parametrize('previously_paid', [False, True])
def test_verified_full_refund_is_terminal(prepared, monkeypatch, previously_paid):
    engine, (first, _) = prepared
    with Session(engine) as db:
        bind_test_invoice(db, **first)
    if previously_paid:
        _mock_invoice_readback(monkeypatch, first)
        _confirm_reserved(engine, first)
    _mock_invoice_readback(monkeypatch, first, change={
        'refunded_amount': {'value': '350.00', 'currency': 'RUB'}})
    with pytest.raises(ValueError):
        _confirm_reserved(engine, first)
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        assert order.status == 'refunded'
        assert order.provider_payment_id == PAYMENT
        assert order.meta['yookassa_test_full_refund_v1'] == order.meta['yookassa_test_invoice_v1']
        assert ('yookassa_test_receipt_v1' in order.meta) == previously_paid
    calls = _mock_invoice_readback(monkeypatch, first)
    with pytest.raises(ValueError):
        _confirm_reserved(engine, first)
    assert calls == []
    with Session(engine) as db:
        assert db.get(Order, first['order_id']).status == 'refunded'


@pytest.mark.parametrize('change', [
    {'recipient': {'account_id': '999'}}, {'test': False},
    {'amount': {'value': '349.00', 'currency': 'RUB'}},
    {'refunded_amount': {'value': '1.00', 'currency': 'RUB'}},
    {'refunded_amount': {'value': '350.00', 'currency': 'XTR'}},
    {'refunded_amount': {'value': '351.00', 'currency': 'RUB'}},
])
def test_unverified_or_partial_refund_does_not_change_paid(prepared, monkeypatch, change):
    engine, (first, _) = prepared
    with Session(engine) as db:
        bind_test_invoice(db, **first)
    _mock_invoice_readback(monkeypatch, first)
    _confirm_reserved(engine, first)
    _mock_invoice_readback(monkeypatch, first, change={
        'refunded_amount': {'value': '350.00', 'currency': 'RUB'}, **change})
    with pytest.raises(ValueError):
        _confirm_reserved(engine, first)
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        assert order.status == 'paid'
        assert 'yookassa_test_full_refund_v1' not in order.meta


def test_full_refund_rechecks_binding_after_readback(prepared, monkeypatch):
    engine, (first, _) = prepared
    with Session(engine) as db:
        bind_test_invoice(db, **first)
    _mock_invoice_readback(monkeypatch, first)
    _confirm_reserved(engine, first)

    def mutate():
        with Session(engine) as db:
            order = db.get(Order, first['order_id'])
            order.amount_rub = 500
            db.commit()

    _mock_invoice_readback(monkeypatch, first, change={
        'refunded_amount': {'value': '350.00', 'currency': 'RUB'}}, callback=mutate)
    with pytest.raises(ValueError):
        _confirm_reserved(engine, first)
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        assert order.status == 'paid'
        assert 'yookassa_test_full_refund_v1' not in order.meta


def test_readback_outage_does_not_invent_full_refund(prepared, monkeypatch):
    engine, (first, _) = prepared
    with Session(engine) as db:
        bind_test_invoice(db, **first)
    _mock_invoice_readback(monkeypatch, first)
    _confirm_reserved(engine, first)

    def outage():
        raise OSError('synthetic outage')

    _mock_invoice_readback(monkeypatch, first, callback=outage)
    with pytest.raises(ValueError):
        _confirm_reserved(engine, first)
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        assert order.status == 'paid'
        assert 'yookassa_test_full_refund_v1' not in order.meta


def test_stale_success_cannot_reopen_verified_refund(prepared, monkeypatch):
    engine, (first, _) = prepared
    with Session(engine) as db:
        bind_test_invoice(db, **first)

    def refund_before_stale_success():
        _mock_invoice_readback(monkeypatch, first, change={
            'refunded_amount': {'value': '350.00', 'currency': 'RUB'}})
        with pytest.raises(ValueError):
            _confirm_reserved(engine, first)

    _mock_invoice_readback(monkeypatch, first, callback=refund_before_stale_success)
    with pytest.raises(ValueError):
        _confirm_reserved(engine, first)
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        assert order.status == 'refunded'
        assert 'yookassa_test_receipt_v1' not in order.meta

@pytest.mark.parametrize('case', ['valid', 'no_binding', 'no_receipt', 'wrong_amount',
    'price', 'questionnaire', 'payment', 'refunded', 'refund_marker', 'wrong_owner', 'wrong_type'])
def test_production_checkpoint_requires_verified_rub_receipt(prepared, monkeypatch, case):
    from backend.app.services.story_service import _checkpoint_paid_order

    engine, (first, second) = prepared
    with Session(engine) as db:
        bind_test_invoice(db, **first)
    calls = _mock_invoice_readback(monkeypatch, first)
    _confirm_reserved(engine, first)
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        child_id = order.child_id
        meta = dict(order.meta)
        receipt = dict(meta['yookassa_test_receipt_v1'])
        if case == 'no_binding':
            meta.pop('yookassa_test_invoice_v1')
        elif case == 'no_receipt':
            meta.pop('yookassa_test_receipt_v1')
        elif case == 'wrong_amount':
            meta['yookassa_test_receipt_v1'] = {**receipt, 'amount_minor': 1}
        elif case == 'price':
            order.amount_rub = 500
        elif case == 'questionnaire':
            meta['questionnaire_v1'] = {'purpose': 'fear'}
        elif case == 'payment':
            order.provider_payment_id = OTHER_PAYMENT
        elif case == 'refunded':
            order.status = 'refunded'
        elif case == 'refund_marker':
            meta['yookassa_test_full_refund_v1'] = receipt
        elif case == 'wrong_type':
            meta['yookassa_test_receipt_v1'] = {**receipt, 'test': 1}
        order.meta = meta
        if case == 'wrong_type':
            # Python equates True and 1; force the deliberate JSON type change.
            flag_modified(order, 'meta')
        db.commit()
    with Session(engine) as db:
        if case == 'wrong_type':
            persisted = db.get(Order, first['order_id']).meta['yookassa_test_receipt_v1']
            assert type(persisted['test']) is int
        owner = second['owner_id'] if case == 'wrong_owner' else first['owner_id']
        payload = {'external_user_id': 'synthetic-invoice-parent-1', 'channel': 'web'}
        if case == 'valid':
            assert _checkpoint_paid_order(db, payload, first['order_id'], owner, child_id).id == first['order_id']
        else:
            with pytest.raises(ValueError):
                _checkpoint_paid_order(db, payload, first['order_id'], owner, child_id)
    assert calls == [('GET', '/v3/payments/' + first['payment_id'])]


def test_generation_rejects_unverified_legacy_web_order_before_snapshot(prepared):
    from backend.app.services.story_service import generate_story

    engine, (first, _) = prepared
    with Session(engine) as db:
        confirm_order(db, first['order_id'], PAYMENT)
    with Session(engine) as db, pytest.raises(ValueError, match='Verified RUB test invoice required'):
        generate_story(db, {'external_user_id': 'synthetic-invoice-parent-1', 'channel': 'web',
                            'order_id': first['order_id']})
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        assert order.meta['questionnaire_v1'] == {'purpose': 'friendship'}




@pytest.mark.parametrize('marker', ['unstarted', 'started', 'missing', 'invalid'])
def test_verified_rub_production_claim_survives_restart(prepared, monkeypatch, marker):
    from backend.app.services.web_test_invoice import mark_rub_production_started

    engine, (first, _) = prepared
    with Session(engine) as db:
        bind_test_invoice(db, **first)
    _mock_invoice_readback(monkeypatch, first)
    _confirm_reserved(engine, first)
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        meta = dict(order.meta)
        if marker == 'missing':
            meta.pop('rub_production_v1')
        else:
            meta['rub_production_v1'] = marker
        order.meta = meta
        db.commit()

    attempts = []
    for _ in range(2):
        with Session(engine) as db:
            order = db.get(Order, first['order_id'])
            try:
                mark_rub_production_started(db, order)
            except ValueError as exc:
                assert 'reconciliation' in str(exc)
                db.rollback()
                continue
            db.commit()
            attempts.append('synthetic provider call')
            db.rollback()
        _confirm_reserved(engine, first)
    assert len(attempts) == (1 if marker == 'unstarted' else 0)
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        assert order.meta.get('rub_production_v1') == (
            'started' if marker in ('unstarted', 'started') else
            None if marker == 'missing' else marker)
        if marker == 'unstarted':
            from datetime import datetime, timezone
            from uuid import UUID
            attempt = order.meta['rub_production_attempt_v1']
            assert UUID(hex=attempt['attempt_id']).version == 4
            assert datetime.fromisoformat(attempt['claimed_at']).utcoffset() == timezone.utc.utcoffset(None)
        else:
            assert 'rub_production_attempt_v1' not in order.meta


def test_rub_attempt_metadata_atomic_rollback_and_replay(prepared, monkeypatch):
    from backend.app.services.web_test_invoice import mark_rub_production_started

    engine, (first, _) = prepared
    with Session(engine) as db:
        bind_test_invoice(db, **first)
    _mock_invoice_readback(monkeypatch, first)
    _confirm_reserved(engine, first)
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        before = dict(order.meta)
        mark_rub_production_started(db, order)
        assert 'rub_production_attempt_v1' in order.meta
        db.rollback()
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        assert order.meta == before
        mark_rub_production_started(db, order)
        db.commit()
        claimed = dict(order.meta)
    _confirm_reserved(engine, first)
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        assert order.meta == claimed
        assert order.meta['rub_production_v1'] == 'started'
        with pytest.raises(ValueError, match='reconciliation'):
            mark_rub_production_started(db, order)
        db.rollback()
    with Session(engine) as db:
        assert db.get(Order, first['order_id']).meta == claimed


def test_rub_attempt_metadata_conflict_is_not_overwritten(prepared, monkeypatch):
    from backend.app.services.web_test_invoice import mark_rub_production_started

    engine, (first, _) = prepared
    with Session(engine) as db:
        bind_test_invoice(db, **first)
    _mock_invoice_readback(monkeypatch, first)
    _confirm_reserved(engine, first)
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        order.meta = {**order.meta, 'rub_production_attempt_v1': {'attempt_id': 'unknown'}}
        db.commit()
        before = dict(order.meta)
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        with pytest.raises(ValueError, match='reconciliation'):
            mark_rub_production_started(db, order)
        db.rollback()
    with Session(engine) as db:
        assert db.get(Order, first['order_id']).meta == before


def test_rub_generation_stops_after_ambiguous_provider_failure(prepared, monkeypatch):
    from backend.app.models import Story
    from backend.app.services.payment_service import create_order
    from backend.app.services import story_service
    from sqlalchemy import select

    engine, (first, _) = prepared
    with Session(engine) as db:
        child_id = db.get(Order, first['order_id']).child_id
    with Session(engine) as db:
        order = create_order(db, 'synthetic-invoice-parent-1', 'web', child_id,
            'story', 350, 'link', story_mode='new', client_request_id='a'*32,
            questionnaire={'style': 'auto', 'image_style': 'watercolor', 'purpose': 'bedtime'})
        args = {**first, 'order_id': order.id, 'quote_digest': order.meta['prepared_input_v1']}
    with Session(engine) as db:
        bind_test_invoice(db, **args)
    _mock_invoice_readback(monkeypatch, args)
    _confirm_reserved(engine, args)
    attempts = []
    def unavailable(*a, **kw):
        attempts.append('synthetic provider call')
        raise story_service.PersonalizedTextUnavailable('synthetic ambiguous failure')
    monkeypatch.setattr(story_service, 'generate_story_payload', unavailable)
    payload = {'external_user_id': 'synthetic-invoice-parent-1', 'channel': 'web',
               'order_id': args['order_id'], 'child_id': child_id}
    with Session(engine) as db, pytest.raises(story_service.PersonalizedTextUnavailable):
        story_service.generate_story(db, payload)
    with Session(engine) as db:
        assert db.get(Order, args['order_id']).meta['rub_production_v1'] == 'started'
        assert db.scalar(select(Story.id).where(Story.order_id == args['order_id'])) is None
    with Session(engine) as db, pytest.raises(ValueError, match='reconciliation'):
        story_service.generate_story(db, payload)
    assert len(attempts) == 1


@pytest.mark.parametrize('case', ['replay', 'expired', 'clock_rollback', 'owner', 'url',
                                   'quote', 'bound', 'paid', 'refunded'])
def test_reserve_test_invoice_creation(prepared, monkeypatch, case):
    from backend.app.services import web_test_invoice as service

    engine, (first, second) = prepared
    now = [100000]
    monkeypatch.setattr(service.time, 'time', lambda: now[0])
    args = {k: first[k] for k in ('order_id', 'owner_id', 'account_id', 'quote_digest')}
    args['return_url'] = 'https://closed.example.invalid/payment-return'

    with Session(engine) as db:
        initial = service.reserve_test_invoice_creation(db, **args)
    assert initial['request']['amount'] == {'value': '350.00', 'currency': 'RUB'}
    assert initial['request']['metadata'] == {
        'order_id': str(first['order_id']), 'prepared_input_sha256': first['quote_digest']}
    if case == 'expired':
        now[0] += service.CREATION_RETRY_SECONDS
    elif case == 'clock_rollback':
        now[0] -= 1
    elif case == 'owner':
        args['owner_id'] = second['owner_id']
    elif case == 'url':
        args['return_url'] = 'https://other.invalid/payment-return'
    elif case == 'quote':
        args['quote_digest'] = '0' * 64
    elif case == 'bound':
        with Session(engine) as db:
            service.bind_test_invoice(db, **first, creation_reservation=initial)
    elif case in ('paid', 'refunded'):
        with Session(engine) as db:
            db.get(Order, first['order_id']).status = case
            db.commit()
    with Session(engine) as db:
        if case == 'replay':
            now[0] += 60
            assert service.reserve_test_invoice_creation(db, **args) == initial
        else:
            with pytest.raises(ValueError):
                service.reserve_test_invoice_creation(db, **args)
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        assert order.meta[service.CREATION_KEY] == initial
        if case == 'replay':
            assert order.status == 'created' and order.provider_payment_id is None


def test_creation_rejects_incomplete_story_selection_even_with_matching_digest(prepared):
    from backend.app.services import web_test_invoice as service

    engine, (first, _) = prepared
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        order.meta = {**order.meta, 'series_v1': {'mode': 'new'}}
        digest = prepared_input_digest(order.meta, order_id=order.id, owner_id=order.user_id,
            child_id=order.child_id, tariff=order.tariff, amount_rub=order.amount_rub,
            provider=order.provider)
        order.meta = {**order.meta, 'prepared_input_v1': digest}
        before = dict(order.meta)
        db.commit()
    args = {k: first[k] for k in ('order_id', 'owner_id', 'account_id')}
    with Session(engine) as db, pytest.raises(ValueError, match='Saved story selection is incomplete'):
        service.reserve_test_invoice_creation(db, **args, quote_digest=digest,
            return_url='https://closed.example.invalid/payment-return')
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        assert order.meta == before
        assert service.CREATION_KEY not in order.meta
        assert order.status == 'created' and order.provider_payment_id is None


@pytest.mark.parametrize('identifier', [PAYMENT, OTHER_PAYMENT, None])
def test_creation_reservation_blocks_legacy_confirmation(prepared, identifier):
    from backend.app.services import web_test_invoice as service

    engine, (first, _) = prepared
    args = {k: first[k] for k in ('order_id', 'owner_id', 'account_id', 'quote_digest')}
    args['return_url'] = 'https://closed.example.invalid/payment-return'
    with Session(engine) as db:
        reservation = service.reserve_test_invoice_creation(db, **args)
    with Session(engine) as db, pytest.raises(ValueError):
        confirm_order(db, first['order_id'], identifier)
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        assert order.status == 'created' and order.provider_payment_id is None
        assert order.meta[service.CREATION_KEY] == reservation
        assert 'yookassa_test_receipt_v1' not in order.meta
    with Session(engine) as db:
        assert service.reserve_test_invoice_creation(db, **args) == reservation


@pytest.mark.parametrize('case', ['match', 'missing', 'null', 'wrong_key', 'wrong_account',
                                   'wrong_order', 'wrong_amount', 'wrong_quote', 'int_capture',
                                   'bool_version', 'expired', 'clock_rollback', 'bound_retry',
                                   'changed_snapshot', 'missing_saved'])
def test_binding_checks_creation_reservation(prepared, monkeypatch, case):
    from copy import deepcopy
    from backend.app.services import web_test_invoice as service

    engine, (first, _) = prepared
    now = [100000]
    monkeypatch.setattr(service.time, 'time', lambda: now[0])
    args = {k: first[k] for k in ('order_id', 'owner_id', 'account_id', 'quote_digest')}
    args['return_url'] = 'https://closed.example.invalid/payment-return'
    with Session(engine) as db:
        reservation = service.reserve_test_invoice_creation(db, **args)
    supplied = deepcopy(reservation)
    if case == 'missing':
        supplied = None
    elif case == 'wrong_key':
        supplied['idempotency_key'] = '0' * 32 if reservation['idempotency_key'] != '0' * 32 else '1' * 32
    elif case == 'changed_snapshot':
        supplied['request']['confirmation']['return_url'] = 'https://other.invalid/payment-return'
    elif case in ('null', 'missing_saved', 'wrong_account', 'wrong_order', 'wrong_amount',
                  'wrong_quote', 'int_capture', 'bool_version'):
        changed = deepcopy(reservation)
        if case == 'null':
            changed = None
        elif case == 'wrong_account':
            changed['account_id'] = '999'
        elif case == 'wrong_order':
            changed['order_id'] += 1
        elif case == 'wrong_amount':
            changed['amount_minor'] -= 1
        elif case == 'wrong_quote':
            changed['quote_digest'] = '0' * 64
        elif case == 'int_capture':
            changed['request']['capture'] = 1
        elif case == 'bool_version':
            changed['version'] = True
        with Session(engine) as db:
            order = db.get(Order, first['order_id'])
            meta = dict(order.meta)
            if case == 'missing_saved':
                meta.pop(service.CREATION_KEY)
            else:
                meta[service.CREATION_KEY] = changed
                supplied = deepcopy(changed) if changed is not None else supplied
            order.meta = meta
            flag_modified(order, 'meta')
            db.commit()
    elif case == 'expired':
        now[0] += service.CREATION_RETRY_SECONDS
    elif case == 'clock_rollback':
        now[0] -= 1
    elif case == 'bound_retry':
        with Session(engine) as db:
            service.bind_test_invoice(db, **first, creation_reservation=supplied)
        now[0] += service.CREATION_RETRY_SECONDS
    with Session(engine) as db:
        if case in ('match', 'bound_retry'):
            result = service.bind_test_invoice(db, **first, creation_reservation=supplied)
            assert result.payment_id == PAYMENT
        else:
            with pytest.raises(ValueError):
                service.bind_test_invoice(db, **first, creation_reservation=supplied)
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        assert order.status == 'created'
        assert 'yookassa_test_receipt_v1' not in order.meta
        if case in ('match', 'bound_retry'):
            assert order.provider_payment_id == PAYMENT
            assert order.meta[service.CREATION_KEY] == reservation
            assert 'yookassa_test_invoice_v1' in order.meta
        else:
            assert order.provider_payment_id is None
            assert 'yookassa_test_invoice_v1' not in order.meta


@pytest.mark.parametrize('capture', [1, 1.0, False])
def test_creation_replay_rejects_non_boolean_true(prepared, capture):
    from copy import deepcopy
    from backend.app.services import web_test_invoice as service

    engine, (first, _) = prepared
    args = {k: first[k] for k in ('order_id', 'owner_id', 'account_id', 'quote_digest')}
    args['return_url'] = 'https://closed.example.invalid/payment-return'
    with Session(engine) as db:
        initial = service.reserve_test_invoice_creation(db, **args)
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        changed = deepcopy(order.meta)
        changed[service.CREATION_KEY]['request']['capture'] = capture
        order.meta = changed
        flag_modified(order, 'meta')
        db.commit()
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        stored = order.meta[service.CREATION_KEY]['request']['capture']
        assert type(stored) is not bool or stored is False
    with Session(engine) as db, pytest.raises(ValueError):
        service.reserve_test_invoice_creation(db, **args)
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        assert order.status == 'created' and order.provider_payment_id is None
        assert order.meta[service.CREATION_KEY]['idempotency_key'] == initial['idempotency_key']
        assert 'yookassa_test_invoice_v1' not in order.meta


def _creation_args(first):
    return {k: first[k] for k in ('order_id', 'owner_id', 'account_id', 'quote_digest')}


def _pending_creation_response(first, request):
    from copy import deepcopy
    return {'id': PAYMENT, 'test': True, 'status': 'pending', 'paid': False,
            'amount': deepcopy(request['amount']), 'recipient': {'account_id': first['account_id']},
            'metadata': deepcopy(request['metadata']),
            'confirmation': {'type': 'redirect', 'confirmation_url': 'https://yoomoney.ru/test'}}


def test_creation_transport_durable_retry_and_bound_recovery(prepared):
    from backend.app.services.yookassa_test_creation import (
        create_reserved_test_invoice, resume_bound_test_invoice,
    )
    from backend.app.services.web_test_invoice import CREATION_KEY

    engine, (first, _) = prepared
    args = _creation_args(first)
    calls = []

    def post(**kw):
        from copy import deepcopy
        calls.append(deepcopy(kw))
        # Reservation is visible from a different session before I/O.
        with Session(engine) as reader:
            order = reader.get(Order, first['order_id'])
            assert order.meta[CREATION_KEY]['idempotency_key'] == kw['idempotency_key']
            assert order.provider_payment_id is None
        if len(calls) == 1:
            raise OSError('synthetic response lost')
        return _pending_creation_response(first, kw['request'])

    with Session(engine) as db, pytest.raises(OSError):
        create_reserved_test_invoice(db, **args, return_url='https://closed.example.invalid/return',
                                     post_test_payment=post)
    with Session(engine) as db:
        created = create_reserved_test_invoice(db, **args, return_url='https://closed.example.invalid/return',
                                               post_test_payment=post)
    assert calls[0] == calls[1]
    reads = []
    def get(**kw):
        reads.append(kw)
        return _pending_creation_response(first, calls[0]['request'])
    with Session(engine) as db:
        assert resume_bound_test_invoice(db, **args, get_test_payment=get) == created
    assert reads == [{'account_id': first['account_id'], 'payment_id': PAYMENT}]
    assert len(calls) == 2
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        assert order.status == 'created' and order.provider_payment_id == PAYMENT
        assert 'yookassa_test_receipt_v1' not in order.meta


@pytest.mark.parametrize('case', ['wrong_owner', 'wrong_quote', 'wrong_payment', 'canceled',
                                  'unsafe_url', 'refund_during_get', 'succeeded'])
def test_bound_invoice_recovery_guard(prepared, case):
    from backend.app.services.yookassa_test_creation import (
        create_reserved_test_invoice, resume_bound_test_invoice,
    )

    engine, (first, second) = prepared
    args = _creation_args(first)
    responses = []
    def post(**kw):
        data = _pending_creation_response(first, kw['request'])
        responses.append(data)
        return data
    with Session(engine) as db:
        create_reserved_test_invoice(db, **args, return_url='https://closed.example.invalid/return',
                                     post_test_payment=post)
    if case == 'wrong_owner':
        args['owner_id'] = second['owner_id']
    if case == 'wrong_quote':
        args['quote_digest'] = '0' * 64
    calls = []
    def get(**kw):
        from copy import deepcopy
        calls.append(kw)
        data = deepcopy(responses[0])
        if case == 'wrong_payment':
            data['id'] = OTHER_PAYMENT
        elif case == 'canceled':
            data['status'] = 'canceled'
        elif case == 'unsafe_url':
            data['confirmation']['confirmation_url'] = 'https://evil.invalid/'
        elif case == 'refund_during_get':
            with Session(engine) as db:
                db.get(Order, first['order_id']).status = 'refunded'
                db.commit()
        elif case == 'succeeded':
            data.update(status='succeeded', paid=True)
        return data
    with Session(engine) as db:
        if case == 'succeeded':
            result = resume_bound_test_invoice(db, **args, get_test_payment=get)
            assert result.payment_id == PAYMENT and result.confirmation_url is None
        else:
            with pytest.raises(ValueError):
                resume_bound_test_invoice(db, **args, get_test_payment=get)
    if case in ('wrong_owner', 'wrong_quote'):
        assert calls == []
    else:
        assert len(calls) == 1
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        assert order.status == ('refunded' if case == 'refund_during_get' else 'created')
        assert order.provider_payment_id == PAYMENT
        assert 'yookassa_test_receipt_v1' not in order.meta


def _reservation_confirmation_args(first):
    return {**{k: first[k] for k in ('order_id', 'owner_id', 'account_id', 'quote_digest')},
            'return_url': 'https://closed.example.invalid/return',
            'confirmed_quote_digest': first['quote_digest'], 'confirmation_generation': 'a' * 64}


@pytest.mark.parametrize('bad', [
    {'confirmed_quote_digest': '0' * 64},
    {'confirmed_quote_digest': None},
    {'confirmation_generation': None},
    {'confirmation_generation': 'invalid'},
])
def test_checkout_confirmation_pair_rejects_without_reservation(prepared, bad):
    from backend.app.services import web_test_invoice as service

    engine, (first, _) = prepared
    with Session(engine) as db, pytest.raises(ValueError):
        service.reserve_test_invoice_creation(db, **{**_reservation_confirmation_args(first), **bad})
    with Session(engine) as db:
        meta = db.get(Order, first['order_id']).meta
        assert service.CREATION_KEY not in meta
        assert service.CHECKOUT_CONFIRMATION_KEY not in meta


def test_checkout_confirmation_atomic_reservation_and_retry(prepared):
    from backend.app.services import web_test_invoice as service

    engine, (first, second) = prepared
    args = _reservation_confirmation_args(first)
    with Session(engine) as db, pytest.raises(ValueError):
        service.reserve_test_invoice_creation(db, **{**args, 'owner_id': second['owner_id']})
    with Session(engine) as db:
        record = service.reserve_test_invoice_creation(db, **args)
    with Session(engine) as db:
        meta = db.get(Order, first['order_id']).meta
        assert meta[service.CREATION_KEY] == record
        assert meta[service.CHECKOUT_CONFIRMATION_KEY] == {
            'version': 1, 'order_id': first['order_id'], 'owner_id': first['owner_id'],
            'quote_digest': first['quote_digest'], 'session_generation': 'a' * 64}
        assert 'session_generation' not in record['request']['metadata']
    with Session(engine) as db:
        assert service.reserve_test_invoice_creation(db, **args) == record
    legacy = {k: v for k, v in args.items()
              if k not in ('confirmed_quote_digest', 'confirmation_generation')}
    with Session(engine) as db, pytest.raises(ValueError):
        service.reserve_test_invoice_creation(db, **legacy)
    with Session(engine) as db, pytest.raises(ValueError):
        service.reserve_test_invoice_creation(db, **{**args, 'confirmation_generation': 'b' * 64,
            'return_url': 'https://different.example.invalid/return'})
    with Session(engine) as db:
        assert db.get(Order, first['order_id']).meta == meta
        db.rollback()
        assert service.reserve_test_invoice_creation(db, **{**args,
            'confirmation_generation': 'b' * 64}) == record
    with Session(engine) as db:
        assert db.get(Order, first['order_id']).meta[service.CHECKOUT_CONFIRMATION_KEY][
            'session_generation'] == 'b' * 64


def test_checkout_confirmation_stale_snapshot_rejected_under_lock(prepared):
    from backend.app.services import web_test_invoice as service

    engine, (first, _) = prepared
    args = _reservation_confirmation_args(first)
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        order.meta = {**order.meta, 'questionnaire_v1': {'purpose': 'fear'}}
        new_digest = prepared_input_digest(order.meta, order_id=order.id,
            owner_id=order.user_id, child_id=order.child_id, tariff=order.tariff,
            amount_rub=order.amount_rub, provider=order.provider)
        order.meta = {**order.meta, 'prepared_input_v1': new_digest}
        db.commit()
    with Session(engine) as db, pytest.raises(ValueError):
        service.reserve_test_invoice_creation(db, **{**args, 'quote_digest': new_digest})
    with Session(engine) as db:
        meta = db.get(Order, first['order_id']).meta
        assert service.CREATION_KEY not in meta
        assert service.CHECKOUT_CONFIRMATION_KEY not in meta


def test_checkout_confirmation_upgrades_existing_reservation(prepared):
    from backend.app.services import web_test_invoice as service

    engine, (first, _) = prepared
    args = _reservation_confirmation_args(first)
    legacy = {k: v for k, v in args.items()
              if k not in ('confirmed_quote_digest', 'confirmation_generation')}
    with Session(engine) as db:
        record = service.reserve_test_invoice_creation(db, **legacy)
    with Session(engine) as db:
        assert service.reserve_test_invoice_creation(db, **args) == record
    with Session(engine) as db:
        assert db.get(Order, first['order_id']).meta[service.CREATION_KEY] == record
        assert service.CHECKOUT_CONFIRMATION_KEY in db.get(Order, first['order_id']).meta


def test_terminal_cancellation_persists_without_unlocking(prepared, monkeypatch):
    from backend.app.services.web_test_invoice import (
        CANCELLATION_KEY, reserve_test_invoice_creation, require_verified_test_invoice,
    )
    from backend.app.services.yookassa_test_readback import VerifiedTestCancellation
    engine, (first, _) = prepared
    with Session(engine) as db:
        bind_test_invoice(db, **first)
    with Session(engine) as db:
        before = dict(db.get(Order, first['order_id']).meta)
    calls = _mock_invoice_readback(monkeypatch, first, change={
        'status': 'canceled', 'paid': False, 'refundable': False})
    for _ in range(2):
        with pytest.raises(VerifiedTestCancellation):
            _confirm_reserved(engine, first)
        with Session(engine) as db:
            order = db.get(Order, first['order_id'])
            assert order.status == 'created' and order.provider_payment_id == PAYMENT
            assert order.meta == {**before, CANCELLATION_KEY: before['yookassa_test_invoice_v1']}
            with pytest.raises(ValueError):
                require_verified_test_invoice(db, order)
    assert calls == [('GET', '/v3/payments/' + PAYMENT)] * 2
    _mock_invoice_readback(monkeypatch, first)
    with pytest.raises(ValueError):
        _confirm_reserved(engine, first)
    with Session(engine) as db, pytest.raises(ValueError):
        bind_test_invoice(db, **{**first, 'payment_id': OTHER_PAYMENT})
    with Session(engine) as db, pytest.raises(ValueError):
        reserve_test_invoice_creation(db, **{k: first[k] for k in (
            'order_id', 'owner_id', 'account_id', 'quote_digest')},
            return_url='https://checkout.invalid/')
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        assert order.status == 'created'
        assert order.meta == {**before, CANCELLATION_KEY: before['yookassa_test_invoice_v1']}


@pytest.mark.parametrize('marker', ['yookassa_test_receipt_v1', 'rub_production_v1',
                                    'yookassa_test_full_refund_v1', 'yookassa_test_cancellation_v1'])
def test_cancel_refuses_conflicting_evidence(prepared, monkeypatch, marker):
    engine, (first, _) = prepared
    with Session(engine) as db:
        bind_test_invoice(db, **first)
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        order.meta = {**order.meta, marker: None}
        before = dict(order.meta)
        db.commit()
    _mock_invoice_readback(monkeypatch, first, change={
        'status': 'canceled', 'paid': False, 'refundable': False})
    with pytest.raises(ValueError):
        _confirm_reserved(engine, first)
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        assert order.status == 'created' and order.meta == before


def test_cancellation_cannot_override_concurrent_paid_confirmation(prepared, monkeypatch):
    from backend.app.services.web_test_invoice import CANCELLATION_KEY
    engine, (first, _) = prepared
    with Session(engine) as db:
        bind_test_invoice(db, **first)

    def pay():
        _mock_invoice_readback(monkeypatch, first)
        _confirm_reserved(engine, first)

    _mock_invoice_readback(monkeypatch, first, callback=pay, change={
        'status': 'canceled', 'paid': False, 'refundable': False})
    with pytest.raises(ValueError):
        _confirm_reserved(engine, first)
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        assert order.status == 'paid' and CANCELLATION_KEY not in order.meta
        assert order.meta['yookassa_test_receipt_v1'] == order.meta['yookassa_test_invoice_v1']


def test_stale_success_cannot_override_concurrent_cancellation(prepared, monkeypatch):
    from backend.app.services.web_test_invoice import CANCELLATION_KEY
    from backend.app.services.yookassa_test_readback import VerifiedTestCancellation
    engine, (first, _) = prepared
    with Session(engine) as db:
        bind_test_invoice(db, **first)

    def cancel():
        _mock_invoice_readback(monkeypatch, first, change={
            'status': 'canceled', 'paid': False, 'refundable': False})
        with pytest.raises(VerifiedTestCancellation):
            _confirm_reserved(engine, first)

    _mock_invoice_readback(monkeypatch, first, callback=cancel)
    with pytest.raises(ValueError):
        _confirm_reserved(engine, first)
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        assert order.status == 'created'
        assert order.meta[CANCELLATION_KEY] == order.meta['yookassa_test_invoice_v1']
        assert 'yookassa_test_receipt_v1' not in order.meta
