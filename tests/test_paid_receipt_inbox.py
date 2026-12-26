import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from bot.paid_inbox import PaidReceiptInbox
from bot.refund_inbox import RefundInbox

PAYLOAD = dict(invoice_payload='lk1:7:'+'a'*32, external_user_id='801', currency='XTR',
               total_amount=150, telegram_payment_charge_id='synthetic-charge')


def message(*, private=True, sender=801, payload=PAYLOAD):
    return SimpleNamespace(chat=SimpleNamespace(type='private' if private else 'group',id=801),
        from_user=SimpleNamespace(id=sender), successful_payment=SimpleNamespace(**payload))


def response(*, ready=None, **changes):
    result = dict(status='paid',order_id=7,child_id=9,replayed=True,ready_story_id=ready,
                  generation_payload=dict(order_id=7,child_id=9,external_user_id='801',
                                          channel='telegram',telegram_payment_charge_id='synthetic-charge'))
    result.update(changes)
    return result


def make(tmp_path):
    refund = RefundInbox(tmp_path/'private'/'events.sqlite3')
    return refund, PaidReceiptInbox(refund)


def rows(inbox):
    with inbox.storage.db() as conn:
        return conn.execute('SELECT registered,done,payload FROM paid_inbox').fetchall()


def test_capture_and_retry_after_reopen(tmp_path):
    refund, inbox = make(tmp_path)
    key = inbox.capture(message())
    assert inbox.capture(message()) == key
    unavailable = AsyncMock(side_effect=TimeoutError())
    assert asyncio.run(inbox.drain_once(unavailable)) == (0,1)
    reopened = PaidReceiptInbox(RefundInbox(refund.path))
    assert len(reopened.pending(now=float('inf'))) == 1
    api = AsyncMock(return_value=response())
    assert asyncio.run(reopened.drain_once(api,now=float('inf'))) == (1,0)
    api.assert_awaited_once_with('receipts',PAYLOAD)
    assert rows(reopened)[0][:2] == (1,0)
    assert reopened.pending() == []
    assert len(reopened.pending(now=float('inf'))) == 1
    ready = AsyncMock(return_value=response(ready=25))
    assert asyncio.run(reopened.drain_once(ready,now=float('inf'))) == (1,0)
    assert rows(reopened) == [(1,1,'')]
    assert reopened.capture(message()) == key
    assert reopened.pending(now=float('inf')) == []


def test_confirmed_refund_before_success_is_terminal(tmp_path):
    refund, inbox = make(tmp_path)
    key = refund.enqueue(PAYLOAD)
    with refund.db() as conn:
        body = conn.execute('SELECT payload FROM refund_inbox WHERE digest=?',(key,)).fetchone()[0]
    refund.acknowledge(key,body)
    inbox.capture(message())
    api = AsyncMock()
    assert asyncio.run(inbox.drain_once(api)) == (0,0)
    api.assert_not_awaited()
    assert rows(inbox) == [(0,1,'')]


def test_pending_refund_does_not_prevent_registering_original_payment(tmp_path):
    refund, inbox = make(tmp_path)
    key = refund.enqueue(PAYLOAD)
    inbox.capture(message())
    assert asyncio.run(inbox.drain_once(AsyncMock(return_value=response()))) == (1,0)
    assert rows(inbox)[0][:2] == (1,0)
    with refund.db() as conn:
        body = conn.execute('SELECT payload FROM refund_inbox WHERE digest=?',(key,)).fetchone()[0]
    refund.acknowledge(key,body)
    assert inbox.pending(now=float('inf')) == []
    assert rows(inbox) == [(1,1,'')]


def test_refund_reconciled_during_await_is_not_resurrected(tmp_path):
    refund, inbox = make(tmp_path)
    inbox.capture(message())
    async def api(*args):
        digest = refund.enqueue(PAYLOAD)
        with refund.db() as conn:
            body = conn.execute('SELECT payload FROM refund_inbox WHERE digest=?',(digest,)).fetchone()[0]
        refund.acknowledge(digest,body)
        return response()
    assert asyncio.run(inbox.drain_once(api)) == (1,0)
    assert rows(inbox) == [(0,1,'')]


@pytest.mark.parametrize('bad',[response(order_id=True),response(order_id=8),response(child_id=True),
    response(ready=True),response(replayed='true'),response(status='refunded'),
    response(generation_payload={}),response(generation_payload=dict(order_id=7,child_id=9,
        external_user_id='802',channel='telegram',telegram_payment_charge_id='synthetic-charge'))])
