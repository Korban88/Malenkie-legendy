"""Server-only creation orchestration; transport is injected by trusted server code."""
from dataclasses import dataclass
from urllib.parse import urlsplit
import re

from .web_test_invoice import reserve_test_invoice_creation, bind_test_invoice
from .yookassa_test_readback import PAYMENT_ID


@dataclass(frozen=True)
class CreatedTestInvoice:
    payment_id: str
    confirmation_url: str | None


def _redirect_url(value):
    if (not isinstance(value, str) or not value.isascii() or len(value) > 4096
            or any(ord(c) <= 32 or ord(c) == 127 for c in value) or '\\' in value):
        raise ValueError('Unsafe test confirmation URL')
    try:
        parsed = urlsplit(value)
        if (parsed.scheme != 'https' or parsed.netloc not in ('yoomoney.ru', 'yoomoney.ru:443')
                or not parsed.path.startswith('/') or parsed.fragment):
            raise ValueError('Unsafe test confirmation URL')
    except ValueError:
        raise ValueError('Unsafe test confirmation URL') from None
    return value


def validate_creation_response(data, reservation):
    """Check provider response before binding; never treat it as payment evidence."""
    if not isinstance(data, dict):
        raise ValueError('Invalid test creation response')
    payment_id = data.get('id')
    recipient, metadata = data.get('recipient'), data.get('metadata')
    if (not isinstance(payment_id, str) or not PAYMENT_ID.fullmatch(payment_id)
            or data.get('test') is not True
            or data.get('amount') != reservation['request']['amount']
            or not isinstance(recipient, dict)
            or recipient.get('account_id') != reservation['account_id']
            or not isinstance(metadata, dict)
            or metadata != reservation['request']['metadata']):
        raise ValueError('Test creation response does not match reservation')
    if data.get('status') == 'succeeded' and data.get('paid') is True:
        # A retry may find a completed payment. A separate readback is mandatory.
        return CreatedTestInvoice(payment_id, None)
    confirmation = data.get('confirmation')
    if (data.get('status') != 'pending' or data.get('paid') is not False
            or not isinstance(confirmation, dict) or confirmation.get('type') != 'redirect'):
        raise ValueError('Test creation requires reconciliation')
    return CreatedTestInvoice(payment_id, _redirect_url(confirmation.get('confirmation_url')))


def create_reserved_test_invoice(db, *, order_id, owner_id, account_id, quote_digest,
                                 return_url, post_test_payment):
    """Commit reservation before I/O, then bind before returning a redirect.

    The callable must be a server-owned test-shop transport, not browser input.
    No automatic payment confirmation, generation or retry after binding here.
    """
    reservation = reserve_test_invoice_creation(db, order_id=order_id, owner_id=owner_id,
        account_id=account_id, quote_digest=quote_digest, return_url=return_url)
    from copy import deepcopy
    data = post_test_payment(account_id=account_id, idempotency_key=reservation['idempotency_key'],
                             request=deepcopy(reservation['request']))
    created = validate_creation_response(data, reservation)
    bind_test_invoice(db, order_id=order_id, owner_id=owner_id, account_id=account_id,
                      payment_id=created.payment_id, quote_digest=quote_digest,
                      creation_reservation=reservation)
    return created
