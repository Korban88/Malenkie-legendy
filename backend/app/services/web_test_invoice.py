"""Server-only binding and readback confirmation of a prepared RUB test invoice."""
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..models import Child, Order, User
from ..money import Money
from .payment_service import prepared_input_digest
from .payment_id_registry import claim_payment_identity
from .payment_registry_checkout import checkout_registry
from .yookassa_test_readback import DIGEST, PAYMENT_ID
import json
import re
import time
from uuid import uuid4
from urllib.parse import urlsplit


RUB_PRODUCTION_KEY = 'rub_production_v1'
RUB_ATTEMPT_KEY = 'rub_production_attempt_v1'
CANCELLATION_KEY = 'yookassa_test_cancellation_v1'


class InvalidTestPaymentEvidence(ValueError):
    """Stored test payment evidence cannot authorize production."""


@dataclass(frozen=True)
class TestInvoiceBinding:
    payment_id: str
    account_id: str
    order_id: int
    amount_minor: int
    quote_digest: str


def _prepared_quote(db: Session, *, order_id: int, owner_id: int, account_id: str,
                    quote_digest: str, lock: bool):
    if (type(order_id) is not int or order_id <= 0
            or type(owner_id) is not int or owner_id <= 0
            or not isinstance(account_id, str) or not re.fullmatch(r'[0-9]{1,32}', account_id)
            or not isinstance(quote_digest, str) or not DIGEST.fullmatch(quote_digest)):
        raise InvalidTestPaymentEvidence('Invalid test invoice binding')
    query = select(Order).join(User, Order.user_id == User.id).join(
        Child, Order.child_id == Child.id).where(
        Order.id == order_id, Order.user_id == owner_id, Child.user_id == owner_id,
        User.channel == 'web', Order.provider == 'link', Order.tariff == 'story',
        Order.status.in_(('created', 'paid')))
    if lock:
        query = query.with_for_update(of=Order)
    order = db.scalar(query.execution_options(populate_existing=True))
    if order is None or not isinstance(order.meta, dict):
        raise InvalidTestPaymentEvidence('Prepared order unavailable')
    try:
        money = Money.from_rubles(order.amount_rub)
    except (TypeError, ValueError):
        raise InvalidTestPaymentEvidence('Prepared checkout integrity mismatch') from None
    meta = order.meta
    if (not isinstance(meta.get('web_checkout_v1'), dict)
            or not isinstance(meta.get('questionnaire_v1'), dict)
            or meta.get('money_v1') != money.to_metadata()
            or meta.get('prepared_input_v1') != quote_digest):
        raise InvalidTestPaymentEvidence('Prepared checkout integrity mismatch')
    try:
        actual_digest = prepared_input_digest(meta, order_id=order.id, owner_id=order.user_id,
            child_id=order.child_id, tariff=order.tariff, amount_rub=order.amount_rub,
            provider=order.provider)
    except (TypeError, ValueError):
        raise InvalidTestPaymentEvidence('Prepared checkout integrity mismatch') from None
    if actual_digest != quote_digest:
        raise InvalidTestPaymentEvidence('Prepared checkout integrity mismatch')
    return order, money


def _binding(db: Session, *, order_id: int, owner_id: int, account_id: str,
             payment_id: str, quote_digest: str, lock: bool):
    if not isinstance(payment_id, str) or not PAYMENT_ID.fullmatch(payment_id):
        raise InvalidTestPaymentEvidence('Invalid test invoice binding')
    order, money = _prepared_quote(db, order_id=order_id, owner_id=owner_id,
        account_id=account_id, quote_digest=quote_digest, lock=lock)
    return order, TestInvoiceBinding(payment_id, account_id, order_id, money.minor_units, quote_digest)


def _record(binding: TestInvoiceBinding) -> dict:
    return {'version': 1, 'test': True, 'account_id': binding.account_id,
            'payment_id': binding.payment_id, 'order_id': binding.order_id,
            'amount_minor': binding.amount_minor, 'quote_digest': binding.quote_digest}