def test_invalid_ack_never_retires_receipt(tmp_path,bad):
    _, inbox = make(tmp_path)
    inbox.capture(message())
    assert asyncio.run(inbox.drain_once(AsyncMock(return_value=bad))) == (0,1)
    assert rows(inbox)[0][:2] == (0,0)
    assert len(inbox.pending(now=float('inf'))) == 1


def test_cancellation_retains_receipt(tmp_path):
    refund,inbox=make(tmp_path)
    inbox.capture(message())
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(inbox.drain_once(AsyncMock(side_effect=asyncio.CancelledError())))
    assert len(PaidReceiptInbox(RefundInbox(refund.path)).pending(now=float('inf'))) == 1


def test_private_context_and_storage_failure(tmp_path):
    refund,inbox=make(tmp_path)
    assert inbox.capture(message(private=False)) is None
    with pytest.raises(ValueError):
        inbox.capture(message(sender=802))
    assert rows(inbox) == []
    refund.path.unlink()
    with pytest.raises(FileNotFoundError):
        inbox.capture(message())
    assert not refund.path.exists()


def test_polling_capture_precedes_offset_and_survives_abandoned_handler(tmp_path):
    from bot.refund_inbox import persist_before_yield
    refund,inbox=make(tmp_path)
    offsets=[]
    async def upstream():
        yield SimpleNamespace(update_id=71,message=message())
        assert len(PaidReceiptInbox(RefundInbox(refund.path)).pending(now=float('inf'))) == 1
        offsets.append(72)
        yield SimpleNamespace(update_id=72,message=SimpleNamespace())
    async def run():
        events=persist_before_yield(upstream(),refund,paid_inbox=inbox)
        try:
            assert (await anext(events)).update_id == 71
            assert offsets == []
            # Never invoke a payment handler; persistence is at the polling seam.
            assert (await anext(events)).update_id == 72
        finally:
            await events.aclose()
    asyncio.run(run())
    assert offsets == [72]
    assert len(PaidReceiptInbox(RefundInbox(refund.path)).pending(now=float('inf'))) == 1


def test_polling_disk_failure_closes_upstream_without_ack(tmp_path):
    from bot.refund_inbox import persist_before_yield
    refund,inbox=make(tmp_path)
    refund.path.unlink()
    offsets=[]
    closed=[]
    async def upstream():
        try:
            yield SimpleNamespace(update_id=71,message=message())
            offsets.append(72)
        finally:
            closed.append(True)
    async def run():
        events=persist_before_yield(upstream(),refund,paid_inbox=inbox)
        with pytest.raises(FileNotFoundError):
            await anext(events)
        with pytest.raises(StopAsyncIteration):
            await anext(events)
    asyncio.run(run())
    assert offsets == [] and closed == [True]
    assert not refund.path.exists()


@pytest.mark.parametrize('bad_order',[8,2147483648,True,0])
def test_refund_ack_for_other_order_does_not_retire_paid_event(tmp_path,bad_order):
    refund, inbox = make(tmp_path)
    refund.enqueue(PAYLOAD)
    inbox.capture(message())
    wrong = AsyncMock(return_value=dict(status='refunded',order_id=bad_order,replayed=True))
    assert asyncio.run(refund.drain_once(wrong,now=float('inf'))) == (0,1)
    assert len(RefundInbox(refund.path).pending(now=float('inf'))) == 1
    assert not refund.delivery_allowed('801')
    assert refund.delivery_allowed('802')
    assert len(PaidReceiptInbox(RefundInbox(refund.path)).pending(now=float('inf'))) == 1
    correct = AsyncMock(return_value=dict(status='refunded',order_id=7,replayed=True))
    assert asyncio.run(refund.drain_once(correct,now=float('inf'))) == (1,0)
    assert refund.pending(now=float('inf')) == []
    assert inbox.pending(now=float('inf')) == []
    assert rows(inbox) == [(0,1,'')]


def test_unknown_invoice_cannot_be_retired_by_refund_ack(tmp_path):
    refund, inbox = make(tmp_path)
    legacy = {**PAYLOAD,'invoice_payload':'unknown-invoice'}
    refund.enqueue(legacy)
    inbox.enqueue(legacy)
    ack = AsyncMock(return_value=dict(status='refunded',order_id=7,replayed=False))
    assert asyncio.run(refund.drain_once(ack,now=float('inf'))) == (0,1)
    assert len(refund.pending(now=float('inf'))) == 1
    assert len(inbox.pending(now=float('inf'))) == 1
