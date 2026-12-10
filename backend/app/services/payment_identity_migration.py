"""Offline preparation only. Never invoke this from a live checkout writer."""
from sqlalchemy import MetaData, Table, inspect

from .payment_id_registry import backfill_payment_identities, registry_table


def initialize_payment_identity_registry(engine):
    """Create and backfill the registry atomically with all old writers stopped.

    The operator must keep old writer versions stopped until the new integrated
    version is installed. This function does not assert that a deployment is
    quiesced, and does not permit payment rotation or confirm any receipt.
    It owns a fresh connection and transaction; no provider I/O occurs.
    """
    with engine.connect() as conn:
        if conn.dialect.name == 'sqlite':
            # SQLite's legacy transaction mode does not start a DB transaction
            # on DDL. Reserve the writer before reflection and CREATE TABLE.
            conn.exec_driver_sql('BEGIN IMMEDIATE')
        elif conn.dialect.name == 'postgresql':
            conn.begin()
            # Serialize competing migrations before checkfirst and DDL.
            conn.exec_driver_sql('LOCK TABLE orders IN SHARE ROW EXCLUSIVE MODE')
        else:
            raise ValueError('Unsupported payment identity storage')
        try:
            orders = Table('orders', MetaData(), autoload_with=conn)
            registry = registry_table(orders)
            registry.create(conn, checkfirst=True)
            inspector = inspect(conn)
            columns = {c['name']: c for c in inspector.get_columns(registry.name)}
            primary = inspector.get_pk_constraint(registry.name)['constrained_columns']
            foreign = inspector.get_foreign_keys(registry.name)
            if (set(columns) != {'provider', 'payment_id', 'order_id'}
                    or set(primary or ()) != {'provider', 'payment_id'}
                    or any(columns[name]['nullable'] for name in columns)
                    or not any(f['constrained_columns'] == ['order_id']
                               and f['referred_table'] == 'orders'
                               and f['referred_columns'] == ['id'] for f in foreign)):
                raise ValueError('Unexpected payment identity registry schema')
            backfill_payment_identities(conn, orders, registry)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
