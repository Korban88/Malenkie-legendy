"""Preparatory storage for durable payment identities; not yet wired to checkout.

Call only on a dedicated transaction with payment writers quiesced for backfill.
Do not enable payment rotation until every writer uses the registry atomically.
"""
from sqlalchemy import Column, ForeignKey, Integer, String, Table, and_, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert


def registry_table(orders):
    """Use existing metadata/FK, without registering anything on module import."""
    return Table('payment_identity_registry', orders.metadata,
                 Column('provider', String(64), primary_key=True),
                 Column('payment_id', String(128), primary_key=True),
                 Column('order_id', Integer, ForeignKey(orders.c.id), nullable=False),
                 extend_existing=True)


def backfill_payment_identities(conn, orders, registry):
    """Copy active identities; never reassign or delete a historical identity.

    Caller owns transaction and must roll it back on any exception. On PostgreSQL
    block writes to both tables; SQLite caller must acquire BEGIN IMMEDIATE.
    No provider I/O, no order updates, no rotation and no commit here.
    """
    if conn.dialect.name == 'postgresql':
        conn.exec_driver_sql('LOCK TABLE orders, payment_identity_registry IN SHARE ROW EXCLUSIVE MODE')
        insert = pg_insert
    elif conn.dialect.name == 'sqlite':
        insert = sqlite_insert
    else:
        raise ValueError('Unsupported payment identity storage')
    active = select(orders.c.provider, orders.c.provider_payment_id, orders.c.id).where(
        orders.c.provider_payment_id.is_not(None))
    conn.execute(insert(registry).from_select(['provider', 'payment_id', 'order_id'], active)
                 .on_conflict_do_nothing(index_elements=['provider', 'payment_id']))
    mismatch = select(orders.c.id).select_from(orders.outerjoin(registry, and_(
        orders.c.provider == registry.c.provider,
        orders.c.provider_payment_id == registry.c.payment_id))).where(
        orders.c.provider_payment_id.is_not(None),
        or_(registry.c.order_id.is_(None), registry.c.order_id != orders.c.id)).limit(1)
    if conn.execute(mismatch).first() is not None:
        raise ValueError('Payment identity ownership conflict')
