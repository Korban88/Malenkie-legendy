"""Regression tests for a locally recorded refund, not a payment provider refund.

The test deliberately changes a synthetic order's status in the isolated test DB.
No refund API, external payment, provider call or production entitlement policy
is implied. Preserve the current paid-order guards when implementing refunds.
"""
from unittest.mock import Mock

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.app.models import Order, Story
from backend.app.services import story_service, telegram_delivery, telegram_library
from backend.app.services.story_lineage import story_source
from backend.app.services.telegram_checkout import (
    accept_telegram_receipt, check_telegram_invoice, create_telegram_invoice,
)
from test_telegram_checkout import checkout_engine, checkout_postgres, payment, questionnaire
from test_delivery_reservation import paid


@pytest.mark.parametrize('fixture', ['checkout_engine', 'checkout_postgres'])
def test_recorded_refund_cannot_reopen_paid_order(request, fixture, monkeypatch):
    engine = request.getfixturevalue(fixture)
    text = Mock(side_effect=AssertionError('unexpected text provider call'))
    images = Mock(side_effect=AssertionError('unexpected image provider call'))
    monkeypatch.setattr(story_service, 'generate_story_payload', text)
    monkeypatch.setattr(story_service, 'generate_images', images)

    form = questionnaire(story_mode='new')
    with Session(engine) as db:
        invoice = create_telegram_invoice(db, form)
        assert check_telegram_invoice(db, payment(invoice))['ok']
        event = payment(invoice, telegram_payment_charge_id='synthetic-refunded-charge')
        receipt = accept_telegram_receipt(db, event)
        assert not receipt['replayed']
        next_invoice = create_telegram_invoice(db, questionnaire(
            story_mode='new', child_id=receipt['child_id'], client_request_id='b' * 32,
        ))
    # A fixture for a confirmed external refund; the refund transition itself
    # must be implemented and verified separately.
    with Session(engine) as db:
        db.get(Order, invoice['order_id']).status = 'refunded'
        db.commit()

    for attempt in (
        lambda db: create_telegram_invoice(db, form),
        lambda db: check_telegram_invoice(db, payment(invoice)),
        lambda db: accept_telegram_receipt(db, event),
        lambda db: accept_telegram_receipt(db, payment(
            next_invoice, telegram_payment_charge_id=event['telegram_payment_charge_id'])),
        lambda db: story_service.generate_story(db, receipt['generation_payload']),
        lambda db: story_service.generate_story(db, {
            k: v for k, v in receipt['generation_payload'].items() if k != 'order_id'
        }),
    ):
        with Session(engine) as db:
            with pytest.raises(ValueError):
                attempt(db)

    with Session(engine) as observer:
        original = observer.get(Order, invoice['order_id'])
        assert original.status == 'refunded'
        assert original.provider_payment_id == event['telegram_payment_charge_id']
        assert observer.get(Order, next_invoice['order_id']).status == 'created'
        assert observer.scalar(select(func.count()).select_from(Order)) == 2
        assert observer.scalar(select(func.count()).select_from(Story)) == 0
        assert check_telegram_invoice(observer, payment(next_invoice))['ok']
    text.assert_not_called()
    images.assert_not_called()


def test_recorded_refund_blocks_fresh_and_stale_delivery_candidates(paid):
    factory, args, sibling_id, path, _ = paid
    owner = args['external_user_id']
    story_id = args['story_id']
    with factory.begin() as db:
        order = db.get(Order, args['order_id'])
        order.meta = {**(order.meta or {}), 'telegram_auto_delivery_v1': 'enabled'}
        story = db.get(Story, story_id)
        story.story_text = 'Synthetic ending'
        db.delete(db.get(Story, sibling_id))
    original_pdf = path.read_bytes()
    before = telegram_delivery.pending_automatic_delivery_page(factory)['candidates']
    assert [row['story_id'] for row in before] == [story_id]
    digest = before[0]['pdf_sha256']
    with factory() as db:
        assert telegram_library.find_book(db, owner, story_id)['pdf_sha256'] == digest
        assert story_source(db, {'external_user_id': owner}, story_id, verify_pdf=True).Story.id == story_id
    with factory.begin() as db:
        db.get(Order, args['order_id']).status = 'refunded'
    assert telegram_delivery.pending_automatic_delivery_page(factory)['candidates'] == []
    assert telegram_delivery.reserve_ready_delivery(factory, **args) is None
    assert telegram_delivery.reserve_ready_delivery(
        factory, **args, expected_sha256=digest, recovery=True,
    ) is None
    with factory() as db:
        assert telegram_library.list_books(db, owner, None)['books'] == []
        assert telegram_library.find_book(db, owner, story_id) is None
        assert telegram_library.find_profile(db, owner, story_id) is None
        with pytest.raises(ValueError, match='Source book is unavailable'):
            story_source(db, {'external_user_id': owner}, story_id, verify_pdf=True)
        assert db.scalar(select(func.count()).select_from(telegram_delivery.DeliveryReservation)) == 0
        assert db.get(Order, args['order_id']).status == 'refunded'
        assert db.get(Story, story_id).status == 'ready'
    assert path.read_bytes() == original_pdf


@pytest.mark.parametrize('fixture', ['checkout_engine', 'checkout_postgres'])
@pytest.mark.parametrize('status', ['refunded', 'cancelled', 'failed'])
@pytest.mark.parametrize('cached', [False, True])
def test_legacy_confirmation_preserves_terminal_state(request, fixture, status, cached):
    from backend.app.services.payment_service import confirm_order

    engine = request.getfixturevalue(fixture)
    with Session(engine) as db:
        invoice = create_telegram_invoice(db, questionnaire(story_mode='new'))
        receipt = accept_telegram_receipt(db, payment(
            invoice, telegram_payment_charge_id='synthetic-terminal-charge'))
        order_id = receipt['order_id']

    with Session(engine) as delayed:
        if cached:
            # Hold a strong reference to an outdated identity-map instance.
            previous = delayed.get(Order, order_id)
            assert previous.status == 'paid'
        with Session(engine) as other:
            other.get(Order, order_id).status = status
            other.commit()
        with pytest.raises(ValueError, match='no longer available'):
            confirm_order(delayed, order_id, 'synthetic-delayed-confirmation')
        delayed.rollback()

    with Session(engine) as observer:
        order = observer.get(Order, order_id)
        assert order.status == status
        assert order.provider_payment_id == 'synthetic-terminal-charge'
        assert observer.scalar(select(func.count()).select_from(Story)) == 0
