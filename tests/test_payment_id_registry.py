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


def claim_and_bind(engine, orders, registry, order_id, payment_id, *, provider='link', rollback=False):
    from backend.app.services.payment_id_registry import claim_payment_identity
    with engine.connect() as conn:
        if conn.dialect.name == 'sqlite':
            conn.exec_driver_sql('BEGIN IMMEDIATE')
        else:
            conn.begin()
        try:
            created = claim_payment_identity(conn, orders, registry,
                order_id=order_id, provider=provider, payment_id=payment_id)
            if created:
                result = conn.execute(orders.update().where(
                    orders.c.id == order_id, orders.c.provider_payment_id.is_(None)
                ).values(provider_payment_id=payment_id))
                assert result.rowcount == 1
            if rollback:
                conn.rollback()
            else:
                conn.commit()
            return created
        except BaseException:
            conn.rollback()
            raise


def test_claim_new_and_current_replay(registry_setup):
    e, o, r, (a, b, c) = registry_setup
    run_backfill(e, o, r)
    assert claim_and_bind(e, o, r, b, 'new') is True
    assert claim_and_bind(e, o, r, b, 'new') is False
    assert identities(e, r) == {('link', 'a', a), ('link', 'new', b), ('stars', 'a', c)}


@pytest.mark.parametrize('same_owner', [True, False])
def test_claim_historical_id_rejected(registry_setup, same_owner):
    e, o, r, (a, b, c) = registry_setup
    run_backfill(e, o, r)
    # Simulate a future rotation only in the synthetic database.
    with e.begin() as conn:
        conn.execute(o.update().where(o.c.id == a).values(provider_payment_id=None))
    with pytest.raises(ValueError, match='already reserved'):
        claim_and_bind(e, o, r, a if same_owner else b, 'a')
    assert identities(e, r) == {('link', 'a', a), ('stars', 'a', c)}


def test_claim_rolls_back_with_order(registry_setup):
    e, o, r, (a, b, c) = registry_setup
    run_backfill(e, o, r)
    assert claim_and_bind(e, o, r, b, 'new', rollback=True) is True
    assert identities(e, r) == {('link', 'a', a), ('stars', 'a', c)}
    assert claim_and_bind(e, o, r, b, 'new') is True


@pytest.mark.parametrize('wrong_owner', [True, False])
def test_claim_current_registry_mismatch(registry_setup, wrong_owner):
    e, o, r, (a, b, _) = registry_setup
    if wrong_owner:
        with e.begin() as conn:
            conn.execute(r.insert().values(provider='link', payment_id='a', order_id=b))
    with pytest.raises(ValueError, match='registry mismatch'):
        claim_and_bind(e, o, r, a, 'a')


def test_claim_current_cannot_change(registry_setup):
    e, o, r, (a, _, c) = registry_setup
    run_backfill(e, o, r)
    with pytest.raises(ValueError, match='cannot change'):
        claim_and_bind(e, o, r, a, 'new')
    assert identities(e, r) == {('link', 'a', a), ('stars', 'a', c)}


def test_claim_provider_namespace(registry_setup):
    e, o, r, (a, b, c) = registry_setup
    run_backfill(e, o, r)
    with e.begin() as conn:
        conn.execute(o.update().where(o.c.id == c).values(provider_payment_id=None))
    assert claim_and_bind(e, o, r, b, 'different') is True
    assert claim_and_bind(e, o, r, c, 'different', provider='stars') is True
    assert identities(e, r) == {('link', 'a', a), ('stars', 'a', c),
                               ('link', 'different', b), ('stars', 'different', c)}
