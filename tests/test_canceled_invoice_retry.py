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
