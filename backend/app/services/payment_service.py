import hashlib
import json

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from ..models import Child, Order, User
from ..money import Money
from .story_lineage import bind_series, story_source, prepare_choice
from .payment_id_registry import claim_and_mark_legacy_paid
from .payment_registry_checkout import checkout_registry


CLIP_SOURCE_CODES = frozenset(f"clip_0{i}{variant}" for i in range(1, 4) for variant in "ab")


def prepared_input_digest(meta, *, order_id, owner_id, child_id, tariff, amount_rub, provider):
    """Versioned canonical snapshot of a prepared web checkout.

    This is an integrity check for accidental changes, not authentication
    against a writer who can replace both the data and its digest.
    """
    payload = ["legendkids-prepared-input-v1", order_id, owner_id, child_id,
               tariff, amount_rub, provider, meta.get("money_v1"),
               meta.get("web_checkout_v1"), meta.get("questionnaire_v1"),
               meta.get("series_v1"), meta.get("attribution_v1")]
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False,
        separators=(",", ":"), allow_nan=False).encode()).hexdigest()


class ChildNotAvailable(ValueError):
    """The selected child is not available to the supplied account."""


def create_order(
    db: Session,
    external_user_id: str,
    channel: str,
    child_id: int,
    tariff: str,
    amount_rub: int,
    provider: str,
    *,
    story_mode: str | None = None,
    source_story_id: int | None = None,
    source_code: str | None = None,
    client_request_id: str | None = None,
    questionnaire: dict | None = None,
) -> Order:
    money = Money.from_rubles(amount_rub)
    # SQLite ignores SELECT FOR UPDATE. For an idempotent checkout on a fresh
    # session reserve the writer transaction before reading the existing order.
    # PostgreSQL keeps the buyer row lock below.
    if client_request_id and db.get_bind().dialect.name == 'sqlite':
        conn = db.connection()
        if conn.connection.driver_connection.in_transaction:
            raise ValueError('Idempotent checkout requires a fresh SQLite transaction')
        conn.exec_driver_sql('BEGIN IMMEDIATE')
    user = db.scalar(
        select(User).join(Child, Child.user_id == User.id).where(
            User.external_id == external_user_id,
            User.channel == channel,
            Child.id == child_id,
        ).with_for_update(of=User)
    )
    if user is None:
        raise ChildNotAvailable('Child not available')

    if story_mode not in (None, 'new', 'continue') or (story_mode == 'continue') != (source_story_id is not None):
        raise ValueError('Invalid story selection')
    if source_code is not None and source_code not in CLIP_SOURCE_CODES:
        raise ValueError('Invalid source code')
    if (story_mode is not None or source_code is not None) and not client_request_id:
        raise ValueError('A request identifier is required for explicit selection or attribution')
    if source_code is not None and story_mode is None:
        raise ValueError('Select a new story or a specific continuation')
    fingerprint_data = [child_id, tariff, amount_rub, provider, story_mode, source_story_id, source_code]
    if questionnaire is not None:
        if channel != "web" or provider != "link" or not client_request_id or story_mode is None:
            raise ValueError("Explicit web checkout required")
        fingerprint_data.append(questionnaire)
    fingerprint = hashlib.sha256(json.dumps(
        fingerprint_data, sort_keys=True,
        separators=(',', ':'),
    ).encode()).hexdigest()
    if client_request_id:
        previous = db.scalars(select(Order).where(
            Order.user_id == user.id,
            Order.meta['web_checkout_v1']['client_request_id'].as_string() == client_request_id,
        )).all()
        if previous:
            if len(previous) != 1 or previous[0].meta['web_checkout_v1']['request_sha256'] != fingerprint:
                raise ValueError('Checkout request cannot change after it is saved')
            if previous[0].status not in ('created', 'paid'):
                raise ValueError('Checkout request is no longer available')
            # A retry must not advertise a corrupted unpaid quote as valid.
            # Paid orders can have a separately finalized production snapshot.
            saved = previous[0]
            if questionnaire is not None and saved.status == 'created':
                expected = saved.meta.get('prepared_input_v1')
                actual = prepared_input_digest(saved.meta, order_id=saved.id,
                    owner_id=saved.user_id, child_id=saved.child_id, tariff=saved.tariff,
                    amount_rub=saved.amount_rub, provider=saved.provider)
                if expected != actual:
                    raise ValueError('Prepared checkout integrity mismatch')
            return saved
    source = None
    if story_mode == 'continue':
        if type(source_story_id) is not int or not 0 < source_story_id <= 2147483647:
            raise ValueError('Invalid source book')
        source = story_source(db, {'external_user_id': external_user_id, 'channel': channel,
                                   'child_id': child_id}, source_story_id, verify_pdf=True)
        if questionnaire is not None:
            # Prepared RUB web orders must use the same verified receipt gate
            # as the private browser library. Keep legacy non-web flows intact.
            from .web_test_invoice import require_verified_test_invoice
            if source.Order.provider != 'link' or source.Order.tariff != 'story':
                raise ValueError('Source book is unavailable for this child')
            require_verified_test_invoice(db, source.Order)

    snapshot = None
    if questionnaire is not None:
        child = db.get(Child, child_id)
        data = {**questionnaire, "external_user_id": external_user_id, "channel": channel,
                "child_id": child_id, "story_mode": story_mode, "source_story_id": source_story_id}
        if story_mode == "continue":
            data, _ = prepare_choice(db, data)
        else:
            data.update(child_name=child.name, age=child.age, gender=child.gender)
            # Inherit stable interests from the selected profile, never a
            # previous story or its one-off instructions. Explicit null clears.
            for key in ("favorite_animal", "favorite_color", "hobby", "favorite_place"):
                data.setdefault(key, getattr(child, key))
        # A saved profile or a historical book may predate input validation.
        # Reject unusable identity before accepting money, without rewriting it.
        if (type(data.get("age")) is not int or not 2 <= data["age"] <= 12
                or any(not isinstance(data.get(key), str) or not data[key].strip()
                       for key in ("child_name", "gender"))):
            raise ValueError("Invalid saved child profile")
        fields = ("child_name", "age", "gender", "style", "image_style", "purpose", "parent_note",
                  "favorite_animal", "favorite_color", "hobby", "favorite_place", "story_mode", "source_story_id")
        snapshot = {"version": 1, **{key: data.get(key) for key in fields},
                    "episode_number": None, "photo_enabled": tariff == "story_with_photo", "photo_consent": False}
    order = Order(
        user_id=user.id,
        child_id=child_id,
        tariff=tariff,
        amount_rub=amount_rub,
        provider=provider,
        status='created',
        meta={
            'money_v1': money.to_metadata(),
            'payment_url': f'https://pay.example/{provider}/{user.id}/{child_id}/{tariff}',
            'instructions': 'После оплаты вызовите /api/payments/confirm',
        },
    )
    if source_code is not None:
        order.meta = {**order.meta, 'attribution_v1': {'source_code': source_code}}
    if client_request_id:
        order.meta = {**order.meta, 'web_checkout_v1': {
            'client_request_id': client_request_id, 'request_sha256': fingerprint,
        }}
    if snapshot is not None:
        order.meta = {**order.meta, "questionnaire_v1": snapshot}
    db.add(order)
    db.flush()
    if story_mode is not None:
        bind_series(order, source, source.Story.episode_number + 1 if source else 1)
    if snapshot is not None:
        # Freeze the complete resolved input before the initial commit, not
        # at a later invoice request (which could see changed data).
        order.meta = {**order.meta, 'prepared_input_v1': prepared_input_digest(
            order.meta, order_id=order.id, owner_id=order.user_id,
            child_id=order.child_id, tariff=order.tariff,
            amount_rub=order.amount_rub, provider=order.provider)}
    db.commit()
    db.refresh(order)
    return order