def _require_creation_reservation(saved, supplied, binding, *, already_bound):
    """Check the exact server reservation under the order lock before binding."""
    if not isinstance(saved, dict) or not isinstance(supplied, dict):
        raise ValueError('Invoice creation reservation required')
    started = saved.get('reserved_at')
    key = saved.get('idempotency_key')
    request = saved.get('request')
    confirmation = request.get('confirmation') if isinstance(request, dict) else None
    url = confirmation.get('return_url') if isinstance(confirmation, dict) else None
    if (type(started) is not int or started <= 0
            or not isinstance(key, str) or not re.fullmatch(r'[0-9a-f]{32}', key)
            or not isinstance(url, str) or not url
            or (not already_bound and not 0 <= int(time.time()) - started < CREATION_RETRY_SECONDS)):
        raise ValueError('Invoice creation requires reconciliation')
    amount = binding.amount_minor
    expected = {'version': 1, 'account_id': binding.account_id, 'order_id': binding.order_id,
        'amount_minor': amount, 'quote_digest': binding.quote_digest,
        'idempotency_key': key, 'reserved_at': started,
        'request': {'amount': {'value': f'{amount // 100}.{amount % 100:02d}', 'currency': 'RUB'},
            'capture': True, 'confirmation': {'type': 'redirect', 'return_url': url},
            'metadata': {'order_id': str(binding.order_id), 'prepared_input_sha256': binding.quote_digest}}}
    try:
        canonical = lambda value: json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)
        matches = canonical(saved) == canonical(expected) == canonical(supplied)
    except (TypeError, ValueError):
        matches = False
    if not matches:
        raise ValueError('Invoice creation reservation mismatch')


def bind_test_invoice(db: Session, *, order_id: int, owner_id: int, account_id: str,
                      payment_id: str, quote_digest: str,
                      creation_reservation: dict | None = None) -> TestInvoiceBinding:
    """Reserve a provider-issued ID against a trusted server quote, before redirect.

    Call only from the server invoice-creation adapter, never with browser input.
    Caller must supply a fresh dedicated session; this function owns its transaction.
    For a reserved creation, pass the exact pre-I/O reservation; the legacy
    server-only path is retained for orders without a creation reservation.
    """
    if db.in_transaction():
        raise ValueError('Invoice binding requires a fresh session')
    try:
        dialect = db.get_bind().dialect.name
        if dialect == 'sqlite':
            db.connection().exec_driver_sql('BEGIN IMMEDIATE')
        elif dialect != 'postgresql':
            raise ValueError('Unsupported invoice storage')
        order, binding = _binding(db, order_id=order_id, owner_id=owner_id,
            account_id=account_id, payment_id=payment_id, quote_digest=quote_digest, lock=True)
        if CANCELLATION_KEY in order.meta:
            raise ValueError('Canceled invoice requires reconciliation')
        saved = order.meta.get('yookassa_test_invoice_v1')
        if CREATION_KEY in order.meta or creation_reservation is not None:
            _require_creation_reservation(order.meta.get(CREATION_KEY), creation_reservation,
                                          binding, already_bound=saved is not None)
        if saved is not None:
            if saved != _record(binding) or order.provider_payment_id != payment_id:
                raise ValueError('Invoice binding cannot change')
        else:
            if order.status != 'created' or order.provider_payment_id is not None:
                raise ValueError('Order cannot receive an invoice binding')
        active = checkout_registry(db)
        if active is not None:
            conn, registry = active
            claim_payment_identity(conn, Order.__table__, registry, order_id=order.id,
                                   provider=order.provider, payment_id=payment_id)
        if saved is None:
            order.provider_payment_id = payment_id
            order.meta = {**order.meta, 'yookassa_test_invoice_v1': _record(binding)}
        db.commit()
        return binding
    except IntegrityError:
        db.rollback()
        raise ValueError('Payment identifier already reserved') from None
    except Exception:
        db.rollback()
        raise


