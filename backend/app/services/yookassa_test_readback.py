"""Read-only test-shop boundary. No payment creation, capture or refund.

The expected payment ID and quote digest must come from a server-persisted
invoice binding, never from a browser or notification. A successful readback
is evidence at the provider, not a local authorization to spend or deliver.
"""
import base64
import http.client
import json
import re
import ssl
from dataclasses import dataclass


HOST = 'api.yookassa.ru'
MAX_RESPONSE = 131072
PAYMENT_ID = re.compile(r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}', re.ASCII)
DIGEST = re.compile(r'[0-9a-f]{64}', re.ASCII)


class ReadbackRejected(ValueError):
    pass


@dataclass(frozen=True)
class VerifiedTestPayment:
    payment_id: str
    account_id: str
    order_id: int
    amount_minor: int
    quote_digest: str


class VerifiedFullTestRefund(ReadbackRejected):
    """The trusted provider reports a full refund of this exact test payment."""

    def __init__(self, payment: VerifiedTestPayment):
        super().__init__('Test payment fully refunded')
        self.payment = payment


@dataclass(frozen=True)
class CanceledTestPayment:
    """Identity of a terminal cancellation; never a payment receipt."""
    payment_id: str
    account_id: str
    order_id: int
    amount_minor: int
    quote_digest: str


class VerifiedTestCancellation(ReadbackRejected):
    """Read-only evidence; does not itself authorize a retry or a state write."""

    def __init__(self, cancellation: CanceledTestPayment):
        super().__init__('Test payment canceled')
        self.cancellation = cancellation


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ReadbackRejected('Ambiguous provider response')
        result[key] = value
    return result


def read_verified_test_payment(*, account_id: str, secret: str, payment_id: str,
                               order_id: int, amount_minor: int,
                               quote_digest: str) -> VerifiedTestPayment:
    if (not isinstance(account_id, str) or not re.fullmatch(r'[0-9]{1,32}', account_id)
            or not isinstance(secret, str) or not secret or not secret.isascii()
            or any(ord(c) < 33 or ord(c) > 126 for c in secret)
            or not isinstance(payment_id, str) or not PAYMENT_ID.fullmatch(payment_id)
            or type(order_id) is not int or order_id <= 0
            or type(amount_minor) is not int or amount_minor <= 0
            or not isinstance(quote_digest, str) or not DIGEST.fullmatch(quote_digest)):
        raise ReadbackRejected('Invalid expected invoice binding')
    auth = base64.b64encode(f'{account_id}:{secret}'.encode('ascii')).decode('ascii')
    connection = http.client.HTTPSConnection(HOST, timeout=10, context=ssl.create_default_context())
    try:
        connection.request('GET', '/v3/payments/' + payment_id,
                           headers={'Authorization': 'Basic ' + auth, 'Accept': 'application/json'})
        response = connection.getresponse()
        if response.status != 200:
            raise ReadbackRejected('Provider readback unavailable')
        raw = response.read(MAX_RESPONSE + 1)
        if len(raw) > MAX_RESPONSE:
            raise ReadbackRejected('Provider response too large')
        data = json.loads(raw, object_pairs_hook=_object)
    except (OSError, http.client.HTTPException, UnicodeError, json.JSONDecodeError, RecursionError):
        raise ReadbackRejected('Provider readback unavailable') from None
    finally:
        connection.close()
    expected_value = f'{amount_minor // 100}.{amount_minor % 100:02d}'
    if (not isinstance(data, dict) or data.get('id') != payment_id
            or data.get('test') is not True
            or data.get('amount') != {'value': expected_value, 'currency': 'RUB'}
            or not isinstance(data.get('recipient'), dict)
            or data['recipient'].get('account_id') != account_id
            or not isinstance(data.get('metadata'), dict)
            or data['metadata'].get('order_id') != str(order_id)
            or data['metadata'].get('prepared_input_sha256') != quote_digest):
        raise ReadbackRejected('Payment does not match test invoice')
    # A documented canceled object can omit refunded_amount. Contradictory
    # or partial-payment evidence must not authorize cancellation.
    if (data.get('status') == 'canceled' and data.get('paid') is False
            and data.get('refundable') is False
            and ('refunded_amount' not in data or
                 data['refunded_amount'] == {'value': '0.00', 'currency': 'RUB'})):
        raise VerifiedTestCancellation(CanceledTestPayment(
            payment_id, account_id, order_id, amount_minor, quote_digest))
    if data.get('status') != 'succeeded' or data.get('paid') is not True:
        raise ReadbackRejected('Payment does not match test invoice')
    verified = VerifiedTestPayment(payment_id, account_id, order_id, amount_minor, quote_digest)
    refunded = data.get('refunded_amount')
    if refunded == {'value': expected_value, 'currency': 'RUB'}:
        raise VerifiedFullTestRefund(verified)
    if refunded != {'value': '0.00', 'currency': 'RUB'}:
        raise ReadbackRejected('Payment does not match test invoice')
    return verified
