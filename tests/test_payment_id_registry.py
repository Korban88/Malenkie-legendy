"""Synthetic backfill of payment identities, with no checkout or provider calls."""
import pytest
from sqlalchemy import MetaData, Table, select
from sqlalchemy.orm import Session

from backend.app.models import Child, Order, User
from backend.app.services.payment_id_registry import registry_table, backfill_payment_identities
from test_telegram_checkout import checkout_engine, checkout_postgres


@pytest.fixture(params=['checkout_engine', 'checkout_postgres'])
def registry_setup(request):
    engine = request.getfixturevalue(request.param)
    with Session(engine) as db:
        owner = User(external_id='synthetic-registry-owner', channel='web')
        db.add(owner)
        db.flush()
        child = Child(user_id=owner.id, name='Synthetic', age=7)
        db.add(child)
        db.flush()
        ids = []
        for provider, payment_id in [('link', 'a'), ('link', None), ('stars', 'a')]:
            order = Order(user_id=owner.id, child_id=child.id, provider=provider,
                          tariff='story', amount_rub=350, provider_payment_id=payment_id,
                          status='created', meta={})
            db.add(order)
            db.flush()
            ids.append(order.id)
        db.commit()
    # Reflect the real table in separate metadata, without altering global Base.
    orders = Table('orders', MetaData(), autoload_with=engine)
    registry = registry_table(orders)
    registry.create(engine)
    return engine, orders, registry, ids


def run_backfill(engine, orders, registry, *, rollback=False):
    with engine.connect() as conn:
        if conn.dialect.name == 'sqlite':
            conn.exec_driver_sql('BEGIN IMMEDIATE')
        try:
            backfill_payment_identities(conn, orders, registry)
            if rollback:
                conn.rollback()
            else:
                conn.commit()
        except BaseException:
            conn.rollback()
            raise


def identities(engine, registry):
    with engine.connect() as conn:
        return set(conn.execute(select(registry)).all())


def test_backfill_and_repeat(registry_setup):
    e, o, r, (a, _, c) = registry_setup
    run_backfill(e, o, r)
    run_backfill(e, o, r)
    assert identities(e, r) == {('link', 'a', a), ('stars', 'a', c)}


def test_history_survives(registry_setup):
    e, o, r, (a, _, c) = registry_setup
    run_backfill(e, o, r)
    with e.begin() as conn:
        conn.execute(o.update().where(o.c.id == a).values(provider_payment_id='b'))
    run_backfill(e, o, r)
    assert identities(e, r) == {('link', 'a', a), ('link', 'b', a), ('stars', 'a', c)}


def test_conflict_rolls_back_whole_batch(registry_setup):
    e, o, r, (a, b, _) = registry_setup
    with e.begin() as conn:
        conn.execute(r.insert().values(provider='link', payment_id='a', order_id=b))
    with pytest.raises(ValueError, match='ownership conflict'):
        run_backfill(e, o, r)
    assert identities(e, r) == {('link', 'a', b)}
    with e.connect() as conn:
        assert conn.execute(select(o.c.provider_payment_id).where(o.c.id == a)).scalar_one() == 'a'


def test_backfill_does_not_commit_caller_transaction(registry_setup):
    e, o, r, _ = registry_setup
    run_backfill(e, o, r, rollback=True)
    assert identities(e, r) == set()
