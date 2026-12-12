"""Explicit canceled-invoice retry storage; providers and sessions are synthetic."""
from types import SimpleNamespace
import pytest
from sqlalchemy.orm import Session

from backend.app.config import get_settings
from backend.app.models import Order
from backend.app.services import web_test_invoice as invoice
from backend.app.services.payment_service import confirm_order
from backend.app.services.yookassa_test_readback import VerifiedTestCancellation
from test_telegram_checkout import checkout_engine, checkout_postgres
from test_payment_registry_writers import activate, rows
from test_web_test_invoice import prepared, PAYMENT, OTHER_PAYMENT, _mock_invoice_readback, _confirm_reserved


def args(first):
    return {**{k: first[k] for k in ('order_id', 'owner_id', 'account_id', 'quote_digest')},
            'return_url': 'https://checkout.invalid/', 'confirmed_quote_digest': first['quote_digest'],
            'confirmation_generation': 'a' * 64, 'require_active_session': lambda db: None}


def cancel(engine, first, monkeypatch, reservation):
    with Session(engine) as db:
        invoice.bind_test_invoice(db, **first, creation_reservation=reservation)
    _mock_invoice_readback(monkeypatch, first, change={
        'status': 'canceled', 'paid': False, 'refundable': False})
    with pytest.raises(VerifiedTestCancellation):
        _confirm_reserved(engine, first)


def snapshot(engine, first):
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        return order.status, order.provider_payment_id, order.meta, rows(engine)


def test_retry_retains_history_and_blocks_old_identity(prepared, monkeypatch):
    engine, (first, second) = prepared
    activate(engine, monkeypatch)
    with Session(engine) as db:
        old = invoice.reserve_test_invoice_creation(db, **args(first))
    cancel(engine, first, monkeypatch, old)
    before = snapshot(engine, first)
    retry = dict(args(first), retry_canceled_payment_id=PAYMENT)
    with Session(engine) as db:
        new = invoice.reserve_test_invoice_creation(db, **retry)
    status, payment_id, meta, history = snapshot(engine, first)
    assert status == 'created' and payment_id is None and history == before[3]
    assert new['idempotency_key'] != old['idempotency_key']
    assert meta[invoice.CANCELLATION_HISTORY_KEY] == [{
        'invoice': before[2]['yookassa_test_invoice_v1'],
        'cancellation': before[2][invoice.CANCELLATION_KEY],
        'creation': old, 'confirmation': before[2][invoice.CHECKOUT_CONFIRMATION_KEY]}]
    with Session(engine) as db:
        assert invoice.reserve_test_invoice_creation(db, **args(first)) == new
    with Session(engine) as db, pytest.raises(ValueError):
        invoice.reserve_test_invoice_creation(db, **retry)
    with Session(engine) as db, pytest.raises(ValueError):
        invoice.bind_test_invoice(db, **first, creation_reservation=old)
    with Session(engine) as db, pytest.raises(ValueError, match='already reserved'):
        invoice.bind_test_invoice(db, **first, creation_reservation=new)
    with Session(engine) as db, pytest.raises(ValueError):
        confirm_order(db, first['order_id'], OTHER_PAYMENT)
    with Session(engine) as db, pytest.raises(ValueError, match='already reserved'):
        invoice.bind_test_invoice(db, **second)
    assert snapshot(engine, first) == (status, payment_id, meta, history)
    fresh = {**first, 'payment_id': OTHER_PAYMENT}
    with Session(engine) as db:
        invoice.bind_test_invoice(db, **fresh, creation_reservation=new)
    _mock_invoice_readback(monkeypatch, fresh)
    _confirm_reserved(engine, fresh)
    status, payment_id, current, history = snapshot(engine, first)
    assert status == 'paid' and payment_id == OTHER_PAYMENT
    assert current[invoice.CANCELLATION_HISTORY_KEY] == meta[invoice.CANCELLATION_HISTORY_KEY]
    assert history == {('link', PAYMENT, first['order_id']), ('link', OTHER_PAYMENT, first['order_id'])}


@pytest.mark.parametrize('bad', ['no_session', 'wrong_id', 'wrong_quote', 'no_registry',
                                 'same_key', 'paid_marker', 'bad_history', 'missing_creation'])
