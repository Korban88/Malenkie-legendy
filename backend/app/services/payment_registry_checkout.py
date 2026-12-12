"""Explicit staged activation of the durable payment identity registry.

No checkout creates or migrates this table. Enable the new writers only after
all old writers have stopped and the offline migration has succeeded.
"""
from sqlalchemy import Column, Integer, MetaData, String, Table, and_, inspect, or_, select

from ..config import get_settings
from ..models import Order
from .payment_identity_migration import validate_payment_identity_registry_schema


def _registry_table():
    # Separate metadata: do not make Base.metadata.create_all silently migrate.
    return Table('payment_identity_registry', MetaData(),
                 Column('provider', String(64), primary_key=True),
                 Column('payment_id', String(128), primary_key=True),
                 Column('order_id', Integer, nullable=False))


def require_migrated_registry(engine):
    """Read-only startup check; existing active bindings must all be present."""
    with engine.connect() as conn:
        if not inspect(conn).has_table('payment_identity_registry'):
            raise ValueError('Payment identity registry migration required')
        orders = Order.__table__
        registry = _registry_table()
        missing = select(orders.c.id).select_from(orders.outerjoin(registry, and_(
            orders.c.provider == registry.c.provider,
            orders.c.provider_payment_id == registry.c.payment_id))).where(
            orders.c.provider_payment_id.is_not(None),
            or_(registry.c.order_id.is_(None), registry.c.order_id != orders.c.id)).limit(1)
        if conn.execute(missing).first() is not None:
            raise ValueError('Payment identity registry backfill incomplete')
        validate_payment_identity_registry_schema(conn)


def checkout_registry(db):
    """Return the active transaction and registry, or legacy mode before rollout."""
    if not get_settings().payment_identity_registry_required:
        return None
    conn = db.connection()
    if conn.dialect.name == 'sqlite':
        if not conn.connection.driver_connection.in_transaction:
            conn.exec_driver_sql('BEGIN IMMEDIATE')
    elif conn.dialect.name != 'postgresql':
        raise ValueError('Unsupported payment identity storage')
    if not inspect(conn).has_table('payment_identity_registry'):
        raise ValueError('Payment identity registry migration required')
    return conn, _registry_table()
