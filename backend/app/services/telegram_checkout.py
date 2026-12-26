"""Persist a Telegram invoice before displaying it and a receipt before generation.

Only the authenticated bot may submit a successful-payment event. This module
does not call providers or Telegram, start generation, or provide a delivery
outbox. Existing Order metadata keeps this change free of schema migrations.
"""

import hashlib
import hmac
import json
import re
import uuid

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..models import Order, Story, User
from ..money import Money
from ..telegram_checkout_schemas import (
    TelegramCheckoutCheck,
    TelegramInvoiceCreate,
    TelegramReceiptCreate,
)
from .story_lineage import bind_series, legacy_source, prepare_choice, resolved_parent, saved_series
from .payment_id_registry import claim_payment_identity
from .payment_registry_checkout import checkout_registry
from .story_service import (
    PDF_PENDING_STATES,
    _paid_questionnaire,
    _serialize_paid_generation,
    bind_untracked_order,
    get_or_create_child,
    get_or_create_user,
    production_recovery_eligible,
)


_PAYLOAD = re.compile(r'^lk1:([1-9][0-9]{0,18}):([a-f0-9]{32})$')
_PRICES_XTR = {False: 150, True: 200}


def _metadata(order: Order) -> tuple[dict, dict, Money]:
    meta = order.meta or {}
    invoice = meta.get('telegram_invoice_v1')
    snapshot = meta.get('questionnaire_v1')
    money_data = meta.get('money_v1')
    if (not isinstance(invoice, dict) or invoice.get('version') != 1
            or not isinstance(snapshot, dict) or snapshot.get('version') != 1
            or not isinstance(money_data, dict) or money_data.get('version') != 1):
        raise ValueError('Invoice metadata is invalid')
    nonce = invoice.get('nonce')
    if not isinstance(nonce, str) or not re.fullmatch(r'[a-f0-9]{32}', nonce):
        raise ValueError('Invoice metadata is invalid')
    money = Money(money_data.get('currency'), money_data.get('minor_units'))
    if money.currency != 'XTR' or order.amount_rub != money.minor_units:
        raise ValueError('Invoice money is invalid')
    return invoice, snapshot, money


def _invoice_response(order: Order) -> dict:
    invoice, snapshot, money = _metadata(order)
    return {
        'order_id': order.id,
        'invoice_payload': f"lk1:{order.id}:{invoice['nonce']}",
        'currency': 'XTR',
        'total_amount': money.minor_units,
        'child_name': snapshot['child_name'],
        'photo_enabled': snapshot['photo_enabled'],
    }