def test_invalid_retry_cannot_release_binding(prepared, monkeypatch, bad):
    engine, (first, _) = prepared
    activate(engine, monkeypatch)
    with Session(engine) as db:
        old = invoice.reserve_test_invoice_creation(db, **args(first))
    cancel(engine, first, monkeypatch, old)
    retry = dict(args(first), retry_canceled_payment_id=PAYMENT)
    if bad == 'no_session':
        retry['require_active_session'] = None
    elif bad == 'wrong_id':
        retry['retry_canceled_payment_id'] = OTHER_PAYMENT
    elif bad == 'wrong_quote':
        retry['confirmed_quote_digest'] = '0' * 64
    elif bad == 'no_registry':
        monkeypatch.setattr(get_settings(), 'payment_identity_registry_required', False)
    elif bad == 'same_key':
        monkeypatch.setattr(invoice, 'uuid4', lambda: SimpleNamespace(hex=old['idempotency_key']))
    else:
        with Session(engine) as db:
            order = db.get(Order, first['order_id'])
            meta = dict(order.meta)
            if bad == 'paid_marker':
                meta[invoice.RUB_PRODUCTION_KEY] = 'started'
            elif bad == 'bad_history':
                meta[invoice.CANCELLATION_HISTORY_KEY] = [None]
            else:
                del meta[invoice.CREATION_KEY]
            order.meta = meta
            db.commit()
    before = snapshot(engine, first)
    with Session(engine) as db, pytest.raises(ValueError):
        invoice.reserve_test_invoice_creation(db, **retry)
    assert snapshot(engine, first) == before


def test_second_cancellation_preserves_first(prepared, monkeypatch):
    engine, (first, _) = prepared
    activate(engine, monkeypatch)
    with Session(engine) as db:
        old = invoice.reserve_test_invoice_creation(db, **args(first))
    cancel(engine, first, monkeypatch, old)
    with Session(engine) as db:
        second = invoice.reserve_test_invoice_creation(db, **args(first), retry_canceled_payment_id=PAYMENT)
    fresh = {**first, 'payment_id': OTHER_PAYMENT}
    cancel(engine, fresh, monkeypatch, second)
    with Session(engine) as db:
        third = invoice.reserve_test_invoice_creation(db, **args(first), retry_canceled_payment_id=OTHER_PAYMENT)
    status, payment_id, meta, history = snapshot(engine, first)
    assert status == 'created' and payment_id is None
    assert len({old['idempotency_key'], second['idempotency_key'], third['idempotency_key']}) == 3
    assert [entry['invoice']['payment_id'] for entry in meta[invoice.CANCELLATION_HISTORY_KEY]] == [PAYMENT, OTHER_PAYMENT]
    assert history == {('link', PAYMENT, first['order_id']), ('link', OTHER_PAYMENT, first['order_id'])}