def _saved_invoice(db: Session, *, order_id: int, owner_id: int,
                   account_id: str, lock: bool):
    if type(order_id) is not int or order_id <= 0 or type(owner_id) is not int or owner_id <= 0:
        raise ValueError('Invalid order identity')
    row = db.scalar(select(Order).where(Order.id == order_id, Order.user_id == owner_id)
                    .execution_options(populate_existing=True))
    if row is None or not isinstance(row.meta, dict):
        raise InvalidTestPaymentEvidence('Reserved invoice unavailable')
    saved = row.meta.get('yookassa_test_invoice_v1')
    if not isinstance(saved, dict):
        raise InvalidTestPaymentEvidence('Reserved invoice unavailable')
    order, binding = _binding(db, order_id=order_id, owner_id=owner_id,
        account_id=account_id, payment_id=saved.get('payment_id'),
        quote_digest=saved.get('quote_digest'), lock=lock)
    if (order.meta.get('yookassa_test_invoice_v1') != _record(binding)
            or order.provider_payment_id != binding.payment_id):
        raise InvalidTestPaymentEvidence('Reserved invoice mismatch')
    return order, binding


def require_verified_test_invoice(db: Session, order: Order) -> None:
    """Check durable evidence under the order lock; no provider call or commit."""
    meta = order.meta
    saved = meta.get('yookassa_test_invoice_v1') if isinstance(meta, dict) else None
    if order.status != 'paid' or not isinstance(saved, dict):
        raise InvalidTestPaymentEvidence('Verified RUB test invoice required')
    locked, binding = _saved_invoice(db, order_id=order.id, owner_id=order.user_id,
                                    account_id=saved.get('account_id'), lock=True)
    expected = _record(binding)
    if (locked.status != 'paid' or 'yookassa_test_full_refund_v1' in locked.meta
            or CANCELLATION_KEY in locked.meta):
        raise InvalidTestPaymentEvidence('Verified RUB test invoice required')
    for key in ('yookassa_test_invoice_v1', 'yookassa_test_receipt_v1'):
        record = locked.meta.get(key)
        if (not isinstance(record, dict) or record != expected
                or any(type(record[k]) is not type(v) for k, v in expected.items())):
            raise InvalidTestPaymentEvidence('Verified RUB test receipt required')


def mark_rub_production_started(db: Session, order: Order) -> None:
    """Claim one provider attempt with durable identity; caller commits before I/O."""
    require_verified_test_invoice(db, order)
    if order.meta.get(RUB_PRODUCTION_KEY) != 'unstarted' or RUB_ATTEMPT_KEY in order.meta:
        raise ValueError('Production attempt requires reconciliation before retry')
    attempt = {'attempt_id': uuid4().hex, 'claimed_at': datetime.now(timezone.utc).isoformat()}
    claimed = db.execute(update(Order).where(
        Order.id == order.id, Order.user_id == order.user_id,
        Order.child_id == order.child_id, Order.provider == 'link',
        Order.status == 'paid', Order.provider_payment_id == order.provider_payment_id,
        Order.meta[RUB_PRODUCTION_KEY].as_string() == 'unstarted',
    ).values(meta={**order.meta, RUB_PRODUCTION_KEY: 'started', RUB_ATTEMPT_KEY: attempt})
      .execution_options(synchronize_session=False))
    if claimed.rowcount != 1:
        raise ValueError('Production attempt requires reconciliation before retry')
    db.expire(order, ['meta'])


