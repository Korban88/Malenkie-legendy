"""Read-only candidate discovery for a dedicated synthetic checkout database.

Results are not authorization to generate. The dispatcher must recheck the
owner, durable receipt, refund and atomic generation claim in a fresh session.
No startup registration, provider calls, or order mutation occur here.
"""
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Child, Order, Story, User


def find_unstarted_web_candidates(db: Session, *, after_order_id: int, limit: int) -> list[tuple[int, int]]:
    if type(after_order_id) is not int or after_order_id < 0 or type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('Invalid recovery page')
    if db.in_transaction():
        raise ValueError('Recovery discovery requires a fresh session')
    try:
        rows = db.execute(select(Order.id, Order.user_id).join(
            User, Order.user_id == User.id).join(Child, Order.child_id == Child.id).where(
            Order.id > after_order_id, Child.user_id == Order.user_id,
            User.channel == 'web', User.external_id.startswith('web:'),
            Order.provider == 'link', Order.tariff == 'story', Order.status == 'paid',
            Order.provider_payment_id.is_not(None), Order.provider_payment_id != '',
            Order.meta['rub_production_v1'].as_string() == 'unstarted',
            Order.meta['yookassa_test_invoice_v1'].as_string().is_not(None),
            Order.meta['yookassa_test_receipt_v1'].as_string().is_not(None),
            Order.meta['yookassa_test_full_refund_v1'].as_string().is_(None),
            ~select(Story.id).where(Story.order_id == Order.id).exists(),
        ).order_by(Order.id).limit(limit)).all()
        return [(order_id, owner_id) for order_id, owner_id in rows]
    finally:
        db.rollback()


def find_unstaged_started_web_orders(db: Session, *, after_order_id: int, limit: int) -> list[int]:
    """List paid web claims without a visible Story for private reconciliation.

    This is not a list of failed or stale attempts: a worker may still be
    active. Missing, malformed or contradictory receipt metadata is retained
    for investigation, not accepted as payment evidence. Only order IDs are
    returned; this read must never authorize generation, refund or delivery.
    """
    if type(after_order_id) is not int or after_order_id < 0 or type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('Invalid reconciliation page')
    if db.in_transaction():
        raise ValueError('Reconciliation discovery requires a fresh session')
    try:
        return list(db.scalars(select(Order.id).join(
            User, Order.user_id == User.id).join(Child, Order.child_id == Child.id).where(
            Order.id > after_order_id, Child.user_id == Order.user_id,
            User.channel == 'web', User.external_id.startswith('web:'),
            Order.provider == 'link', Order.tariff == 'story', Order.status == 'paid',
            Order.meta['rub_production_v1'].as_string() == 'started',
            ~select(Story.id).where(Story.order_id == Order.id).exists(),
        ).order_by(Order.id).limit(limit)).all())
    finally:
        db.rollback()


def find_failed_started_web_orders(db: Session, *, after_order_id: int, limit: int) -> list[int]:
    """List paid web claims with a matching failed Story for private reconciliation.

    A failed Story is not proof of provider failure or permission to retry.
    Contradictory or missing receipt metadata remains visible for investigation.
    Never mutate orders, dispatch production, refund or deliver from this read.
    """
    if type(after_order_id) is not int or after_order_id < 0 or type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('Invalid reconciliation page')
    if db.in_transaction():
        raise ValueError('Reconciliation discovery requires a fresh session')
    try:
        return list(db.scalars(select(Order.id).join(
            User, Order.user_id == User.id).join(Child, Order.child_id == Child.id).where(
            Order.id > after_order_id, Child.user_id == Order.user_id,
            User.channel == 'web', User.external_id.startswith('web:'),
            Order.provider == 'link', Order.tariff == 'story', Order.status == 'paid',
            Order.meta['rub_production_v1'].as_string() == 'started',
            select(Story.id).where(Story.order_id == Order.id,
                Story.child_id == Order.child_id, Story.status == 'failed').exists(),
        ).order_by(Order.id).limit(limit)).all())
    finally:
        db.rollback()


def find_ambiguous_started_web_orders(db: Session, *, after_order_id: int, limit: int) -> list[int]:
    """List ambiguous paid web claims for private reconciliation only.

    Multiple stories, inconsistent child links, or queued/generating stories
    require investigation. An active worker may still be running. This list
    may overlap other diagnostic lists; it is never permission to retry,
    refund, deliver, or otherwise mutate an order.
    """
    from sqlalchemy import func, or_

    if type(after_order_id) is not int or after_order_id < 0 or type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('Invalid reconciliation page')
    if db.in_transaction():
        raise ValueError('Reconciliation discovery requires a fresh session')
    try:
        story_count = select(func.count(Story.id)).where(
            Story.order_id == Order.id).correlate(Order).scalar_subquery()
        inconsistent_story = select(Story.id).where(
            Story.order_id == Order.id,
            or_(Story.child_id != Order.child_id, Story.child_id.is_(None)),
        ).exists()
        unfinished_story = select(Story.id).where(
            Story.order_id == Order.id, Story.status.in_(('queued', 'generating')),
        ).exists()
        return list(db.scalars(select(Order.id).join(
            User, Order.user_id == User.id).outerjoin(Child, Order.child_id == Child.id).where(
            Order.id > after_order_id,
            User.channel == 'web', User.external_id.startswith('web:'),
            Order.provider == 'link', Order.tariff == 'story', Order.status == 'paid',
            Order.meta['rub_production_v1'].as_string() == 'started',
            or_(Child.id.is_(None), Child.user_id != Order.user_id,
                inconsistent_story, story_count > 1, unfinished_story),
        ).order_by(Order.id).limit(limit)).all())
    finally:
        db.rollback()
