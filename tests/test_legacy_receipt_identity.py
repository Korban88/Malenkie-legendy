"""Synthetic regression for immutable payment identifiers, not provider authentication."""

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.app.models import Child, Order, User
from backend.app.services.payment_service import confirm_order
from test_telegram_checkout import checkout_engine, checkout_postgres


@pytest.fixture(params=['checkout_engine', 'checkout_postgres'])
def receipt_identity_db(request):
    engine = request.getfixturevalue(request.param)
    with Session(engine) as db:
        ids = []
        for i in (1, 2):
            user = User(external_id=f'synthetic-receipt-parent-{i}', channel='web')
            db.add(user)
            db.flush()
            child = Child(user_id=user.id, name='Synthetic', age=6)
            db.add(child)
            db.flush()
            order = Order(user_id=user.id, child_id=child.id, provider='link',
                          tariff='story', amount_rub=350, status='created',
                          meta={'synthetic': True})
            db.add(order)
            db.flush()
            ids.append(order.id)
        db.commit()
    return engine, ids


@pytest.mark.parametrize('provider', ['link', 'telegram_stars'])
@pytest.mark.parametrize('replacement', [None, '', 'other-charge'])
def test_bound_receipt_not_replaced(receipt_identity_db, provider, replacement):
    engine, (first, _) = receipt_identity_db
    with Session(engine) as db:
        db.get(Order, first).provider = provider
        db.commit()
        confirm_order(db, first, 'original-charge')
    with Session(engine) as db:
        with pytest.raises(ValueError):
            confirm_order(db, first, replacement)
        db.rollback()
    with Session(engine) as db:
        order = db.get(Order, first)
        assert (order.status, order.provider_payment_id, order.meta) == (
            'paid', 'original-charge', {'synthetic': True})


@pytest.mark.parametrize('status', ['created', 'paid', 'refunded', 'cancelled', 'failed'])
def test_cached_confirmation_cannot_replace_receipt(receipt_identity_db, status):
    engine, (first, _) = receipt_identity_db
    with Session(engine) as db:
        stale = db.get(Order, first)
        assert stale.provider_payment_id is None
        with Session(engine) as other:
            row = other.get(Order, first)
            row.status = status
            row.provider_payment_id = 'original-charge'
            other.commit()
        with pytest.raises(ValueError):
            confirm_order(db, first, 'different-charge')
        db.rollback()
    with Session(engine) as db:
        row = db.get(Order, first)
        assert (row.status, row.provider_payment_id) == (status, 'original-charge')


def test_same_receipt_replay_and_cross_family_uniqueness(receipt_identity_db):
    engine, (first, second) = receipt_identity_db
    with Session(engine) as db:
        assert confirm_order(db, first, 'original-charge').status == 'paid'
    with Session(engine) as db:
        assert confirm_order(db, first, 'original-charge').provider_payment_id == 'original-charge'
    with Session(engine) as db:
        with pytest.raises(IntegrityError):
            confirm_order(db, second, 'original-charge')
        db.rollback()
    with Session(engine) as db:
        assert db.get(Order, second).status == 'created'
        assert db.get(Order, first).provider_payment_id == 'original-charge'


@pytest.mark.parametrize('provider', ['link', 'telegram_stars'])
@pytest.mark.parametrize('status', ['created', 'paid'])
@pytest.mark.parametrize('charge', [None, '', '  ', ' x', 'x ', 'x\x00', 'x'*129, 123, True])
def test_invalid_initial_identifier_no_mutation(receipt_identity_db, provider, status, charge):
    engine, (first, _) = receipt_identity_db
    with Session(engine) as db:
        row = db.get(Order, first)
        row.provider = provider
        row.status = status
        db.commit()
    with Session(engine) as db:
        with pytest.raises(ValueError):
            confirm_order(db, first, charge)
        db.rollback()
    with Session(engine) as db:
        row = db.get(Order, first)
        assert (row.status, row.provider_payment_id, row.meta) == (
            status, None, {'synthetic': True})


@pytest.mark.parametrize('provider', ['link', 'telegram_stars'])
@pytest.mark.parametrize('charge', ['x', 'x'*128])
def test_valid_initial_identifier_and_repeat(receipt_identity_db, provider, charge):
    engine, (first, _) = receipt_identity_db
    with Session(engine) as db:
        db.get(Order, first).provider = provider
        db.commit()
    for _ in range(2):
        with Session(engine) as db:
            row = confirm_order(db, first, charge)
            assert (row.status, row.provider_payment_id) == ('paid', charge)
