"""Isolated atomic claim and conditional legacy confirmation storage tests."""
import pytest
from sqlalchemy import select

from backend.app.services.payment_id_registry import claim_and_mark_legacy_paid
from test_payment_id_registry import registry_setup, run_backfill, identities
from test_telegram_checkout import checkout_engine, checkout_postgres


def begin(conn):
    if conn.dialect.name == 'sqlite':
        conn.exec_driver_sql('BEGIN IMMEDIATE')
    else:
        conn.begin()


def apply(conn, orders, registry, order_id, payment_id='new', provider='link'):
    claim_and_mark_legacy_paid(conn, orders, registry, order_id=order_id,
                               provider=provider, payment_id=payment_id)


def check(engine, orders, registry, order_id, status, payment_id, expected):
    with engine.connect() as conn:
        assert conn.execute(select(orders.c.status, orders.c.provider_payment_id)
                            .where(orders.c.id == order_id)).one() == (status, payment_id)
    assert identities(engine, registry) == expected


def test_atomic_success_and_replay(registry_setup):
    e, o, r, (a, b, c) = registry_setup
    run_backfill(e, o, r)
    for _ in range(2):
        with e.connect() as conn:
            begin(conn)
            apply(conn, o, r, b)
            conn.commit()
    check(e, o, r, b, 'paid', 'new', {('link', 'a', a), ('stars', 'a', c), ('link', 'new', b)})


@pytest.mark.parametrize('status,meta', [
    ('refunded', {}), ('cancelled', {}),
    ('created', {'yookassa_test_invoice_v1': {'id': 'other'}}),
    ('created', {'yookassa_test_creation_v1': {'id': 'other'}}),
])
def test_atomic_rejected_state_can_commit_other_work(registry_setup, status, meta):
    e, o, r, (a, b, c) = registry_setup
    run_backfill(e, o, r)
    with e.connect() as conn:
        begin(conn)
        conn.execute(o.update().where(o.c.id == b).values(status=status, metadata=meta))
        with pytest.raises(ValueError, match='no longer available'):
            apply(conn, o, r, b)
        conn.commit()
    check(e, o, r, b, status, None, {('link', 'a', a), ('stars', 'a', c)})


def test_atomic_outer_rollback(registry_setup):
    e, o, r, (a, b, c) = registry_setup
    run_backfill(e, o, r)
    with e.connect() as conn:
        begin(conn)
        apply(conn, o, r, b)
        conn.rollback()
    check(e, o, r, b, 'created', None, {('link', 'a', a), ('stars', 'a', c)})


def test_atomic_historical_conflict(registry_setup):
    e, o, r, (a, b, c) = registry_setup
    run_backfill(e, o, r)
    with e.connect() as conn:
        begin(conn)
        conn.execute(o.update().where(o.c.id == a).values(provider_payment_id=None))
        with pytest.raises(ValueError, match='already reserved'):
            apply(conn, o, r, b, payment_id='a')
        conn.commit()
    check(e, o, r, b, 'created', None, {('link', 'a', a), ('stars', 'a', c)})


def test_atomic_wrong_provider(registry_setup):
    e, o, r, (a, b, c) = registry_setup
    run_backfill(e, o, r)
    with e.connect() as conn:
        begin(conn)
        with pytest.raises(ValueError, match='Order unavailable'):
            apply(conn, o, r, b, provider='other')
        conn.commit()
    check(e, o, r, b, 'created', None, {('link', 'a', a), ('stars', 'a', c)})


def test_atomic_sqlite_logical_transaction_not_enough(checkout_engine):
    # The helper rejects a SQLAlchemy logical transaction before any reads.
    from sqlalchemy import MetaData, Table
    from backend.app.services.payment_id_registry import registry_table
    o = Table('orders', MetaData(), autoload_with=checkout_engine)
    r = registry_table(o)
    r.create(checkout_engine)
    with checkout_engine.begin() as conn:
        with pytest.raises(ValueError, match='active SQLite transaction'):
            apply(conn, o, r, 1)
    assert identities(checkout_engine, r) == set()