def confirm_test_invoice(db: Session, *, order_id: int, owner_id: int,
                         account_id: str, secret: str,
                         stop_requested: Callable[[], bool] | None = None) -> TestInvoiceBinding:
    """Server-only test confirmation; credentials must come from trusted configuration.

    Use a fresh dedicated session. No HTTP write, generation or delivery here.
    Re-read the provider before each confirmation, then revalidate under a lock.
    """
    from .yookassa_test_readback import (
        read_verified_test_payment, VerifiedTestPayment, VerifiedFullTestRefund,
        CanceledTestPayment, VerifiedTestCancellation,
    )

    if db.in_transaction():
        raise ValueError('Invoice confirmation requires a fresh session')
    try:
        dialect = db.get_bind().dialect.name
        if dialect not in ('sqlite', 'postgresql'):
            raise ValueError('Unsupported invoice storage')
        _, expected = _saved_invoice(db, order_id=order_id, owner_id=owner_id,
                                    account_id=account_id, lock=False)
        db.rollback()  # No database lock or transaction during provider I/O.
        full_refund = None
        cancellation = None
        try:
            verified = read_verified_test_payment(account_id=expected.account_id, secret=secret,
                payment_id=expected.payment_id, order_id=expected.order_id,
                amount_minor=expected.amount_minor, quote_digest=expected.quote_digest)
        except VerifiedFullTestRefund as exc:
            full_refund = exc
            verified = exc.payment
        except VerifiedTestCancellation as exc:
            cancellation = exc
            verified = exc.cancellation
        # Cancelling an asyncio worker cannot interrupt a blocking HTTPS read.
        # Discard its late response before opening a new write transaction.
        if stop_requested is not None and stop_requested():
            raise InterruptedError('Invoice reconciliation stopped')
        evidence_type = CanceledTestPayment if cancellation is not None else VerifiedTestPayment
        if verified != evidence_type(expected.payment_id, expected.account_id,
                expected.order_id, expected.amount_minor, expected.quote_digest):
            raise ValueError('Verified payment mismatch')
        if dialect == 'sqlite':
            db.connection().exec_driver_sql('BEGIN IMMEDIATE')
        order, binding = _saved_invoice(db, order_id=order_id, owner_id=owner_id,
                                       account_id=account_id, lock=True)
        if binding != expected:
            raise ValueError('Invoice changed during provider readback')
        receipt = _record(binding)
        old = order.meta.get('yookassa_test_receipt_v1')
        if CANCELLATION_KEY in order.meta:
            saved = order.meta[CANCELLATION_KEY]
            if (not isinstance(saved, dict) or saved != receipt
                    or any(type(saved[k]) is not type(v) for k, v in receipt.items())
                    or cancellation is None):
                raise ValueError('Canceled invoice requires reconciliation')
        if cancellation is not None:
            if (order.status != 'created' or any(key in order.meta for key in (
                    'yookassa_test_receipt_v1', RUB_PRODUCTION_KEY,
                    'yookassa_test_full_refund_v1'))):
                raise ValueError('Cancellation conflicts with order evidence')
            # Keep the original binding and reservation. This marker is not a
            # receipt and does not permit a new payment or a production claim.
            order.meta = {**order.meta, CANCELLATION_KEY: receipt}
        elif full_refund is not None:
            # Keep the original receipt and payment ID for audit, but make the
            # order terminal. A stale successful readback cannot reopen it.
            order.meta = {**order.meta, 'yookassa_test_full_refund_v1': receipt}
            order.status = 'refunded'
        elif order.status == 'paid':
            if old != receipt:
                raise ValueError('Paid order lacks matching verified receipt')
        else:
            if old is not None:
                raise ValueError('Unexpected prior receipt')
            if RUB_PRODUCTION_KEY in order.meta:
                raise ValueError('Unexpected prior production marker')
            order.meta = {**order.meta, 'yookassa_test_receipt_v1': receipt,
                          RUB_PRODUCTION_KEY: 'unstarted'}
            order.status = 'paid'
        db.commit()
    except Exception:
        db.rollback()
        raise
    if cancellation is not None:
        raise cancellation  # Persist terminal evidence before reporting refusal.
    if full_refund is not None:
        raise full_refund  # Persist refund before reporting failed confirmation.
    return binding


CREATION_KEY = 'yookassa_test_creation_v1'
CREATION_RETRY_SECONDS = 23 * 60 * 60


CHECKOUT_CONFIRMATION_KEY = 'web_checkout_confirmation_v1'


def _checkout_confirmation(order, quote_digest, confirmed_quote_digest, confirmation_generation):
    """Evidence from the trusted, session-bound browser route; no family data."""
    if confirmed_quote_digest is None and confirmation_generation is None:
        if CHECKOUT_CONFIRMATION_KEY in order.meta:
            raise ValueError('Explicit checkout confirmation required')
        return None  # Existing caller, until the browser protocol is migrated.
    if (not isinstance(confirmed_quote_digest, str)
            or not DIGEST.fullmatch(confirmed_quote_digest)
            or confirmed_quote_digest != quote_digest
            or not isinstance(confirmation_generation, str)
            or not DIGEST.fullmatch(confirmation_generation)):
        raise ValueError('Checkout confirmation does not match prepared quote')
    return {'version': 1, 'order_id': order.id, 'owner_id': order.user_id,
            'quote_digest': quote_digest, 'session_generation': confirmation_generation}


CANCELLATION_HISTORY_KEY = 'yookassa_test_cancellation_history_v1'


