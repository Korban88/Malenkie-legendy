import base64
import json
from types import SimpleNamespace

import pytest

from backend.app.services import yookassa_test_readback as adapter


ID = '2419a771-000f-5000-9000-1edaf29243f2'
DIGEST = 'a' * 64
BINDING = dict(account_id='123', secret='synthetic-key', payment_id=ID,
               order_id=7, amount_minor=35000, quote_digest=DIGEST)


def payment():
    return dict(id=ID, test=True, paid=True, status='succeeded',
                amount={'value': '350.00', 'currency': 'RUB'},
                refunded_amount={'value': '0.00', 'currency': 'RUB'},
                recipient={'account_id': '123'},
                metadata={'order_id': '7', 'prepared_input_sha256': DIGEST})


def mock_readback(monkeypatch, data=None, *, status=200, raw=None, error=None):
    calls = []
    def connection(host, **kwargs):
        calls.append(('connect', host, kwargs['timeout']))
        def request(method, path, headers):
            calls.append((method, path, headers))
            if error:
                raise error
        def getresponse():
            return SimpleNamespace(status=status, read=lambda n: raw if raw is not None else json.dumps(data).encode())
        return SimpleNamespace(request=request, getresponse=getresponse, close=lambda: calls.append(('close',)))
    monkeypatch.setattr(adapter.http.client, 'HTTPSConnection', connection)
    return calls


def test_read_only_exact_binding(monkeypatch):
    calls = mock_readback(monkeypatch, payment())
    result = adapter.read_verified_test_payment(**BINDING)
    assert result == adapter.VerifiedTestPayment(ID, '123', 7, 35000, DIGEST)
    assert calls[0] == ('connect', 'api.yookassa.ru', 10)
    assert calls[1][:2] == ('GET', '/v3/payments/' + ID)
    headers = calls[1][2]
    assert set(headers) == {'Authorization', 'Accept'}
    assert headers['Accept'] == 'application/json'
    scheme, encoded = headers['Authorization'].split(' ', 1)
    assert scheme == 'Basic'
    assert base64.b64decode(encoded, validate=True).decode('ascii') == (
        BINDING['account_id'] + ':' + BINDING['secret'])
    assert calls[2:] == [('close',)]


@pytest.mark.parametrize('field,value', [
    ('id', 'different'), ('test', False), ('test', 1), ('paid', False), ('paid', 1),
    ('status', 'pending'), ('status', 'waiting_for_capture'), ('status', 'canceled'),
    ('amount', {'value': '349.99', 'currency': 'RUB'}),
    ('amount', {'value': '350.00', 'currency': 'XTR'}),
    ('amount', {'value': 350, 'currency': 'RUB'}),
    ('refunded_amount', {'value': '0.01', 'currency': 'RUB'}),
    ('refunded_amount', None), ('recipient', {'account_id': '999'}),
    ('metadata', {'order_id': '8', 'prepared_input_sha256': DIGEST}),
    ('metadata', {'order_id': '7', 'prepared_input_sha256': 'b'*64}),
    ('metadata', None),
])
def test_mismatched_response_rejected(monkeypatch, field, value):
    data = payment()
    data[field] = value
    calls = mock_readback(monkeypatch, data)
    with pytest.raises(adapter.ReadbackRejected):
        adapter.read_verified_test_payment(**BINDING)
    assert calls[-1] == ('close',)


@pytest.mark.parametrize('status', [301, 401, 404, 429, 500])
def test_no_redirect_or_retry(monkeypatch, status):
    calls = mock_readback(monkeypatch, payment(), status=status)
    with pytest.raises(adapter.ReadbackRejected):
        adapter.read_verified_test_payment(**BINDING)
    assert len(calls) == 3


@pytest.mark.parametrize('raw', [b'not-json', b'{"test":false,"test":true}', b'x'*(adapter.MAX_RESPONSE+1)])
def test_bad_response(monkeypatch, raw):
    mock_readback(monkeypatch, raw=raw)
    with pytest.raises(adapter.ReadbackRejected):
        adapter.read_verified_test_payment(**BINDING)


@pytest.mark.parametrize('field,value', [('payment_id', '../refunds'), ('amount_minor', True),
                                        ('order_id', 0), ('quote_digest', ''), ('secret', ''),
                                        ('account_id', '123:other')])
def test_invalid_expected_binding_never_connects(monkeypatch, field, value):
    calls = mock_readback(monkeypatch, payment())
    with pytest.raises(adapter.ReadbackRejected):
        adapter.read_verified_test_payment(**{**BINDING, field: value})
    assert calls == []


def test_connection_failure_is_closed(monkeypatch):
    calls = mock_readback(monkeypatch, error=TimeoutError('synthetic timeout'))
    with pytest.raises(adapter.ReadbackRejected):
        adapter.read_verified_test_payment(**BINDING)
    assert calls[-1] == ('close',)


@pytest.mark.parametrize('with_refund_field', [True, False])
def test_exact_terminal_cancellation_is_not_receipt(monkeypatch, with_refund_field):
    data = payment()
    data.update(status='canceled', paid=False, refundable=False)
    if not with_refund_field:
        del data['refunded_amount']
    calls = mock_readback(monkeypatch, data)
    with pytest.raises(adapter.VerifiedTestCancellation) as caught:
        adapter.read_verified_test_payment(**BINDING)
    assert caught.value.cancellation == adapter.CanceledTestPayment(ID, '123', 7, 35000, DIGEST)
    assert not hasattr(caught.value, 'payment')
    assert calls[1][:2] == ('GET', '/v3/payments/' + ID)
    assert calls[-1] == ('close',)


@pytest.mark.parametrize('change', [
    {'paid': True}, {'paid': 0}, {'refundable': True}, {'refundable': 0},
    {'refundable': None}, {'test': False}, {'id': 'wrong'},
    {'recipient': {'account_id': '999'}},
    {'amount': {'value': '349.99', 'currency': 'RUB'}},
    {'metadata': {'order_id': '8', 'prepared_input_sha256': DIGEST}},
    {'refunded_amount': {'value': '0.01', 'currency': 'RUB'}},
    {'refunded_amount': None}, {'status': 'pending'},
])
def test_ambiguous_cancellation_remains_rejected(monkeypatch, change):
    data = payment()
    data.update(status='canceled', paid=False, refundable=False)
    data.update(change)
    mock_readback(monkeypatch, data)
    with pytest.raises(adapter.ReadbackRejected) as caught:
        adapter.read_verified_test_payment(**BINDING)
    assert type(caught.value) is adapter.ReadbackRejected
