"""Offline migration checks on isolated databases only."""
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import MetaData, Table, create_engine, inspect, select
from sqlalchemy.orm import Session

from backend.app.models import Child, Order, User
from backend.app.services.payment_id_registry import registry_table
from backend.app.services.payment_identity_migration import initialize_payment_identity_registry as migrate
from test_telegram_checkout import checkout_engine, checkout_postgres


@pytest.fixture(params=['checkout_engine', 'checkout_postgres'])
def migration_setup(request):
    engine = request.getfixturevalue(request.param)
    with Session(engine) as db:
        user = User(external_id='synthetic-migration', channel='web')
        db.add(user)
        db.flush()
        child = Child(user_id=user.id, name='Synthetic', age=7)
        db.add(child)
        db.flush()
        ids = []
        for provider, identity in [('link', 'old'), ('link', None), ('telegram_stars', 'old')]:
            order = Order(user_id=user.id, child_id=child.id, provider=provider,
                          tariff='story', amount_rub=350, provider_payment_id=identity,
                          status='created', meta={})
            db.add(order)
            db.flush()
            ids.append(order.id)
        db.commit()
    orders = Table('orders', MetaData(), autoload_with=engine)
    return engine, orders, ids


def identities(engine, registry):
    with engine.connect() as conn:
        return set(conn.execute(select(registry)).all())


def test_migration_creates_and_repeats_without_order_changes(migration_setup):
    e, o, (a, _, c) = migration_setup
    with e.connect() as conn:
        before = conn.execute(select(o).order_by(o.c.id)).all()
    assert not inspect(e).has_table('payment_identity_registry')
    migrate(e)
    migrate(e)
    r = Table('payment_identity_registry', MetaData(), autoload_with=e)
    assert identities(e, r) == {('link', 'old', a), ('telegram_stars', 'old', c)}
    with e.connect() as conn:
        assert conn.execute(select(o).order_by(o.c.id)).all() == before


def test_migration_preserves_historical_identity(migration_setup):
    e, o, (a, _, c) = migration_setup
    migrate(e)
    with e.begin() as conn:
        conn.execute(o.update().where(o.c.id == a).values(provider_payment_id='new'))
    migrate(e)
    r = Table('payment_identity_registry', MetaData(), autoload_with=e)
    assert identities(e, r) == {('link', 'old', a), ('link', 'new', a), ('telegram_stars', 'old', c)}


def test_migration_conflict_rolls_back_other_inserts(migration_setup):
    e, o, (a, b, _) = migration_setup
    r = registry_table(o)
    r.create(e)
    with e.begin() as conn:
        conn.execute(r.insert().values(provider='link', payment_id='old', order_id=b))
    with pytest.raises(ValueError, match='ownership conflict'):
        migrate(e)
    assert identities(e, r) == {('link', 'old', b)}
    with e.connect() as conn:
        assert conn.execute(select(o.c.provider_payment_id).where(o.c.id == a)).scalar_one() == 'old'


def test_migration_rejects_malformed_existing_table(migration_setup):
    e, _, _ = migration_setup
    with e.begin() as conn:
        conn.exec_driver_sql('CREATE TABLE payment_identity_registry(provider TEXT, payment_id TEXT, order_id INTEGER)')
    with pytest.raises(ValueError, match='Unexpected payment identity registry schema'):
        migrate(e)


def test_concurrent_migration_initializes_once(migration_setup):
    e, _, (a, _, c) = migration_setup
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(migrate, [e, e]))
    r = Table('payment_identity_registry', MetaData(), autoload_with=e)
    assert identities(e, r) == {('link', 'old', a), ('telegram_stars', 'old', c)}


def test_sqlite_fresh_ddl_rolls_back_on_legacy_conflict(tmp_path):
    e = create_engine('sqlite:///' + (tmp_path / 'old-schema.db').as_posix())
    try:
        # A synthetic legacy schema without the later uniqueness constraint.
        with e.begin() as conn:
            conn.exec_driver_sql('CREATE TABLE orders (id INTEGER PRIMARY KEY, provider VARCHAR(64) NOT NULL, provider_payment_id VARCHAR(128))')
            conn.exec_driver_sql("INSERT INTO orders VALUES (1,'link','old'),(2,'link','old')")
        with pytest.raises(ValueError, match='ownership conflict'):
            migrate(e)
        assert not inspect(e).has_table('payment_identity_registry')
        with e.connect() as conn:
            assert conn.exec_driver_sql('SELECT count(*) FROM orders').scalar_one() == 2
    finally:
        e.dispose()


@pytest.mark.parametrize(('provider_type', 'payment_type', 'order_type', 'actions'), [
    ('VARCHAR(64)', 'VARCHAR(128)', 'INTEGER', 'ON DELETE CASCADE'),
    ('VARCHAR(64)', 'VARCHAR(128)', 'INTEGER', 'ON UPDATE CASCADE'),
    ('VARCHAR(64)', 'INTEGER', 'INTEGER', ''),
    ('VARCHAR(64)', 'VARCHAR(32)', 'INTEGER', ''),
    ('VARCHAR(32)', 'VARCHAR(128)', 'INTEGER', ''),
    ('VARCHAR(64)', 'VARCHAR(128)', 'BIGINT', ''),
])
def test_migration_rejects_wrong_identity_types_or_cascade(
        migration_setup, provider_type, payment_type, order_type, actions):
    e, o, _ = migration_setup
    with e.begin() as conn:
        before = conn.execute(select(o).order_by(o.c.id)).all()
        conn.exec_driver_sql(
            f'CREATE TABLE payment_identity_registry (provider {provider_type} NOT NULL, '
            f'payment_id {payment_type} NOT NULL, order_id {order_type} NOT NULL, '
            'PRIMARY KEY (provider,payment_id), '
            f'FOREIGN KEY (order_id) REFERENCES orders(id) {actions})')
    with pytest.raises(ValueError, match='Unexpected payment identity registry schema'):
        migrate(e)
    r = Table('payment_identity_registry', MetaData(), autoload_with=e)
    assert identities(e, r) == set()
    with e.connect() as conn:
        assert conn.execute(select(o).order_by(o.c.id)).all() == before


def test_migration_accepts_explicit_non_cascading_foreign_key(migration_setup):
    e, o, (a, _, c) = migration_setup
    with e.begin() as conn:
        conn.exec_driver_sql(
            'CREATE TABLE payment_identity_registry (provider VARCHAR(64) NOT NULL, '
            'payment_id VARCHAR(128) NOT NULL, order_id INTEGER NOT NULL, '
            'PRIMARY KEY (provider,payment_id), FOREIGN KEY (order_id) REFERENCES orders(id) '
            'ON DELETE RESTRICT ON UPDATE NO ACTION)')
    migrate(e)
    migrate(e)
    r = Table('payment_identity_registry', MetaData(), autoload_with=e)
    assert identities(e, r) == {('link', 'old', a), ('telegram_stars', 'old', c)}