def _archive_canceled_invoice(db, order, *, account_id, quote_digest, retry_payment_id):
    """Under the prepared-order lock, retire one verified canceled binding.

    This is storage only. The caller must atomically install a new reservation
    before commit, after explicit session-bound confirmation. No provider I/O.
    """
    if (not isinstance(retry_payment_id, str) or not PAYMENT_ID.fullmatch(retry_payment_id)
            or order.status != 'created' or order.provider_payment_id != retry_payment_id
            or any(key in order.meta for key in ('yookassa_test_receipt_v1',
                RUB_PRODUCTION_KEY, 'yookassa_test_full_refund_v1'))):
        raise ValueError('Canceled invoice requires reconciliation')
    binding = TestInvoiceBinding(retry_payment_id, account_id, order.id,
                                 Money.from_rubles(order.amount_rub).minor_units, quote_digest)
    expected = _record(binding)
    for key in ('yookassa_test_invoice_v1', CANCELLATION_KEY):
        record = order.meta.get(key)
        if (not isinstance(record, dict) or record != expected
                or any(type(record[k]) is not type(v) for k, v in expected.items())):
            raise ValueError('Canceled invoice requires reconciliation')
    old_creation = order.meta.get(CREATION_KEY)
    _require_creation_reservation(old_creation, old_creation, binding, already_bound=True)
    active = checkout_registry(db)
    if active is None:
        raise ValueError('Payment identity registry required for retry')
    conn, registry = active
    claim_payment_identity(conn, Order.__table__, registry, order_id=order.id,
                           provider=order.provider, payment_id=retry_payment_id)
    history = order.meta.get(CANCELLATION_HISTORY_KEY, [])
    if not isinstance(history, list):
        raise ValueError('Canceled invoice history requires reconciliation')
    seen_ids, seen_keys = {retry_payment_id}, {old_creation['idempotency_key']}
    for item in history:
        if not isinstance(item, dict) or not isinstance(item.get('invoice'), dict) or not isinstance(item.get('creation'), dict):
            raise ValueError('Canceled invoice history requires reconciliation')
        prior_id = item['invoice'].get('payment_id')
        prior_key = item['creation'].get('idempotency_key')
        if (not isinstance(prior_id, str) or not PAYMENT_ID.fullmatch(prior_id)
                or not isinstance(prior_key, str) or not re.fullmatch(r'[0-9a-f]{32}', prior_key)
                or prior_id in seen_ids or prior_key in seen_keys):
            raise ValueError('Canceled invoice history requires reconciliation')
        prior_binding = TestInvoiceBinding(prior_id, account_id, order.id,
                                            binding.amount_minor, quote_digest)
        prior_expected = _record(prior_binding)
        for prior in (item['invoice'], item.get('cancellation')):
            if (not isinstance(prior, dict) or prior != prior_expected
                    or any(type(prior[k]) is not type(v) for k, v in prior_expected.items())):
                raise ValueError('Canceled invoice history requires reconciliation')
        _require_creation_reservation(item['creation'], item['creation'], prior_binding, already_bound=True)
        owner = conn.execute(select(registry.c.order_id).where(
            registry.c.provider == order.provider, registry.c.payment_id == prior_id)).scalar_one_or_none()
        if owner != order.id:
            raise ValueError('Canceled invoice history requires reconciliation')
        seen_ids.add(prior_id)
        seen_keys.add(prior_key)
    meta = dict(order.meta)
    entry = {'invoice': meta.pop('yookassa_test_invoice_v1'),
             'cancellation': meta.pop(CANCELLATION_KEY),
             'creation': meta.pop(CREATION_KEY),
             'confirmation': meta.pop(CHECKOUT_CONFIRMATION_KEY, None)}
    meta[CANCELLATION_HISTORY_KEY] = [*history, entry]
    order.meta = meta
    order.provider_payment_id = None
    return seen_keys


