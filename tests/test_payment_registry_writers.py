"""Exercise the actual four payment writers on an explicitly migrated test DB."""
import pytest
from sqlalchemy import func, inspect, select, update
from sqlalchemy.orm import Session

from backend.app.config import get_settings
from backend.app.models import Order
from backend.app.services import story_service
from backend.app.services.payment_identity_migration import initialize_payment_identity_registry
from backend.app.services.payment_registry_checkout import (
    _registry_table, checkout_registry, require_migrated_registry,
)
from backend.app.services.payment_service import confirm_order
from backend.app.services.telegram_checkout import accept_telegram_receipt, create_telegram_invoice
from backend.app.services.web_test_invoice import bind_test_invoice
from test_telegram_checkout import checkout_engine, checkout_postgres, payment, questionnaire
from test_web_test_invoice import prepared


def activate(engine, monkeypatch):
    initialize_payment_identity_registry(engine)
    require_migrated_registry(engine)
    monkeypatch.setattr(get_settings(), 'payment_identity_registry_required', True)


def rows(engine):
    with engine.connect() as conn:
        return set(conn.execute(select(_registry_table())).all())


def synthetic_clear_current(engine, order_id):
    # Simulate future rotation only in an isolated test. Production has no such path.
    with engine.begin() as conn:
        conn.execute(update(Order).where(Order.id == order_id).values(provider_payment_id=None))


def test_activation_refuses_missing_and_incomplete_migration(prepared, monkeypatch):
    engine, (first, _) = prepared
    with pytest.raises(ValueError, match='migration required'):
        require_migrated_registry(engine)
    with Session(engine) as db:
        assert checkout_registry(db) is None
        assert not db.in_transaction()
        confirm_order(db, first['order_id'], first['payment_id'])
    monkeypatch.setattr(get_settings(), 'payment_identity_registry_required', True)
    with Session(engine) as db, pytest.raises(ValueError, match='migration required'):
        confirm_order(db, first['order_id'], first['payment_id'])
    assert not inspect(engine).has_table('payment_identity_registry')
    _registry_table().create(engine)
    with pytest.raises(ValueError, match='backfill incomplete'):
        require_migrated_registry(engine)
    _registry_table().drop(engine)
    initialize_payment_identity_registry(engine)
    require_migrated_registry(engine)
    assert rows(engine) == {('link', first['payment_id'], first['order_id'])}


def test_migrated_web_binding_and_replay(prepared, monkeypatch):
    engine, (first, second) = prepared
    activate(engine, monkeypatch)
    with Session(engine) as db:
        saved = bind_test_invoice(db, **first)
    with Session(engine) as db:
        assert bind_test_invoice(db, **first) == saved
    assert rows(engine) == {('link', first['payment_id'], first['order_id'])}
    synthetic_clear_current(engine, first['order_id'])
    with Session(engine) as db, pytest.raises(ValueError, match='already reserved'):
        confirm_order(db, second['order_id'], first['payment_id'])
    with Session(engine) as db:
        other = db.get(Order, second['order_id'])
        assert other.status == 'created' and other.provider_payment_id is None
    assert rows(engine) == {('link', first['payment_id'], first['order_id'])}


def test_migrated_legacy_confirmation_and_web_cross_writer(prepared, monkeypatch):
    engine, (first, second) = prepared
    activate(engine, monkeypatch)
    for _ in range(2):
        with Session(engine) as db:
            assert confirm_order(db, first['order_id'], first['payment_id']).status == 'paid'
    synthetic_clear_current(engine, first['order_id'])
    with Session(engine) as db, pytest.raises(ValueError, match='already reserved'):
        bind_test_invoice(db, **second)
    with Session(engine) as db:
        other = db.get(Order, second['order_id'])
        assert other.status == 'created' and other.provider_payment_id is None
    assert rows(engine) == {('link', first['payment_id'], first['order_id'])}


@pytest.fixture(params=['checkout_engine', 'checkout_postgres'])
def migrated(request, monkeypatch):
    engine = request.getfixturevalue(request.param)
    activate(engine, monkeypatch)
    return engine


def test_migrated_telegram_receipt_replay_and_historical_conflict(migrated):
    engine = migrated
    with Session(engine) as db:
        first = create_telegram_invoice(db, questionnaire())
        second = create_telegram_invoice(db, questionnaire(client_request_id='b' * 32))
    event = payment(first, telegram_payment_charge_id='synthetic-receipt')
    with Session(engine) as db:
        assert not accept_telegram_receipt(db, event)['replayed']
    with Session(engine) as db:
        assert accept_telegram_receipt(db, event)['replayed']
    synthetic_clear_current(engine, first['order_id'])
    with Session(engine) as db:
        with pytest.raises(ValueError, match='already reserved'):
            accept_telegram_receipt(db, payment(second, telegram_payment_charge_id='synthetic-receipt'))
        db.commit()  # A caught error cannot persist a partial claim or receipt.
    with Session(engine) as db:
        other = db.get(Order, second['order_id'])
        assert other.status == 'created' and other.provider_payment_id is None
    assert rows(engine) == {('telegram_stars', 'synthetic-receipt', first['order_id'])}


class StopBeforeProvider(Exception):
    pass


def test_migrated_legacy_generation_claim_and_conflict(migrated, monkeypatch):
    engine = migrated
    checkpoint = story_service._checkpoint_paid_order

    def stop_after_receipt(db, payload, order_id, user_id, child_id):
        checkpoint(db, payload, order_id, user_id, child_id)
        raise StopBeforeProvider()

    monkeypatch.setattr(story_service, '_checkpoint_paid_order', stop_after_receipt)
    payload = questionnaire(channel='telegram', telegram_payment_charge_id='synthetic-legacy')
    with Session(engine) as db, pytest.raises(StopBeforeProvider):
        story_service.generate_story(db, payload)
    with Session(engine) as db:
        first = db.scalar(select(Order))
        first_id = first.id
        assert first.status == 'paid' and first.provider_payment_id == 'synthetic-legacy'
    assert rows(engine) == {('telegram_stars', 'synthetic-legacy', first_id)}
    synthetic_clear_current(engine, first_id)
    with Session(engine) as db:
        with pytest.raises(ValueError, match='already reserved'):
            story_service.generate_story(db, {**payload, 'external_user_id': 'synthetic-other-parent'})
        db.commit()
    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(Order)) == 1
    assert rows(engine) == {('telegram_stars', 'synthetic-legacy', first_id)}


def test_migrated_telegram_claim_rollback_before_orm_flush(migrated, monkeypatch):
    from backend.app.services import telegram_checkout

    engine = migrated
    with Session(engine) as db:
        invoice = create_telegram_invoice(db, questionnaire())
    claim = telegram_checkout.claim_payment_identity

    def fail_after_claim(*args, **kwargs):
        claim(*args, **kwargs)
        raise ValueError('synthetic interruption after claim')

    monkeypatch.setattr(telegram_checkout, 'claim_payment_identity', fail_after_claim)
    with Session(engine) as db:
        with pytest.raises(ValueError, match='synthetic interruption after claim'):
            accept_telegram_receipt(db, payment(invoice, telegram_payment_charge_id='synthetic-interrupted'))
        # Even if the caller commits after catching the exception, the savepoint
        # must have covered Core DML before the first ORM flush.
        db.commit()
    with Session(engine) as db:
        order = db.get(Order, invoice['order_id'])
        assert order.status == 'created' and order.provider_payment_id is None
    assert rows(engine) == set()
