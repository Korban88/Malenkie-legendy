import json
import ssl

import pytest
from backend.app.services import yookassa_test_transport as service


SHOP = {'account_id': '100500', 'test': True, 'status': 'enabled'}
PAYMENT = '23d93cac-000f-5000-8000-126628f15141'
KEY = 'a' * 32
REQUEST = {'amount': {'value': '100.00', 'currency': 'RUB'}, 'capture': True,
           'confirmation': {'type': 'redirect', 'return_url': 'https://example.invalid/return'},
           'metadata': {'order_id': '1', 'prepared_input_sha256': 'b' * 64}}


@pytest.fixture
def fake(monkeypatch):
    calls, responses, closed = [], [], []
    class Connection:
        def __init__(self, host, *, timeout, context):
            assert host == 'api.yookassa.ru' and timeout == 10
            assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
        def request(self, method, path, *, body, headers):
            calls.append((method, path, body, headers))
        def getresponse(self):
            item = responses.pop(0)
            if isinstance(item, Exception):
                raise item
            self.status, self.raw = item
            return self
        def read(self, n):
            assert n == service.MAX_RESPONSE + 1
            return self.raw[:n]
        def close(self):
            closed.append(True)
    monkeypatch.setattr(service.http.client, 'HTTPSConnection', Connection)
    return calls, responses, closed


def encoded(data):
    return (200, json.dumps(data).encode())


def transport():
    return service.TestShopTransport(enabled=True, account_id='100500', secret='test_synthetic')


def post(client):
    return client.post_test_payment(account_id='100500', idempotency_key=KEY, request=REQUEST)


@pytest.mark.parametrize('enabled,secret', [(False, 'test_synthetic'), (1, 'test_synthetic'),
    (True, 'live_synthetic'), (True, 'test_'), (True, 'test_bad\n')])
def test_configuration_rejects_before_network(fake, enabled, secret):
    with pytest.raises(service.TestTransportRejected):
        service.TestShopTransport(enabled=enabled, account_id='100500', secret=secret)
    assert fake[0] == []


@pytest.mark.parametrize('shop', [{**SHOP, 'test': False}, {**SHOP, 'test': 1},
    {**SHOP, 'account_id': 'other'}, {**SHOP, 'status': 'disabled'}])
def test_preflight_stops_post(fake, shop):
    calls, responses, closed = fake
    responses.append(encoded(shop))
    with pytest.raises(service.TestTransportRejected):
        post(transport())
    assert [(c[0], c[1]) for c in calls] == [('GET', '/v3/me')]
    assert len(closed) == 1


def test_creation_uses_saved_key_and_body_without_automatic_retry(fake):
    calls, responses, closed = fake
    payment = {'id': PAYMENT, 'test': True}
    responses.extend([encoded(SHOP), TimeoutError('synthetic'), encoded(SHOP), encoded(payment)])
    client = transport()
    with pytest.raises(service.TestTransportRejected):
        post(client)
    assert len(calls) == 2
    assert post(client) == payment
    assert calls[1] == calls[3]
    method, path, body, headers = calls[1]
    assert (method, path) == ('POST', '/v3/payments')
    assert json.loads(body) == REQUEST and headers['Idempotence-Key'] == KEY
    assert headers['Content-Type'] == 'application/json'
    assert 'Idempotence-Key' not in calls[0][3]
    assert len(closed) == 4


@pytest.mark.parametrize('reply', [(302, b''), (500, b''), (200, b'{"test":true,"test":true}'),
    (200, b'{"test":true,"x":NaN}'), (200, b'\xff'), (200, b'[]'),
    (200, b'x' * (service.MAX_RESPONSE + 1)), encoded({'test': False})])
def test_invalid_post_response_is_not_returned(fake, reply):
    calls, responses, closed = fake
    responses.extend([encoded(SHOP), reply])
    with pytest.raises(service.TestTransportRejected):
        post(transport())
    assert len(calls) == len(closed) == 2


def test_get_only_reads_exact_bound_payment(fake):
    calls, responses, closed = fake
    payment = {'id': PAYMENT, 'test': True}
    responses.extend([encoded(SHOP), encoded(payment)])
    assert transport().get_test_payment(account_id='100500', payment_id=PAYMENT) == payment
    assert [(c[0], c[1]) for c in calls] == [('GET', '/v3/me'), ('GET', '/v3/payments/' + PAYMENT)]
    assert len(closed) == 2


def test_wrong_account_or_invalid_key_or_id_never_connects(fake):
    client = transport()
    for kwargs in [{'account_id': 'other', 'idempotency_key': KEY},
                   {'account_id': '100500', 'idempotency_key': 'bad'}]:
        with pytest.raises(service.TestTransportRejected):
            client.post_test_payment(request=REQUEST, **kwargs)
    with pytest.raises(service.TestTransportRejected):
        client.get_test_payment(account_id='100500', payment_id='../me')
    assert fake[0] == []
