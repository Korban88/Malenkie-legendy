"""Server-only binding for a prepared RUB test invoice; never marks it paid."""
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..models import Child, Order, User
from ..money import Money
from .payment_service import prepared_input_digest
from .yookassa_test_readback import DIGEST, PAYMENT_ID
import re


@dataclass(frozen=True)
class TestInvoiceBinding:
    payment_id: str
    account_id: str
    order_id: int
    amount_minor: int
    quote_digest: str


def _binding(db: Session, *, order_id: int, owner_id: int, account_id: str,
             payment_id: str, quote_digest: str, lock: bool):
    if (type(order_id) is not int or order_id <= 0
            or type(owner_id) is not int or owner_id <= 0
            or not isinstance(account_id, str) or not re.fullmatch(r'[0-9]{1,32}', account_id)
            or not isinstance(payment_id, str) or not PAYMENT_ID.fullmatch(payment_id)
            or not isinstance(quote_digest, str) or not DIGEST.fullmatch(quote_digest)):
        raise ValueError('Invalid test invoice binding')
    query = select(Order).join(User, Order.user_id == User.id).join(
        Child, Order.child_id == Child.id).where(
        Order.id == order_id, Order.user_id == owner_id, Child.user_id == owner_id,
        User.channel == 'web', Order.provider == 'link', Order.tariff == 'story',
        Order.status.in_(('created', 'paid')))
    if lock:
        query = query.with_for_update(of=Order)
    order = db.scalar(query.execution_options(populate_existing=True))
    if order is None or not isinstance(order.meta, dict):
        raise ValueError('Prepared order unavailable')
    money = Money.from_rubles(order.amount_rub)
    meta = order.meta
    if (not isinstance(meta.get('web_checkout_v1'), dict)
            or not isinstance(meta.get('questionnaire_v1'), dict)
            or meta.get('money_v1') != money.to_metadata()
            or meta.get('prepared_input_v1') != quote_digest
            or prepared_input_digest(meta, order_id=order.id, owner_id=order.user_id,
                child_id=order.child_id, tariff=order.tariff, amount_rub=order.amount_rub,
                provider=order.provider) != quote_digest):
        raise ValueError('Prepared checkout integrity mismatch')
    return order, TestInvoiceBinding(payment_id, account_id, order_id, money.minor_units, quote_digest)


def _record(binding: TestInvoiceBinding) -> dict:
    return {'version': 1, 'test': True, 'account_id': binding.account_id,
            'payment_id': binding.payment_id, 'order_id': binding.order_id,
            'amount_minor': binding.amount_minor, 'quote_digest': binding.quote_digest}


def bind_test_invoice(db: Session, *, order_id: int, owner_id: int, account_id: str,
                      payment_id: str, quote_digest: str) -> TestInvoiceBinding:
    """Reserve a provider-issued ID against a trusted server quote, before redirect.

    Call only from the server invoice-creation adapter, never with browser input.
    Caller must supply a fresh dedicated session; this function owns its transaction.
    """
    if db.in_transaction():
        raise ValueError('Invoice binding requires a fresh session')
    try:
        dialect = db.get_bind().dialect.name
        if dialect == 'sqlite':
            db.connection().exec_driver_sql('BEGIN IMMEDIATE')
        elif dialect != 'postgresql':
            raise ValueError('Unsupported invoice storage')
        order, binding = _binding(db, order_id=order_id, owner_id=owner_id,
            account_id=account_id, payment_id=payment_id, quote_digest=quote_digest, lock=True)
        saved = order.meta.get('yookassa_test_invoice_v1')
        if saved is not None:
            if saved != _record(binding) or order.provider_payment_id != payment_id:
                raise ValueError('Invoice binding cannot change')
        else:
            if order.status != 'created' or order.provider_payment_id is not None:
                raise ValueError('Order cannot receive an invoice binding')
            order.provider_payment_id = payment_id
            order.meta = {**order.meta, 'yookassa_test_invoice_v1': _record(binding)}
        db.commit()
        return binding
    except IntegrityError:
        db.rollback()
        raise ValueError('Payment identifier already reserved') from None
    except Exception:
        db.rollback()
        raise
