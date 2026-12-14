"""Opt-in, offline Robokassa protocol rehearsal for one digital book in RUB.

Use a dedicated test database and the shop's separate SHA256 test passwords.
No application models, HTTP endpoints, network calls or authorization to deliver.
The cashier's ResultURL confirms a test payment. Only the linked NPD service
can establish registration or cancellation of the self-employed seller's receipt.

Provider contracts: https://docs.robokassa.ru/ru/pay-interface,
/fiscalization, /notifications-and-redirects, /refund-api and
https://robokassa.com/online-check/robocheck-smz/
"""
from dataclasses import dataclass, field
from decimal import Decimal
import hashlib
import hmac
import json
import re
from urllib.parse import quote
from uuid import UUID

from sqlalchemy import BigInteger, Column, Engine, MetaData, String, Table, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError

from ..money import Money


POST_URL = 'https://auth.robokassa.ru/Merchant/Index.aspx'
BOOK = 'Персональная электронная сказка в формате PDF'
MAX_ID = 2**63 - 1

# Separate metadata keeps import and application startup free of schema changes.
invoices = Table(
    'robokassa_test_invoices', MetaData(),
    Column('order_id', BigInteger, primary_key=True, autoincrement=False),
    Column('merchant', String(128), nullable=False),
    Column('kopeks', BigInteger, nullable=False),
    Column('reference', String(64), nullable=False),
    Column('status', String(24), nullable=False),
    Column('refund_id', String(36), unique=True),
)


@dataclass(frozen=True)
class PaymentNotice:
    acknowledgement: str
    first_confirmation: bool


def _amount(kopeks: int) -> str:
    return f'{kopeks // 100}.{kopeks % 100:02d}'


def _check_id(order_id: int) -> None:
    if type(order_id) is not int or not 1 <= order_id <= MAX_ID:
        raise ValueError('Invalid test invoice ID')


def _signature(*parts: str) -> str:
    return hashlib.sha256(':'.join(parts).encode('utf-8')).hexdigest().upper()


def _request_id(value: str) -> str:
    try:
        identifier = UUID(value) if isinstance(value, str) else None
    except ValueError:
        raise ValueError('Invalid refund request ID') from None
    if not identifier or not identifier.int or str(identifier) != value.lower():
        raise ValueError('Invalid refund request ID')
    return str(identifier)


def _unique_fields(pairs):
    fields = {}
    seen = set()
    for name, value in pairs:
        if not isinstance(name, str) or name.lower() in seen:
            raise ValueError('Ambiguous test response')
        seen.add(name.lower())
        fields[name] = value
    return fields