def create_telegram_invoice(db: Session, payload: dict) -> dict:
    request = TelegramInvoiceCreate.model_validate(payload)
    data = request.model_dump(exclude={'source_code'})
    # Match generation's buyer lock so invoice creation and recovery cannot race
    # the creation of the same User or Child on PostgreSQL.
    _serialize_paid_generation(db, data)
    user = get_or_create_user(db, request.external_user_id, 'telegram')
    if user.channel != 'telegram':
        raise ValueError('Invoice owner is invalid')
    # Legacy nonces were hashed with every default and without story-selection
    # keys. Explicit continuations distinguish an omitted preference from a new choice.
    digest_data = (request.model_dump(exclude_unset=True) if request.story_mode else
                   request.model_dump(exclude={'story_mode', 'source_story_id', 'source_code'}))
    # Preserve pre-attribution invoice digests, including old explicit choices.
    if request.source_code is None:
        digest_data.pop('source_code', None)
    digest = hashlib.sha256(json.dumps(
        {key: value for key, value in digest_data.items() if key != 'client_request_id'},
        sort_keys=True, ensure_ascii=False, separators=(',', ':'),
    ).encode('utf-8')).hexdigest()
    if request.client_request_id:
        existing = db.scalar(select(Order).where(
            Order.user_id == user.id,
            Order.provider == 'telegram_stars',
            Order.meta['telegram_invoice_v1']['client_request_id'].as_string()
            == request.client_request_id,
        ).with_for_update())
        if existing is not None:
            invoice, _, _ = _metadata(existing)
            if not hmac.compare_digest(invoice.get('request_sha256', ''), digest):
                raise ValueError('Invoice request cannot change after it is saved')
            if existing.status not in ('created', 'paid'):
                raise ValueError('Invoice is no longer available')
            response = _invoice_response(existing)
            db.commit()
            return response

    choice_data = (request.model_dump(exclude_unset=True, exclude={'source_code'})
                   if request.story_mode else data)
    data, source = prepare_choice(db, choice_data)
    child = get_or_create_child(db, data, user.id)
    if not request.story_mode:
        # Old clients offered no book picker. Reject ambiguous histories while
        # the invoice is still unpaid. Explicit clients always bind below.
        legacy_source(db, data, child.id)
    money = Money('XTR', _PRICES_XTR[request.photo_enabled])
    order = Order(
        user_id=user.id,
        child_id=child.id,
        provider='telegram_stars',
        tariff='story_with_photo' if request.photo_enabled else 'story',
        amount_rub=money.minor_units,  # Compatibility: legacy column stores XTR.
        status='created',
        provider_payment_id=None,
        meta={
            'currency': 'XTR',
            'telegram_auto_delivery_v1': 'enabled',  # New invoices only; never backfill.
            'telegram_production_v1': 'unstarted',  # Only new invoices have a known pre-provider state.
            'money_v1': money.to_metadata(),
            'telegram_invoice_v1': {
                'version': 1,
                'nonce': uuid.uuid4().hex,
                'client_request_id': request.client_request_id,
                'request_sha256': digest,
                'photo_file_id': request.photo_file_id,
                'photo_consent': request.photo_consent,
            },
        },
    )
    if request.source_code is not None:
        order.meta = {**order.meta, 'attribution_v1': {'source_code': request.source_code}}
    db.add(order)
    db.flush()
    if request.story_mode:
        bind_series(order, source, source.Story.episode_number + 1 if source else 1)
    snapshot = _paid_questionnaire(order, child, data)
    snapshot['photo_consent'] = request.photo_consent
    order.meta = {**order.meta, 'questionnaire_v1': snapshot}
    response = _invoice_response(order)
    # Sending an invoice is only permitted after this commit succeeds.
    db.commit()
    return response


def _checked_invoice(db: Session, request: TelegramCheckoutCheck) -> Order:
    match = _PAYLOAD.fullmatch(request.invoice_payload)
    if match is None or int(match.group(1)) > 2_147_483_647:
        raise ValueError('Invoice or payment details do not match')
    order = db.scalar(select(Order).where(
        Order.id == int(match.group(1)),
        Order.provider == 'telegram_stars',
    ).with_for_update().execution_options(populate_existing=True))
    if order is None:
        raise ValueError('Invoice or payment details do not match')
    invoice, _, money = _metadata(order)
    owner = db.get(User, order.user_id)
    if (owner is None or owner.channel != 'telegram'
            or owner.external_id != request.external_user_id
            or not hmac.compare_digest(invoice['nonce'], match.group(2))
            or money.currency != request.currency
            or money.minor_units != request.total_amount):
        raise ValueError('Invoice or payment details do not match')
    return order


def check_telegram_invoice(db: Session, payload: dict) -> dict:
    request = TelegramCheckoutCheck.model_validate(payload)
    _serialize_paid_generation(db, {'external_user_id': request.external_user_id})
    order = _checked_invoice(db, request)
    if order.status != 'created' or order.provider_payment_id is not None:
        raise ValueError('Invoice is already paid or no longer available')
    owner = {'external_user_id': request.external_user_id, 'child_id': order.child_id}
    series = saved_series(order)
    if series is None:
        # Previous bot versions had no picker. Freeze their unambiguous choice
        # before Telegram authorizes a charge, including on pre-check retries.
        bind_untracked_order(db, order, owner)
    else:
        resolved_parent(db, owner, order.child_id, series)
    result = {'ok': True, 'order_id': order.id}
    db.commit()
    return result