@pytest.mark.parametrize('reply', ['success', 'canceled', 'refunded'])
@pytest.mark.parametrize('bind_replacement', [False, True])
def test_late_provider_readback_after_real_retry(prepared, monkeypatch, reply, bind_replacement):
    """The provider reply began on OLD; another session actually retires OLD."""
    engine, (first, _) = prepared
    activate(engine, monkeypatch)
    with Session(engine) as db:
        old = invoice.reserve_test_invoice_creation(db, **args(first))
    cancel(engine, first, monkeypatch, old)
    before = snapshot(engine, first)
    fresh = {**first, 'payment_id': OTHER_PAYMENT}
    after_rotation = []

    def rotate():
        assert not after_rotation
        with Session(engine) as db:
            new = invoice.reserve_test_invoice_creation(
                db, **args(first), retry_canceled_payment_id=PAYMENT)
        assert new['idempotency_key'] != old['idempotency_key']
        if bind_replacement:
            with Session(engine) as db:
                invoice.bind_test_invoice(db, **fresh, creation_reservation=new)
        after_rotation.append((new, snapshot(engine, first)))

    changes = {
        'success': {},
        'canceled': {'status': 'canceled', 'paid': False, 'refundable': False},
        'refunded': {'refunded_amount': {'value': '350.00', 'currency': 'RUB'}},
    }
    calls = _mock_invoice_readback(monkeypatch, first, change=changes[reply], callback=rotate)
    with pytest.raises(ValueError, match=(
            'Invoice changed during provider readback' if bind_replacement
            else 'Reserved invoice unavailable')):
        _confirm_reserved(engine, first)
    assert len(calls) == 1 and calls[0][0] == 'GET' and calls[0][1].endswith(PAYMENT)
    assert len(after_rotation) == 1
    new, rotated = after_rotation[0]
    assert snapshot(engine, first) == rotated
    status, payment_id, meta, history = rotated
    assert status == 'created' and payment_id == (OTHER_PAYMENT if bind_replacement else None)
    assert meta[invoice.CANCELLATION_HISTORY_KEY][0]['invoice'] == before[2]['yookassa_test_invoice_v1']
    assert history == ({('link', PAYMENT, first['order_id']), ('link', OTHER_PAYMENT, first['order_id'])}
                       if bind_replacement else before[3])
    assert not any(key in meta for key in ('yookassa_test_receipt_v1', invoice.CANCELLATION_KEY,
                                           'yookassa_test_full_refund_v1', invoice.RUB_PRODUCTION_KEY))

    if not bind_replacement:
        with Session(engine) as db:
            invoice.bind_test_invoice(db, **fresh, creation_reservation=new)
    fresh_calls = _mock_invoice_readback(monkeypatch, fresh)
    _confirm_reserved(engine, fresh)
    assert len(fresh_calls) == 1 and fresh_calls[0][1].endswith(OTHER_PAYMENT)
    status, payment_id, current, history = snapshot(engine, first)
    assert status == 'paid' and payment_id == OTHER_PAYMENT
    assert current['yookassa_test_receipt_v1']['payment_id'] == OTHER_PAYMENT
    assert current[invoice.CANCELLATION_HISTORY_KEY] == meta[invoice.CANCELLATION_HISTORY_KEY]
    assert history == {('link', PAYMENT, first['order_id']), ('link', OTHER_PAYMENT, first['order_id'])}


def test_retry_creation_recovers_lost_post_without_rotating_twice(prepared, monkeypatch):
    from backend.app.services import yookassa_test_creation as creation
    engine, (first, _) = prepared
    activate(engine, monkeypatch)
    with Session(engine) as db:
        old = invoice.reserve_test_invoice_creation(db, **args(first))
    cancel(engine, first, monkeypatch, old)
    before = snapshot(engine, first)
    requests = []

    def post(**kwargs):
        status, payment_id, meta, history = snapshot(engine, first)
        assert status == 'created' and payment_id is None and history == before[3]
        reservation = meta[invoice.CREATION_KEY]
        assert kwargs['idempotency_key'] == reservation['idempotency_key']
        assert kwargs['idempotency_key'] != old['idempotency_key']
        assert kwargs['request'] == reservation['request']
        assert meta[invoice.CANCELLATION_HISTORY_KEY][0]['creation'] == old
        requests.append(kwargs)
        if len(requests) == 1:
            raise TimeoutError('synthetic lost POST response')
        return {'id': OTHER_PAYMENT, 'test': True, 'status': 'pending', 'paid': False,
                'amount': kwargs['request']['amount'], 'metadata': kwargs['request']['metadata'],
                'recipient': {'account_id': kwargs['account_id']},
                'confirmation': {'type': 'redirect', 'confirmation_url': 'https://yoomoney.ru/test'}}

    retry = dict(args(first), retry_canceled_payment_id=PAYMENT, post_test_payment=post)
    with Session(engine) as db, pytest.raises(TimeoutError):
        creation.create_reserved_test_invoice(db, **retry)
    rotated = snapshot(engine, first)
    with Session(engine) as db, pytest.raises(ValueError):
        creation.create_reserved_test_invoice(db, **retry)
    assert len(requests) == 1 and snapshot(engine, first) == rotated
    with Session(engine) as db:
        created = creation.create_reserved_test_invoice(db, **args(first), post_test_payment=post)
    assert requests[0] == requests[1]
    assert created == creation.CreatedTestInvoice(OTHER_PAYMENT, 'https://yoomoney.ru/test')
    status, payment_id, meta, history = snapshot(engine, first)
    assert status == 'created' and payment_id == OTHER_PAYMENT
    assert meta[invoice.CANCELLATION_HISTORY_KEY] == rotated[2][invoice.CANCELLATION_HISTORY_KEY]
    assert history == {('link', PAYMENT, first['order_id']), ('link', OTHER_PAYMENT, first['order_id'])}
    assert 'yookassa_test_receipt_v1' not in meta