@dataclass(frozen=True)
class RobokassaSandbox:
    engine: Engine = field(repr=False)
    merchant: str
    test_password1: str = field(repr=False)
    test_password2: str = field(repr=False)

    def __post_init__(self):
        if not isinstance(self.merchant, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', self.merchant):
            raise ValueError('Invalid test merchant')
        for password in (self.test_password1, self.test_password2):
            if not isinstance(password, str) or not password.strip():
                raise ValueError('Missing test credential')
        if self.test_password1 == self.test_password2:
            raise ValueError('Use distinct test credentials')

    def prepare(self, *, order_id: int, amount: Money, quote_digest: str) -> dict[str, str]:
        """Reserve the server's immutable quote before handing back POST form fields."""
        _check_id(order_id)
        if not isinstance(amount, Money) or amount.currency != 'RUB' or amount.minor_units > MAX_ID:
            raise ValueError('Expected a RUB test quote')
        if not isinstance(quote_digest, str) or not re.fullmatch('[0-9a-f]{64}', quote_digest):
            raise ValueError('Invalid prepared input digest')
        total = _amount(amount.minor_units)
        invoice = str(order_id)
        # Keep the family and even the unkeyed questionnaire digest off the form.
        binding = f'legendkids-test-v1:{self.merchant}:{invoice}:{total}:{quote_digest}'
        reference = hmac.digest(self.test_password1.encode(), binding.encode(), 'sha256').hex()
        # Keep the amount a JSON number with exact kopeks, without a float round trip.
        item = json.dumps(BOOK, ensure_ascii=False)
        receipt = quote('{"items":[{"name":' + item + ',"quantity":1,"sum":' + total +
                        ',"tax":"none"}]}', safe='')
        signature = _signature(self.merchant, total, invoice, receipt, self.test_password1,
                               f'Shp_ref={reference}')
        insert = {'sqlite': sqlite_insert, 'postgresql': pg_insert}[self.engine.dialect.name]
        with self.engine.begin() as conn:
            conn.execute(insert(invoices).values(
                order_id=order_id, merchant=self.merchant, kopeks=amount.minor_units,
                reference=reference, status='prepared',
            ).on_conflict_do_nothing(index_elements=['order_id']))
            self._invoice(conn, order_id, status='prepared', reference=reference,
                          kopeks=amount.minor_units)
        return {'MerchantLogin': self.merchant, 'OutSum': total, 'InvId': invoice,
                'Description': BOOK, 'Receipt': receipt, 'Shp_ref': reference,
                'IsTest': '1', 'SignatureValue': signature}

    def _invoice(self, conn, order_id, **expected):
        row = conn.execute(select(invoices).filter_by(
            order_id=order_id, merchant=self.merchant, **expected,
        )).mappings().one_or_none()
        if row is None:
            raise ValueError('Test invoice mismatch')
        return row

    def result_url(self, pairs: list[tuple[str, str]]) -> PaymentNotice:
        """Use original POST multi-items. Never call this with a browser redirect."""
        fields = _unique_fields(pairs)
        for name, value in fields.items():
            if not isinstance(value, str):
                raise ValueError('Invalid test notification')
            if name.lower().startswith('shp_') and name != 'Shp_ref':
                raise ValueError('Unexpected custom field')
        total = fields.get('OutSum', '')
        invoice = fields.get('InvId', '')
        reference = fields.get('Shp_ref', '')
        signature = fields.get('SignatureValue', '')
        if (not re.fullmatch(r'[1-9][0-9]{0,18}', invoice)
                or not re.fullmatch(r'[0-9]{1,17}\.[0-9]{2}(?:0000)?', total)
                or not re.fullmatch('[0-9a-f]{64}', reference)
                or not re.fullmatch('[0-9A-Fa-f]{64}', signature)
                or fields.get('IsTest', '1') != '1'):
            raise ValueError('Invalid test notification')
        order_id = int(invoice)
        _check_id(order_id)
        # Sign the verbatim amount before normalizing the optional four zeros.
        expected = _signature(total, invoice, self.test_password2, f'Shp_ref={reference}')
        if not hmac.compare_digest(signature.upper(), expected):
            raise ValueError('Invalid notification signature')
        whole, fraction = total.split('.')
        kopeks = int(whole + fraction[:2])
        if not 1 <= kopeks <= MAX_ID:
            raise ValueError('Invalid notified amount')
        with self.engine.begin() as conn:
            confirmed = conn.scalar(update(invoices).filter_by(
                merchant=self.merchant, order_id=order_id, reference=reference,
                kopeks=kopeks, status='prepared',
            ).values(status='paid').returning(invoices.c.order_id))
            if confirmed is None:
                # A delayed replay must never reopen a completed refund.
                self._invoice(conn, order_id, reference=reference, kopeks=kopeks)
        return PaymentNotice(f'OK{invoice}', confirmed is not None)

    def bind_simulated_refund(self, order_id: int, response: dict) -> None:
        """Fixture for Refund/Create. OpKey is unavailable in provider test mode."""
        _check_id(order_id)
        if not isinstance(response, dict) or response.get('success') is not True or response.get('message'):
            raise ValueError('Refund creation unconfirmed')
        request_id = _request_id(response.get('requestId'))
        try:
            with self.engine.begin() as conn:
                conn.execute(update(invoices).filter_by(
                    merchant=self.merchant, order_id=order_id, status='paid',
                ).values(refund_id=request_id, status='refund_pending'))
                self._invoice(conn, order_id, refund_id=request_id)
        except IntegrityError:
            raise ValueError('Refund request already bound') from None

    def reconcile_simulated_refund(self, order_id: int, *, read_state) -> str:
        """Inject a synthetic Refund/GetState response. Only full refunds are supported."""
        _check_id(order_id)
        with self.engine.connect() as conn:
            row = self._invoice(conn, order_id)
        request_id = row['refund_id']
        if not request_id:
            raise ValueError('Missing refund reservation')
        if row['status'] != 'refund_pending':
            return row['status']
        # Readback is unsigned. Only a trusted server-side transport can supply it.
        data = json.loads(read_state(request_id), parse_float=Decimal, object_pairs_hook=_unique_fields)
        if (not isinstance(data, dict) or set(data) != {'requestId', 'label', 'amount'}
                or _request_id(data['requestId']) != request_id or not isinstance(data['label'], str)):
            raise ValueError('Unexpected refund response')
        amount = data.get('amount')
        if type(amount) not in (int, Decimal) or amount != Decimal(_amount(row['kopeks'])):
            raise ValueError('Full refund amount mismatch')
        status = {'finished': 'refunded', 'processing': 'refund_pending',
                  'canceled': 'refund_canceled'}.get(data.get('label'))
        if not status:
            raise ValueError('Unknown refund status')
        with self.engine.begin() as conn:
            conn.execute(update(invoices).filter_by(
                merchant=self.merchant, order_id=order_id, refund_id=request_id,
                status='refund_pending',
            ).values(status=status))
            return self._invoice(conn, order_id, refund_id=request_id)['status']

    def npd_action(self, order_id: int) -> str | None:
        """Neither a signed payment nor a refund proves a change in 'Мой налог'."""
        _check_id(order_id)
        with self.engine.connect() as conn:
            status = self._invoice(conn, order_id)['status']
        if status == 'prepared':
            return None
        if status == 'refunded':
            return 'verify_receipt_cancellation'
        return 'verify_receipt_registration'