def accept_telegram_receipt(db: Session, payload: dict) -> dict:
    request = TelegramReceiptCreate.model_validate(payload)
    data = request.model_dump()
    active = checkout_registry(db)
    # Charge lock also serializes attempts to bind one charge to two invoices,
    # including invoices of different buyers. The lock ordering matches generate.
    _serialize_paid_generation(db, data)
    order = _checked_invoice(db, request)
    charge = request.telegram_payment_charge_id
    if order.status not in ('created', 'paid'):
        raise ValueError('Invoice is no longer available')
    replayed = order.status == 'paid'
    if replayed:
        if order.provider_payment_id != charge:
            raise ValueError('Invoice is bound to a different payment')
    else:
        if order.provider_payment_id is not None:
            raise ValueError('Invoice payment state is invalid')
        other = db.scalar(select(Order.id).where(
            Order.provider == 'telegram_stars',
            Order.provider_payment_id == charge,
            Order.id != order.id,
        ))
        if other is not None:
            raise ValueError('Payment is bound to a different invoice')
    if active is not None:
        conn, registry = active
        try:
            with db.begin_nested():
                # Session savepoints are lazy; enlist the connection before Core DML.
                conn = db.connection()
                claim_payment_identity(conn, Order.__table__, registry, order_id=order.id,
                                       provider=order.provider, payment_id=charge)
                if not replayed:
                    order.provider_payment_id = charge
                    order.status = 'paid'
                    db.flush()
        except IntegrityError as exc:
            db.rollback()
            raise ValueError('Payment is bound to a different invoice') from exc
    elif not replayed:
        order.provider_payment_id = charge
        order.status = 'paid'

    invoice, snapshot, _ = _metadata(order)
    generation = {key: value for key, value in snapshot.items() if key != 'version'}
    generation.update({
        'external_user_id': request.external_user_id,
        'channel': 'telegram',
        'child_id': order.child_id,
        'order_id': order.id,
        'telegram_payment_charge_id': charge,
    })
    # Only the validated paid invoice may identify its ready story.
    # Recovery must not require the original photo or provider work.
    saved_story = db.execute(select(Story.id, Story.status).where(
        Story.order_id == order.id,
        Story.child_id == order.child_id,
        Story.status.in_(('ready', *PDF_PENDING_STATES)),
    )).one_or_none()
    if saved_story is not None and saved_story.status in PDF_PENDING_STATES:
        generation['resume_pdf_only'] = True
    response = {
        'order_id': order.id,
        'child_id': order.child_id,
        'status': 'paid',
        'ready_story_id': saved_story.id if saved_story is not None and saved_story.status == 'ready' else None,
        'replayed': replayed,
        'production_recovery_eligible': production_recovery_eligible(db, order, generation),
        'generation_payload': generation,
        'photo_file_id': invoice.get('photo_file_id'),
    }
    try:
        # Receipt commit precedes any provider request or success acknowledgement.
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ValueError('Payment is bound to a different invoice') from exc
    return response


def record_confirmed_telegram_refund(db: Session, payload: dict) -> dict:
    """Persist an already-confirmed full Stars refund; never initiate one.

    Internal service only. Its caller must independently verify a successful
    refund with Telegram before passing the original invoice/charge details.
    Do not expose this as an unverified client refund request. No external
    provider calls or file deletion occur here.
    """
    request = TelegramReceiptCreate.model_validate(payload)
    _serialize_paid_generation(db, request.model_dump())
    order = _checked_invoice(db, request)
    charge = request.telegram_payment_charge_id
    if order.provider_payment_id != charge or order.status not in ('paid', 'refunded'):
        raise ValueError('Refund does not match an eligible paid invoice')

    receipt = {'version': 1, 'currency': request.currency,
               'minor_units': request.total_amount,
               'telegram_payment_charge_id': charge}
    meta = dict(order.meta or {})
    previous = meta.get('telegram_refund_v1')
    replayed = order.status == 'refunded'
    if replayed:
        if previous != receipt:
            raise ValueError('Recorded refund is missing or does not match')
    else:
        if previous is not None:
            raise ValueError('Refund state is inconsistent')
        # PostgreSQL buyer/charge and row locks serialize this with generation
        # and payment receipt processing. The conditional write also prevents
        # an outdated order from overwriting a terminal status.
        result = db.execute(update(Order).where(
            Order.id == order.id, Order.provider == 'telegram_stars',
            Order.status == 'paid', Order.provider_payment_id == charge,
        ).values(status='refunded', meta={**meta, 'telegram_refund_v1': receipt})
          .execution_options(synchronize_session=False))
        if result.rowcount != 1:
            raise ValueError('Refund state changed; retry with a fresh transaction')
    response = {'order_id': order.id, 'status': 'refunded', 'replayed': replayed}
    db.commit()
    return response
