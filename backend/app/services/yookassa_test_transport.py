"""Server-owned test-shop transport. Never enables checkout by itself."""
import base64
import http.client
import json
import re
import ssl

from .yookassa_test_readback import HOST, MAX_RESPONSE, PAYMENT_ID, _object


class TestTransportRejected(ValueError):
    """The caller must reconcile the saved attempt; do not blindly retry."""


def _reject_constant(_):
    raise TestTransportRejected('Invalid provider JSON')


class TestShopTransport:
    def __init__(self, *, enabled=False, account_id, secret):
        if (enabled is not True or not isinstance(account_id, str)
                or not re.fullmatch(r'[0-9]{1,32}', account_id)
                or not isinstance(secret, str)
                or not re.fullmatch(r'test_[!-~]{1,256}', secret)):
            raise TestTransportRejected('Test shop transport is not configured')
        self._account = account_id
        self._auth = 'Basic ' + base64.b64encode(
            f'{account_id}:{secret}'.encode('ascii')).decode('ascii')

    def _exchange(self, method, path, *, body=None, key=None):
        headers = {'Authorization': self._auth, 'Accept': 'application/json'}
        if key is not None:
            headers.update({'Idempotence-Key': key, 'Content-Type': 'application/json'})
        connection = None
        try:
            connection = http.client.HTTPSConnection(
                HOST, timeout=10, context=ssl.create_default_context())
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            if response.status != 200:
                raise TestTransportRejected('Provider operation requires reconciliation')
            raw = response.read(MAX_RESPONSE + 1)
            if len(raw) > MAX_RESPONSE:
                raise TestTransportRejected('Provider response too large')
            data = json.loads(raw.decode('utf-8'), object_pairs_hook=_object,
                              parse_constant=_reject_constant)
        except (OSError, http.client.HTTPException, UnicodeError, ValueError, RecursionError):
            raise TestTransportRejected('Provider operation requires reconciliation') from None
        finally:
            if connection is not None:
                connection.close()
        if not isinstance(data, dict):
            raise TestTransportRejected('Invalid provider response')
        return data

    def _require_test_shop(self, account_id):
        if account_id != self._account:
            raise TestTransportRejected('Unexpected test shop')
        shop = self._exchange('GET', '/v3/me')
        if (shop.get('test') is not True or shop.get('account_id') != self._account
                or shop.get('status') != 'enabled'):
            raise TestTransportRejected('Provider did not confirm the test shop')

    def post_test_payment(self, *, account_id, idempotency_key, request):
        if (not isinstance(idempotency_key, str)
                or not re.fullmatch(r'[0-9a-f]{32}', idempotency_key)
                or not isinstance(request, dict)):
            raise TestTransportRejected('Invalid reserved test request')
        try:
            body = json.dumps(request, sort_keys=True, separators=(',', ':'),
                              allow_nan=False).encode('utf-8')
        except (TypeError, ValueError, RecursionError):
            raise TestTransportRejected('Invalid reserved test request') from None
        self._require_test_shop(account_id)
        data = self._exchange('POST', '/v3/payments', body=body, key=idempotency_key)
        if data.get('test') is not True:
            raise TestTransportRejected('Provider did not confirm a test payment')
        return data

    def get_test_payment(self, *, account_id, payment_id):
        if not isinstance(payment_id, str) or not PAYMENT_ID.fullmatch(payment_id):
            raise TestTransportRejected('Invalid bound test payment')
        self._require_test_shop(account_id)
        data = self._exchange('GET', '/v3/payments/' + payment_id)
        if data.get('test') is not True or data.get('id') != payment_id:
            raise TestTransportRejected('Provider did not confirm the bound test payment')
        return data