def test_browser_explicit_retry_requires_owned_session_and_recovers_lost_response(prepared, monkeypatch):
    """Use the mounted browser route and real reservation, with synthetic provider I/O."""
    import secrets
    import time
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy import update
    from backend.app.db import get_db
    from backend.app.models import User
    from backend.app.routers.web_parent_session import (
        COOKIE, FORM_GENERATION_HEADER, ParentSession, _digest, make_parent_router,
    )
    from backend.app.services import yookassa_test_creation as creation
    from backend.app.services import yookassa_test_transport as transport
    from test_browser_parent_checkout import bind_form

    engine, (first, second) = prepared
    ParentSession.__table__.create(engine, checkfirst=True)
    with Session(engine) as db:
        db.get(User, first['owner_id']).external_id = 'web:' + '1' * 32
        db.get(User, second['owner_id']).external_id = 'web:' + '2' * 32
        db.commit()
    activate(engine, monkeypatch)
    with Session(engine) as db:
        old = invoice.reserve_test_invoice_creation(db, **args(first))
    cancel(engine, first, monkeypatch, old)
    before = snapshot(engine, first)
    cfg = get_settings()
    monkeypatch.setattr(cfg, 'backend_internal_token', secrets.token_hex(32))
    monkeypatch.setattr(cfg, 'web_session_issuer_token', secrets.token_hex(32))
    monkeypatch.setattr(cfg, 'web_yookassa_test_creation_enabled', True)
    monkeypatch.setattr(cfg, 'web_yookassa_test_readback_enabled', True)
    monkeypatch.setattr(cfg, 'web_yookassa_test_account_id', first['account_id'])
    monkeypatch.setattr(cfg, 'web_yookassa_test_secret', 'test_' + secrets.token_hex(16))
    origin = 'https://checkout.invalid'
    app = FastAPI()
    app.include_router(make_parent_router(origin))

    def dependency():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_db] = dependency
    posts, reads = [], []
    saved = {}

    def forbidden(*args, **kwargs):
        pytest.fail('Unexpected external provider call')

    monkeypatch.setattr(transport.http.client, 'HTTPSConnection', forbidden)

    def post(self, *, account_id, idempotency_key, request):
        assert account_id == first['account_id']
        assert request['confirmation']['return_url'] == origin + '/'
        posts.append((idempotency_key, request))
        saved.update(id=OTHER_PAYMENT, test=True, amount=request['amount'],
                     recipient={'account_id': account_id}, metadata=request['metadata'],
                     status='pending', paid=False,
                     confirmation={'type': 'redirect', 'confirmation_url': 'https://yoomoney.ru/test'})
        if len(posts) == 1:
            raise transport.TestTransportRejected('Synthetic lost response')
        return dict(saved)

    def get(self, *, account_id, payment_id):
        reads.append((account_id, payment_id))
        return dict(saved)

    monkeypatch.setattr(transport.TestShopTransport, 'post_test_payment', post)
    monkeypatch.setattr(transport.TestShopTransport, 'get_test_payment', get)
    headers = {'Origin': origin}
    issuer = {'X-Legend-Web-Issuer-Key': cfg.web_session_issuer_token}
    body = {'order_id': first['order_id'], 'checkout_digest': first['quote_digest']}
    proof = {**body, 'canceled_payment_id': PAYMENT}
    retry = '/api/web/retry-test-invoice'
    ordinary = '/api/web/open-test-invoice'
    with TestClient(app, base_url=origin) as owner, TestClient(app, base_url=origin) as other:
        assert owner.post(retry, headers=headers, json=proof).status_code == 401
        for client, subject in ((owner, '1' * 32), (other, '2' * 32)):
            client.post('/api/internal/web/parent-session', headers=issuer,
                        json={'parent_subject': subject}).raise_for_status()
            bind_form(client, headers)
        # A fresh verified GET exposes only the exact cancellation to its owner.
        # It never creates or rotates a payment or dispatches production.
        confirm = '/api/web/confirm-test-payment'
        with monkeypatch.context() as patch:
            cancellation_reads = _mock_invoice_readback(patch, first, change={
                'status': 'canceled', 'paid': False, 'refundable': False})
            assert other.post(confirm, headers=headers,
                              json={'order_id': first['order_id']}).status_code == 404
            assert not cancellation_reads
            verified = owner.post(confirm, headers=headers,
                                  json={'order_id': first['order_id']})
            assert verified.status_code == 200, verified.text
            assert verified.headers['cache-control'] == 'no-store'
            assert verified.json() == {**proof, 'status': 'canceled'}
            assert len(cancellation_reads) == 1 and cancellation_reads[0][0] == 'GET'
        assert not posts and not reads and snapshot(engine, first) == before

        assert owner.post(retry, json=proof).status_code == 403
        assert other.post(retry, headers=headers, json=proof).status_code == 404
        assert owner.post(retry, headers=headers, json=body).status_code == 422
        assert owner.post(retry, headers=headers, json={**proof, 'amount': 1}).status_code == 422
        assert owner.post(retry, headers=headers, json={**proof, 'canceled_payment_id': OTHER_PAYMENT}).status_code == 409
        assert owner.post(retry, headers=headers, json={**proof, 'checkout_digest': '0' * 64}).status_code == 409
        assert owner.post(retry, headers={**headers, FORM_GENERATION_HEADER: '0' * 64}, json=proof).status_code == 401
        assert owner.post(ordinary, headers=headers, json=proof).status_code == 422
        assert owner.post(ordinary, headers=headers, json=body).status_code == 409
        assert not posts and not reads and snapshot(engine, first) == before

        key = _digest(owner.cookies.get(COOKIE))
        reserve = creation.reserve_test_invoice_creation

        def revoke_before_reserve(db, **kwargs):
            with Session(engine) as concurrent:
                concurrent.execute(update(ParentSession).where(ParentSession.digest == key)
                                   .values(revoked_at=int(time.time())))
                concurrent.commit()
            return reserve(db, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(creation, 'reserve_test_invoice_creation', revoke_before_reserve)
            assert owner.post(retry, headers=headers, json=proof).status_code == 401
        assert not posts and not reads and snapshot(engine, first) == before
        owner.post('/api/internal/web/parent-session', headers=issuer,
                   json={'parent_subject': '1' * 32}).raise_for_status()
        generation = bind_form(owner, headers)

        # The first network response is lost after the new reservation commits.
        assert owner.post(retry, headers=headers, json=proof).status_code == 409
        status, current, meta, registry = snapshot(engine, first)
        assert status == 'created' and current is None and registry == before[3]
        assert meta[invoice.CREATION_KEY]['idempotency_key'] != old['idempotency_key']
        assert meta[invoice.CHECKOUT_CONFIRMATION_KEY]['session_generation'] == generation
        history = meta[invoice.CANCELLATION_HISTORY_KEY]
        assert len(history) == 1 and history[0]['invoice']['payment_id'] == PAYMENT
        assert owner.post(retry, headers=headers, json=proof).status_code == 409
        assert len(posts) == 1 and not reads
        opened = owner.post(ordinary, headers=headers, json=body)
        assert opened.status_code == 200, opened.text
        assert opened.json() == {'order_id': first['order_id'], 'status': 'payment_required',
                                 'payment_url': 'https://yoomoney.ru/test'}
        assert opened.headers['cache-control'] == 'no-store'
        assert len(posts) == 2 and posts[0] == posts[1] and not reads
        assert owner.post(retry, headers=headers, json=proof).status_code == 409
        assert owner.post(ordinary, headers=headers, json=body).status_code == 200
        assert reads == [(first['account_id'], OTHER_PAYMENT)] and len(posts) == 2
        status, current, meta, registry = snapshot(engine, first)
        assert status == 'created' and current == OTHER_PAYMENT
        assert meta[invoice.CANCELLATION_HISTORY_KEY] == history
        assert registry == {('link', PAYMENT, first['order_id']),
                            ('link', OTHER_PAYMENT, first['order_id'])}
        assert 'yookassa_test_receipt_v1' not in meta
