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
    # Preserve the ID of an exact terminal cancellation for a separate GET.
    # The POST is not a receipt and does not authorize another payment.
    if (data.get('status') == 'canceled' and data.get('paid') is False
            and data.get('refundable') is False
            and ('refunded_amount' not in data or
                 data['refunded_amount'] == {'value': '0.00', 'currency': 'RUB'})):
        return CreatedTestInvoice(payment_id, None)
    confirmation = data.get('confirmation')
    if (data.get('status') != 'pending' or data.get('paid') is not False
            or not isinstance(confirmation, dict) or confirmation.get('type') != 'redirect'):
        raise ValueError('Test creation requires reconciliation')
    return CreatedTestInvoice(payment_id, _redirect_url(confirmation.get('confirmation_url')))


def create_reserved_test_invoice(db, *, order_id, owner_id, account_id, quote_digest,
                                 return_url, post_test_payment, confirmed_quote_digest=None,
                                 confirmation_generation=None, require_active_session=None,
                                 retry_canceled_payment_id=None):
    """Commit reservation before I/O, then bind before returning a redirect.

    The callable must be a server-owned test-shop transport, not browser input.
    No automatic payment confirmation or generation. Explicit cancellation retry
    must pass the exact retired payment ID and session-bound confirmation.
    A browser caller supplies a trusted session-locking callback, invoked inside
    the reservation transaction. This service does not authenticate a browser.
    """
    reservation = reserve_test_invoice_creation(db, order_id=order_id, owner_id=owner_id,
        account_id=account_id, quote_digest=quote_digest, return_url=return_url,
        confirmed_quote_digest=confirmed_quote_digest,
        confirmation_generation=confirmation_generation,
        require_active_session=require_active_session,
        retry_canceled_payment_id=retry_canceled_payment_id)
    from copy import deepcopy
    data = post_test_payment(account_id=account_id, idempotency_key=reservation['idempotency_key'],
                             request=deepcopy(reservation['request']))
    created = validate_creation_response(data, reservation)
    binding = bind_test_invoice(db, order_id=order_id, owner_id=owner_id, account_id=account_id,
                      payment_id=created.payment_id, quote_digest=quote_digest,
                      creation_reservation=reservation)
    # Keep the binding durable even if the source changed during provider I/O.
    # Only a pending redirect requires another current-source check.
    if created.confirmation_url is not None:
        try:
            dialect = db.get_bind().dialect.name
            if dialect == 'sqlite':
                db.connection().exec_driver_sql('BEGIN IMMEDIATE')
            elif dialect != 'postgresql':
                raise ValueError('Unsupported invoice storage')
            current, saved, status = _resume_snapshot(db, order_id=order_id, owner_id=owner_id,
                account_id=account_id, quote_digest=quote_digest, lock=True,
                require_current_source=True)
            if current != binding or saved != reservation or status != 'created':
                raise ValueError('Bound invoice requires reconciliation')
        finally:
            db.rollback()
    return created


def _resume_snapshot(db, *, order_id, owner_id, account_id, quote_digest, lock,
                     require_current_source=False):
    from copy import deepcopy
    from .web_test_invoice import (
        CREATION_KEY, CANCELLATION_KEY, _saved_invoice, _require_creation_reservation, _record,
    )
    order, binding = _saved_invoice(db, order_id=order_id, owner_id=owner_id,
                                   account_id=account_id, lock=lock)
    reservation = order.meta.get(CREATION_KEY)
    saved = order.meta.get('yookassa_test_invoice_v1')
    expected = _record(binding)
    if (binding.quote_digest != quote_digest
            or not isinstance(saved, dict)
            or any(type(saved.get(k)) is not type(v) for k, v in expected.items())
            or 'yookassa_test_full_refund_v1' in order.meta
            or CANCELLATION_KEY in order.meta):
        raise ValueError('Bound invoice requires reconciliation')
    _require_creation_reservation(reservation, reservation, binding, already_bound=True)
    if require_current_source:
        from ..models import User
        from .story_lineage import saved_series, resolved_parent
        series = saved_series(order)
        if series is not None and series['mode'] == 'continue':
            owner = db.get(User, order.user_id)
            if owner is None:
                raise ValueError('Prepared order unavailable')
            resolved_parent(db, {'external_user_id': owner.external_id, 'channel': owner.channel},
                            order.child_id, series)
    return binding, deepcopy(reservation), order.status


def resume_bound_test_invoice(db, *, order_id, owner_id, account_id, quote_digest,
                              get_test_payment):
    """Recover a bound payment redirect via server-owned GET, never another POST.

    Does not confirm payment, deliver a book or authorize generation.
    The trusted transport must return a fresh provider object for this payment ID.
    """
    if db.in_transaction():
        raise ValueError('Invoice recovery requires a fresh session')
    args = dict(order_id=order_id, owner_id=owner_id, account_id=account_id,
                quote_digest=quote_digest)
    try:
        dialect = db.get_bind().dialect.name
        if dialect not in ('sqlite', 'postgresql'):
            raise ValueError('Unsupported invoice storage')
        before = _resume_snapshot(db, **args, lock=False)
        db.rollback()
        binding, reservation, status = before
        data = get_test_payment(account_id=account_id, payment_id=binding.payment_id)
        created = validate_creation_response(data, reservation)
        if (created.payment_id != binding.payment_id
                or (status == 'paid' and created.confirmation_url is not None)):
            raise ValueError('Bound invoice requires reconciliation')
        if dialect == 'sqlite':
            db.connection().exec_driver_sql('BEGIN IMMEDIATE')
        # Only a new opportunity to pay needs a current source. A terminal
        # provider response must remain available for independent reconciliation.
        if _resume_snapshot(db, **args, lock=True,
                            require_current_source=created.confirmation_url is not None) != before:
            raise ValueError('Bound invoice changed during recovery')
        db.rollback()
        return created
    except Exception:
        db.rollback()
        raise
