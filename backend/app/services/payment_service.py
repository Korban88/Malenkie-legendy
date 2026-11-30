import hashlib
import json

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ..models import Child, Order, User
from ..money import Money
from .story_lineage import bind_series, story_source


CLIP_SOURCE_CODES = frozenset(f"clip_0{i}{variant}" for i in range(1, 4) for variant in "ab")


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
    fingerprint = hashlib.sha256(json.dumps(
        [child_id, tariff, amount_rub, provider, story_mode, source_story_id, source_code],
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
            return previous[0]
    source = None
    if story_mode == 'continue':
        if type(source_story_id) is not int or not 0 < source_story_id <= 2147483647:
            raise ValueError('Invalid source book')
        source = story_source(db, {'external_user_id': external_user_id, 'channel': channel,
                                   'child_id': child_id}, source_story_id, verify_pdf=True)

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
    db.add(order)
    db.flush()
    if story_mode is not None:
        bind_series(order, source, source.Story.episode_number + 1 if source else 1)
    db.commit()
    db.refresh(order)
    return order


def confirm_order(db: Session, order_id: int, provider_payment_id: str | None = None) -> Order:
    # The predicate is part of the write: a cached Order or concurrent refund
    # must not allow a terminal state to be overwritten.
    result = db.execute(update(Order).where(
        Order.id == order_id, Order.status.in_(('created', 'paid')),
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
