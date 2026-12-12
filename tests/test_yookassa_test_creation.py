from copy import deepcopy
import pytest
from backend.app.services import yookassa_test_creation as service


PAYMENT = '23d93cac-000f-5000-8000-126628f15141'
URL = 'https://yoomoney.ru/api-pages/v2/payment-confirm/epl?orderId=' + PAYMENT
RESERVATION = {'account_id': '100500', 'idempotency_key': 'a' * 32,
    'request': {'amount': {'value': '100.00', 'currency': 'RUB'}, 'capture': True,
        'confirmation': {'type': 'redirect', 'return_url': 'https://closed.example.invalid/return'},
        'metadata': {'order_id': '1', 'prepared_input_sha256': 'b' * 64}}}
ARGS = {'order_id': 1, 'owner_id': 2, 'account_id': '100500', 'quote_digest': 'b' * 64,
        'return_url': 'https://closed.example.invalid/return'}


def response():
    return {'id': PAYMENT, 'test': True, 'status': 'pending', 'paid': False,
            'amount': deepcopy(RESERVATION['request']['amount']),
            'recipient': {'account_id': '100500'},
            'metadata': deepcopy(RESERVATION['request']['metadata']),
            'confirmation': {'type': 'redirect', 'confirmation_url': URL}}


@pytest.mark.parametrize('field,value', [
    ('test', False), ('test', 1), ('id', 'bad'), ('paid', 0), ('status', 'canceled'),
    ('recipient', {'account_id': '100501'}), ('metadata', {'order_id': '9'}),
    ('amount', {'value': '101.00', 'currency': 'RUB'}),
    ('confirmation', {'type': 'redirect', 'confirmation_url': 'https://yoomoney.ru.evil.invalid/'}),
    ('confirmation', {'type': 'redirect', 'confirmation_url': 'https://yoomoney.ru@evil.invalid/'}),
    ('confirmation', {'type': 'redirect', 'confirmation_url': 'http://yoomoney.ru/'}),
    ('confirmation', {'type': 'redirect', 'confirmation_url': 'https://yoomoney.ru/\n'}),
])
def test_invalid_response_not_bound(monkeypatch, field, value):
    monkeypatch.setattr(service, 'reserve_test_invoice_creation', lambda *a, **k: deepcopy(RESERVATION))
    monkeypatch.setattr(service, 'bind_test_invoice', lambda *a, **k: pytest.fail('must not bind'))
    data = response()
    data[field] = value
    with pytest.raises(ValueError):
        service.create_reserved_test_invoice(object(), **ARGS, post_test_payment=lambda **k: data)


def test_pending_bind_before_return_and_retry(monkeypatch):
    calls = []
    def reserve(*a, **k):
        calls.append('reserve')
        return deepcopy(RESERVATION)
    def bind(*a, **k):
        assert k['creation_reservation'] == RESERVATION
        assert k['payment_id'] == PAYMENT
        calls.append('bind')
    def post(**k):
        assert k['idempotency_key'] == RESERVATION['idempotency_key']
        assert k['request'] == RESERVATION['request']
        k['request']['capture'] = False
        calls.append('post')
        if calls.count('post') == 1:
            raise TimeoutError('synthetic ambiguous failure')
        return response()
    monkeypatch.setattr(service, 'reserve_test_invoice_creation', reserve)
    monkeypatch.setattr(service, 'bind_test_invoice', bind)
    with pytest.raises(TimeoutError):
        service.create_reserved_test_invoice(object(), **ARGS, post_test_payment=post)
    result = service.create_reserved_test_invoice(object(), **ARGS, post_test_payment=post)
    assert result == service.CreatedTestInvoice(PAYMENT, URL)
    assert calls == ['reserve', 'post', 'reserve', 'post', 'bind']


def test_completed_retry_has_no_redirect():
    data = response()
    data.update(status='succeeded', paid=True)
    del data['confirmation']
    assert service.validate_creation_response(data, RESERVATION) == service.CreatedTestInvoice(PAYMENT, None)


def test_bind_failure_never_returns_redirect(monkeypatch):
    monkeypatch.setattr(service, 'reserve_test_invoice_creation', lambda *a, **k: deepcopy(RESERVATION))
    def bind(*a, **k):
        raise ValueError('synthetic binding conflict')
    monkeypatch.setattr(service, 'bind_test_invoice', bind)
    with pytest.raises(ValueError, match='binding conflict'):
        service.create_reserved_test_invoice(object(), **ARGS, post_test_payment=lambda **k: response())


