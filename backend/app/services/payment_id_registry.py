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


def claim_payment_identity(conn, orders, registry, *, order_id, provider, payment_id):
    """Reserve a new ID, or validate an exact replay of the current binding.

    Call before assigning provider_payment_id, in the same transaction as the
    order write. Caller must hold BEGIN IMMEDIATE on SQLite; on PostgreSQL
    this also locks the order row. Backfill must have completed before use.
    Caller owns authorization, state/receipt checks, and commit/rollback.
    Never use a successful claim alone as evidence of payment.
    """
    if (type(order_id) is not int or order_id <= 0
            or not isinstance(provider, str) or not provider or len(provider) > 64
            or not isinstance(payment_id, str) or not payment_id or len(payment_id) > 128
            or any(value != value.strip() or any(ord(c) < 32 or ord(c) == 127 for c in value)
                   for value in (provider, payment_id))):
        raise ValueError('Invalid payment identity')
    if not conn.in_transaction():
        raise ValueError('Payment identity claim requires a transaction')
    query = select(orders.c.provider_payment_id).where(
        orders.c.id == order_id, orders.c.provider == provider)
    if conn.dialect.name == 'postgresql':
        query = query.with_for_update()
        insert = pg_insert
    elif conn.dialect.name == 'sqlite':
        insert = sqlite_insert
    else:
        raise ValueError('Unsupported payment identity storage')
    order = conn.execute(query).one_or_none()
    if order is None:
        raise ValueError('Order unavailable for payment identity claim')
    current = order[0]
    if current is not None:
        if current != payment_id:
            raise ValueError('Current payment identity cannot change')
        owner = conn.execute(select(registry.c.order_id).where(
            registry.c.provider == provider, registry.c.payment_id == payment_id)).scalar_one_or_none()
        if owner != order_id:
            raise ValueError('Current payment identity registry mismatch')
        return False
    statement = insert(registry).values(
        provider=provider, payment_id=payment_id, order_id=order_id
    ).on_conflict_do_nothing(index_elements=['provider', 'payment_id'])
    if conn.dialect.name == 'postgresql':
        # A driver rowcount for INSERT is not a reliable claim receipt.
        # RETURNING emits a row only when this transaction inserted the ID.
        claimed = conn.execute(statement.returning(registry.c.order_id)).scalar_one_or_none() == order_id
    else:
        claimed = conn.execute(statement).rowcount == 1
    if not claimed:
        # Even the same order cannot reuse a historical payment ID.
        raise ValueError('Payment identifier already reserved')
    return True


def claim_and_mark_legacy_paid(conn, orders, registry, *, order_id, provider, payment_id):
    """Prepare atomic registry binding for the legacy confirmation writer.

    This is storage only, not payment evidence or a public confirmation route.
    Caller owns authorization and the outer transaction. SQLite callers must
    acquire BEGIN IMMEDIATE before reads; a SQLAlchemy logical transaction
    alone is insufficient. The savepoint rolls back a new claim even if the
    caller catches a rejected conditional write and commits other work.
    """
    if not conn.in_transaction():
        raise ValueError('Payment confirmation requires a transaction')
    if conn.dialect.name == 'sqlite' and not conn.connection.driver_connection.in_transaction:
        raise ValueError('Payment confirmation requires an active SQLite transaction')
    with conn.begin_nested():
        claim_payment_identity(conn, orders, registry, order_id=order_id,
                               provider=provider, payment_id=payment_id)
        meta = orders.c['metadata']
        statement = orders.update().where(
            orders.c.id == order_id, orders.c.provider == provider,
            orders.c.status.in_(('created', 'paid')),
            meta['yookassa_test_invoice_v1'].as_string().is_(None),
            meta['yookassa_test_creation_v1'].as_string().is_(None),
            or_(orders.c.provider_payment_id.is_(None),
                orders.c.provider_payment_id == payment_id),
        ).values(status='paid', provider_payment_id=payment_id).returning(orders.c.id)
        if conn.execute(statement).scalar_one_or_none() != order_id:
            raise ValueError('Order is no longer available for confirmation')