def reserve_test_invoice_creation(db, *, order_id: int, owner_id: int,
                                  account_id: str, quote_digest: str,
                                  return_url: str, confirmed_quote_digest=None,
                                  confirmation_generation=None, require_active_session=None,
                                  retry_canceled_payment_id=None) -> dict:
    """Persist one creation request before provider I/O; no network or payment here."""
    if db.in_transaction():
        raise ValueError('Invoice creation requires a fresh session')
    if not isinstance(return_url, str) or not return_url.isascii() or any(ord(c) <= 32 for c in return_url):
        raise ValueError('Invalid trusted return URL')
    parsed = urlsplit(return_url)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or '\\' in return_url or len(return_url) > 1024):
        raise ValueError('Invalid trusted return URL')
    try:
        dialect = db.get_bind().dialect.name
        if dialect == 'sqlite':
            db.connection().exec_driver_sql('BEGIN IMMEDIATE')
        elif dialect != 'postgresql':
            raise ValueError('Unsupported invoice storage')
        order, money = _prepared_quote(db, order_id=order_id, owner_id=owner_id,
            account_id=account_id, quote_digest=quote_digest, lock=True)
        if retry_canceled_payment_id is None:
            if (order.status != 'created' or order.provider_payment_id is not None
                    or 'yookassa_test_invoice_v1' in order.meta
                    or 'yookassa_test_receipt_v1' in order.meta
                    or CANCELLATION_KEY in order.meta):
                raise ValueError('Order cannot receive an invoice creation attempt')
        elif require_active_session is None or confirmed_quote_digest is None or confirmation_generation is None:
            raise ValueError('Explicit session-bound confirmation required for retry')
        # Order first, then session; logout only locks the session. SQLite already
        # holds BEGIN IMMEDIATE. No session lock survives the reservation commit.
        if require_active_session is not None:
            require_active_session(db)
        confirmation = _checkout_confirmation(order, quote_digest,
            confirmed_quote_digest, confirmation_generation)
        # Every creation POST (including an unbound reservation replay) must
        # still refer to the selected, unchanged source. Leave existing payment
        # evidence intact; bound-invoice GET/readback does not use this path.
        from .story_lineage import saved_series, resolved_parent
        series = saved_series(order)
        if series is not None and series['mode'] == 'continue':
            owner = db.get(User, order.user_id)
            if owner is None:
                raise ValueError('Prepared order unavailable')
            resolved_parent(db, {'external_user_id': owner.external_id, 'channel': owner.channel},
                            order.child_id, series)
        retired_keys = set()
        if retry_canceled_payment_id is not None:
            retired_keys = _archive_canceled_invoice(db, order, account_id=account_id,
                quote_digest=quote_digest, retry_payment_id=retry_canceled_payment_id)
        now = int(time.time())
        amount = money.minor_units
        expected = {'version': 1, 'account_id': account_id, 'order_id': order_id,
            'amount_minor': amount, 'quote_digest': quote_digest,
            'request': {'amount': {'value': f'{amount // 100}.{amount % 100:02d}', 'currency': 'RUB'},
                'capture': True, 'confirmation': {'type': 'redirect', 'return_url': return_url},
                'metadata': {'order_id': str(order_id), 'prepared_input_sha256': quote_digest}}}
        if CREATION_KEY in order.meta:
            record = order.meta[CREATION_KEY]
            if not isinstance(record, dict):
                raise ValueError('Invoice creation requires reconciliation')
            key = record.get('idempotency_key')
            started = record.get('reserved_at')
            if (not isinstance(key, str) or not re.fullmatch(r'[0-9a-f]{32}', key)
                    or type(started) is not int or started <= 0
                    or not 0 <= now - started < CREATION_RETRY_SECONDS
                    or json.dumps(record, sort_keys=True, separators=(',', ':'), allow_nan=False)
                       != json.dumps({**expected, 'idempotency_key': key, 'reserved_at': started},
                                     sort_keys=True, separators=(',', ':'), allow_nan=False)
                    or type(record.get('version')) is not int
                    or type(record.get('order_id')) is not int
                    or type(record.get('amount_minor')) is not int):
                raise ValueError('Invoice creation requires reconciliation')
        else:
            key = uuid4().hex
            if key in retired_keys:
                raise ValueError('Invoice creation requires a new idempotency key')
            record = {**expected, 'idempotency_key': key, 'reserved_at': now}
            order.meta = {**order.meta, CREATION_KEY: record}
        if confirmation is not None:
            order.meta = {**order.meta, CHECKOUT_CONFIRMATION_KEY: confirmation}
        db.commit()
        return record
    except Exception:
        db.rollback()
        raise
