"""Durability at the real aiogram 3.15 polling seam, with synthetic transport."""
import asyncio
import importlib
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from aiogram.types import Chat, Message, RefundedPayment, Update, User

from bot.refund_inbox import RefundInbox

PAYLOAD = dict(invoice_payload='synthetic-invoice', external_user_id='801',
               currency='XTR', total_amount=150, telegram_payment_charge_id='synthetic-charge')


def update(uid=71, refunded=True):
    return Update(update_id=uid, message=Message(
        message_id=uid, date=datetime.now(timezone.utc), chat=Chat(id=801, type='private'),
        from_user=User(id=801, is_bot=False, first_name='Synthetic'),
        **({'refunded_payment': RefundedPayment(currency='XTR', total_amount=150,
            invoice_payload='synthetic-invoice', telegram_payment_charge_id='synthetic-charge')}
           if refunded else {'text': 'Synthetic'})))


def test_offset_advances_only_after_local_commit(tmp_path, monkeypatch):
    monkeypatch.setenv('TELEGRAM_BOT_TOKEN', '123456789:SYNTHETIC_TEST_ONLY')
    app = importlib.import_module('bot.bot')
    inbox = RefundInbox(tmp_path / 'private' / 'refunds.sqlite3')
    monkeypatch.setattr(app.dp, 'refund_inbox', inbox)
    offsets = []

    async def request(bot, method, **kwargs):
        offsets.append(method.offset)
        if len(offsets) == 1:
            return [update()]
        assert RefundInbox(inbox.path).pending(now=float('inf'))
        return [update(72, refunded=False)]

    monkeypatch.setattr(app.bot.session, 'make_request', AsyncMock(side_effect=request))

    async def run():
        events = app.dp._listen_updates(app.bot, polling_timeout=1)
        try:
            assert (await anext(events)).update_id == 71
            assert len(inbox.pending(now=float('inf'))) == 1
            assert offsets == [None]
            assert (await anext(events)).update_id == 72
            assert offsets == [None, 72]
        finally:
            await events.aclose()

    asyncio.run(run())


def test_disk_failure_does_not_acknowledge_update(tmp_path, monkeypatch):
    monkeypatch.setenv('TELEGRAM_BOT_TOKEN', '123456789:SYNTHETIC_TEST_ONLY')
    app = importlib.import_module('bot.bot')
    inbox = RefundInbox(tmp_path / 'private' / 'refunds.sqlite3')
    monkeypatch.setattr(app.dp, 'refund_inbox', inbox)
    inbox.path.unlink()
    request = AsyncMock(return_value=[update()])
    monkeypatch.setattr(app.bot.session, 'make_request', request)

    async def run():
        events = app.dp._listen_updates(app.bot, polling_timeout=1)
        with pytest.raises(FileNotFoundError):
            await anext(events)
        with pytest.raises(StopAsyncIteration):
            await anext(events)

    asyncio.run(run())
    assert request.await_count == 1
    assert not inbox.path.exists()


def test_retry_survives_restart_and_duplicate_after_ack(tmp_path):
    path = tmp_path / 'private' / 'refunds.sqlite3'
    inbox = RefundInbox(path)
    digest = inbox.enqueue(PAYLOAD)
    assert inbox.enqueue(PAYLOAD) == digest
    failed = AsyncMock(side_effect=TimeoutError())
    assert asyncio.run(inbox.drain_once(failed)) == (0, 1)
    reopened = RefundInbox(path)
    assert len(reopened.pending(now=float('inf'))) == 1
    request = AsyncMock(return_value=dict(status='refunded', order_id=7, replayed=True))
    assert asyncio.run(reopened.drain_once(request, now=float('inf'))) == (1, 0)
    request.assert_awaited_once_with('refund-receipts', PAYLOAD)
    assert reopened.enqueue(PAYLOAD) == digest
    assert reopened.pending(now=float('inf')) == []
    with reopened.db() as db:
        assert db.execute('SELECT payload,done FROM refund_inbox').fetchone() == ('',1)


def test_cancellation_keeps_receipt_for_restart(tmp_path):
    inbox = RefundInbox(tmp_path / 'private' / 'refunds.sqlite3')
    inbox.enqueue(PAYLOAD)
    request = AsyncMock(side_effect=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(inbox.drain_once(request))
    assert len(RefundInbox(inbox.path).pending(now=float('inf'))) == 1


@pytest.mark.parametrize('bad', [
    {'status':'refunded','order_id':True,'replayed':False},
    {'status':'refunded','order_id':7,'replayed':'false'},
    {'status':'paid','order_id':7,'replayed':False},
])
def test_bad_backend_receipt_not_acknowledged(tmp_path,bad):
    inbox = RefundInbox(tmp_path / 'private' / 'refunds.sqlite3')
    inbox.enqueue(PAYLOAD)
    assert asyncio.run(inbox.drain_once(AsyncMock(return_value=bad))) == (0,1)
    assert len(inbox.pending(now=float('inf'))) == 1


def test_successful_payment_is_durable_before_real_dispatcher_offset(tmp_path, monkeypatch):
    from aiogram.types import SuccessfulPayment
    from bot.paid_inbox import PaidReceiptInbox

    monkeypatch.setenv('TELEGRAM_BOT_TOKEN', '123456789:SYNTHETIC_TEST_ONLY')
    app = importlib.import_module('bot.bot')
    refund = RefundInbox(tmp_path / 'private' / 'events.sqlite3')
    paid = PaidReceiptInbox(refund)
    monkeypatch.setattr(app.dp, 'refund_inbox', refund)
    monkeypatch.setattr(app.dp, 'paid_inbox', paid)
    monkeypatch.setattr(app.dp, 'refund_inbox_required', True)
    first = Update(update_id=71, message=Message(
        message_id=71, date=datetime.now(timezone.utc), chat=Chat(id=801, type='private'),
        from_user=User(id=801, is_bot=False, first_name='Synthetic'),
        successful_payment=SuccessfulPayment(currency='XTR', total_amount=150,
            invoice_payload='lk1:7:'+'a'*32, telegram_payment_charge_id='synthetic-charge',
            provider_payment_charge_id='synthetic-provider')))
    offsets = []

    async def request(bot, method, **kwargs):
        offsets.append(method.offset)
        if len(offsets) == 1:
            return [first]
        assert len(PaidReceiptInbox(RefundInbox(refund.path)).pending(now=float('inf'))) == 1
        return [update(72, refunded=False)]

    monkeypatch.setattr(app.bot.session, 'make_request', AsyncMock(side_effect=request))

    async def run():
        events = app.dp._listen_updates(app.bot, polling_timeout=1)
        try:
            assert (await anext(events)).update_id == 71
            assert offsets == [None]
            assert len(paid.pending(now=float('inf'))) == 1
            # Deliberately do not dispatch the payment handler.
            assert (await anext(events)).update_id == 72
            assert offsets == [None, 72]
        finally:
            await events.aclose()

    asyncio.run(run())
