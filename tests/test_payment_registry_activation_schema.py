"""Read-only activation rejects incompatible registries even with complete backfill."""
import pytest
from sqlalchemy import select

from backend.app.services.payment_identity_migration import initialize_payment_identity_registry as migrate
from backend.app.services.payment_registry_checkout import require_migrated_registry
from test_payment_identity_migration import migration_setup, checkout_engine, checkout_postgres


@pytest.mark.parametrize('definition', [
    'provider VARCHAR(64) NOT NULL, payment_id VARCHAR(128) NOT NULL, order_id INTEGER NOT NULL, PRIMARY KEY(provider,payment_id)',
    'provider VARCHAR(64) NOT NULL, payment_id VARCHAR(128) NOT NULL, order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE, PRIMARY KEY(provider,payment_id)',
    'provider VARCHAR(64) NOT NULL, payment_id VARCHAR(128) NOT NULL, order_id INTEGER NOT NULL REFERENCES orders(id) ON UPDATE CASCADE, PRIMARY KEY(provider,payment_id)',
    'provider VARCHAR(64) NOT NULL, payment_id VARCHAR(128) NOT NULL, order_id INTEGER NOT NULL REFERENCES orders(id)',
    'provider VARCHAR(32) NOT NULL, payment_id VARCHAR(128) NOT NULL, order_id INTEGER NOT NULL REFERENCES orders(id), PRIMARY KEY(provider,payment_id)',
])
def test_complete_backfill_does_not_authorize_wrong_schema(migration_setup, definition):
    engine, orders, _ = migration_setup
    with engine.begin() as conn:
        before = conn.execute(select(orders).order_by(orders.c.id)).all()
        conn.exec_driver_sql('CREATE TABLE payment_identity_registry (' + definition + ')')
        conn.exec_driver_sql(
            'INSERT INTO payment_identity_registry (provider,payment_id,order_id) '
            'SELECT provider,provider_payment_id,id FROM orders WHERE provider_payment_id IS NOT NULL')
        history = conn.exec_driver_sql('SELECT * FROM payment_identity_registry ORDER BY provider,payment_id').all()
    for check in (require_migrated_registry, migrate):
        with pytest.raises(ValueError, match='Unexpected payment identity registry schema'):
            check(engine)
        with engine.connect() as conn:
            assert conn.execute(select(orders).order_by(orders.c.id)).all() == before
            assert conn.exec_driver_sql(
                'SELECT * FROM payment_identity_registry ORDER BY provider,payment_id').all() == history


def test_valid_registry_still_activates_without_writes(migration_setup):
    engine, orders, _ = migration_setup
    migrate(engine)
    with engine.connect() as conn:
        before = conn.execute(select(orders).order_by(orders.c.id)).all()
        history = conn.exec_driver_sql('SELECT * FROM payment_identity_registry ORDER BY provider,payment_id').all()
    require_migrated_registry(engine)
    with engine.connect() as conn:
        assert conn.execute(select(orders).order_by(orders.c.id)).all() == before
        assert conn.exec_driver_sql(
            'SELECT * FROM payment_identity_registry ORDER BY provider,payment_id').all() == history