@pytest.mark.parametrize('with_refund_field', [True, False])
def test_canceled_creation_preserves_id_for_readback_only(monkeypatch, with_refund_field):
    calls = []
    data = response()
    data.update(status='canceled', paid=False, refundable=False)
    # Even a supplied redirect must not be used for a canceled payment.
    data['confirmation'] = {'type': 'redirect', 'confirmation_url': 'https://evil.invalid/'}
    if with_refund_field:
        data['refunded_amount'] = {'value': '0.00', 'currency': 'RUB'}
    def reserve(*a, **k):
        calls.append('reserve')
        return deepcopy(RESERVATION)
    def post(**k):
        calls.append('post')
        assert k['idempotency_key'] == RESERVATION['idempotency_key']
        return data
    def bind(*a, **k):
        calls.append('bind')
        assert k['payment_id'] == PAYMENT
        assert k['creation_reservation'] == RESERVATION
    monkeypatch.setattr(service, 'reserve_test_invoice_creation', reserve)
    monkeypatch.setattr(service, 'bind_test_invoice', bind)
    assert service.create_reserved_test_invoice(
        object(), **ARGS, post_test_payment=post) == service.CreatedTestInvoice(PAYMENT, None)
    assert calls == ['reserve', 'post', 'bind']


@pytest.mark.parametrize('change', [
    {'paid': True}, {'paid': 0}, {'refundable': True}, {'refundable': 0},
    {'refundable': None}, {'refunded_amount': {'value': '1.00', 'currency': 'RUB'}},
    {'test': False}, {'id': 'wrong'}, {'recipient': {'account_id': '100501'}},
    {'amount': {'value': '101.00', 'currency': 'RUB'}},
    {'metadata': {'order_id': '9'}}, {'status': 'waiting_for_capture'},
])
def test_ambiguous_cancellation_never_binds(monkeypatch, change):
    data = response()
    data.update(status='canceled', paid=False, refundable=False)
    data.update(change)
    monkeypatch.setattr(service, 'reserve_test_invoice_creation',
                        lambda *a, **k: deepcopy(RESERVATION))
    monkeypatch.setattr(service, 'bind_test_invoice',
                        lambda *a, **k: pytest.fail('must not bind'))
    with pytest.raises(ValueError):
        service.create_reserved_test_invoice(object(), **ARGS, post_test_payment=lambda **k: data)


@pytest.mark.parametrize('retry_id', [None, '23d93cac-000f-5000-8000-126628f15142'])
def test_creation_forwards_exact_retry_and_session_proof(monkeypatch, retry_id):
    calls = []
    db = object()
    guard = lambda active_db: None
    fresh = {**RESERVATION, 'idempotency_key': 'c' * 32}
    def reserve(active_db, **kwargs):
        assert active_db is db
        assert kwargs == {**ARGS, 'confirmed_quote_digest': ARGS['quote_digest'],
            'confirmation_generation': 'd' * 64, 'require_active_session': guard,
            'retry_canceled_payment_id': retry_id}
        calls.append('reserve')
        return fresh
    def post(**kwargs):
        assert kwargs == {'account_id': ARGS['account_id'],
            'idempotency_key': fresh['idempotency_key'], 'request': fresh['request']}
        assert kwargs['request'] is not fresh['request']
        calls.append('post')
        return response()
    def bind(active_db, **kwargs):
        assert active_db is db
        assert kwargs['creation_reservation'] is fresh
        assert kwargs['payment_id'] == PAYMENT
        calls.append('bind')
    monkeypatch.setattr(service, 'reserve_test_invoice_creation', reserve)
    monkeypatch.setattr(service, 'bind_test_invoice', bind)
    assert service.create_reserved_test_invoice(db, **ARGS, post_test_payment=post,
        confirmed_quote_digest=ARGS['quote_digest'], confirmation_generation='d' * 64,
        require_active_session=guard, retry_canceled_payment_id=retry_id) == service.CreatedTestInvoice(PAYMENT, URL)
    assert calls == ['reserve', 'post', 'bind']


def test_creation_rejected_retry_never_calls_provider(monkeypatch):
    def reject(*args, **kwargs):
        assert kwargs['retry_canceled_payment_id'] == PAYMENT
        raise ValueError('stale cancellation')
    monkeypatch.setattr(service, 'reserve_test_invoice_creation', reject)
    monkeypatch.setattr(service, 'bind_test_invoice', lambda *a, **k: pytest.fail('must not bind'))
    with pytest.raises(ValueError, match='stale cancellation'):
        service.create_reserved_test_invoice(object(), **ARGS,
            post_test_payment=lambda **k: pytest.fail('must not POST'), retry_canceled_payment_id=PAYMENT)
