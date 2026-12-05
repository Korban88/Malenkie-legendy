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