def confirm_order(db: Session, order_id: int, provider_payment_id: str | None = None) -> Order:
    # Receipt identity is required even for the first confirmation. This is
    # input validation, not authentication of the payment provider.
    if (not isinstance(provider_payment_id, str) or not provider_payment_id
            or provider_payment_id != provider_payment_id.strip()
            or len(provider_payment_id) > 128
            or any(ord(char) < 32 or ord(char) == 127 for char in provider_payment_id)):
        raise ValueError('Invalid payment identifier')
    active = checkout_registry(db)
    if active is not None:
        conn, registry = active
        orders = Order.__table__
        provider = conn.execute(select(orders.c.provider).where(
            orders.c.id == order_id)).scalar_one_or_none()
        if provider is None:
            raise ValueError('Order not found')
        claim_and_mark_legacy_paid(conn, orders, registry, order_id=order_id,
                                   provider=provider, payment_id=provider_payment_id)
        db.commit()
        order = db.get(Order, order_id)
        db.refresh(order)
        return order
    # The predicate is part of the write: a cached Order or concurrent refund
    # must not allow a terminal state to be overwritten or release an already
    # bound payment identifier for reuse by another order.
    result = db.execute(update(Order).where(
        Order.id == order_id, Order.status.in_(('created', 'paid')),
        # A reserved test invoice must be finalized by provider readback, not legacy confirmation.
        Order.meta['yookassa_test_invoice_v1'].as_string().is_(None),
        Order.meta['yookassa_test_creation_v1'].as_string().is_(None),
        or_(Order.provider_payment_id.is_(None),
            Order.provider_payment_id == provider_payment_id),
    ).values(status='paid', provider_payment_id=provider_payment_id)
      .execution_options(synchronize_session=False))
    if result.rowcount != 1:
        if db.scalar(select(Order.id).where(Order.id == order_id)) is None:
            raise ValueError('Order not found')
        raise ValueError('Order is no longer available for confirmation')
    db.commit()
    order = db.get(Order, order_id)
    db.refresh(order)
    return order
