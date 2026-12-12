import asyncio
from unittest.mock import AsyncMock

import pytest
from bot.paid_inbox import PaidReceiptInbox, ProductionRecovery
from bot.refund_inbox import RefundInbox


def payment(order=7, owner='801'):
    return dict(invoice_payload=f'lk1:{order}:'+'a'*32, external_user_id=owner,
                currency='XTR', total_amount=150, telegram_payment_charge_id=f'synthetic-{order}')


def receipt(p, **changes):
    order = int(p['invoice_payload'].split(':')[1])
    data = dict(order_id=order, child_id=9, external_user_id=p['external_user_id'],
                telegram_payment_charge_id=p['telegram_payment_charge_id'], channel='telegram',
                story_mode='continue', source_story_id=21, photo_enabled=False, photo_consent=False)
    result = dict(status='paid', order_id=order, child_id=9, replayed=True, ready_story_id=None,
                  production_recovery_eligible=True, generation_payload=data, photo_file_id=None)
    result.update(changes)
    return result


def storage(tmp_path):
    refund = RefundInbox(tmp_path/'private'/'events.sqlite3')
    return refund, PaidReceiptInbox(refund)


def test_default_is_receipt_only(tmp_path):
    _, inbox = storage(tmp_path)
    p = payment(); inbox.enqueue(p)
    api = AsyncMock(return_value=receipt(p))
    assert asyncio.run(inbox.drain_once(api)) == (1, 0)
    api.assert_awaited_once_with('receipts', p)


def test_after_restart_offer_has_durable_payment_and_exact_series(tmp_path):
    refund, inbox = storage(tmp_path)
    p = payment(); inbox.enqueue(p)
    inbox = PaidReceiptInbox(RefundInbox(refund.path))
    seen = []
    async def generate(data, photo, allowed):
        with inbox.storage.db() as conn:
            assert conn.execute('SELECT registered,done FROM paid_inbox').fetchone() == (1,0)
        assert allowed() and photo is None
        seen.append(data)
    async def run():
        worker = ProductionRecovery(inbox.storage, generate)
        assert await inbox.drain_once(AsyncMock(return_value=receipt(p)), recovery=worker) == (1,0)
        await worker.task
        await worker.close()
    asyncio.run(run())
    assert seen == [{**receipt(p)['generation_payload'], 'resume_unstarted_only': True}]
    assert len(inbox.pending(now=float('inf'))) == 1


@pytest.mark.parametrize('case', ['false','missing','truthy','ready','pdf','no_choice','wrong_source',
                                  'new_with_source','foreign','photo_without_consent','photo_without_reference'])
def test_ineligible_receipt_never_offers_production(tmp_path,case):
    refund,inbox=storage(tmp_path)
    p=payment(); inbox.enqueue(p)
    response=receipt(p); data=response['generation_payload']
    if case=='false': response['production_recovery_eligible']=False
    if case=='missing': response.pop('production_recovery_eligible')
    if case=='truthy': response['production_recovery_eligible']=1
    if case=='ready': response['ready_story_id']=35
    if case=='pdf': data['resume_pdf_only']=True
    if case=='no_choice': data.pop('story_mode')
    if case=='wrong_source': data['source_story_id']=True
    if case=='new_with_source': data['story_mode']='new'
    if case=='foreign': data['external_user_id']='802'
    if case=='photo_without_consent': data['photo_enabled']=True; response['photo_file_id']='synthetic'
    if case=='photo_without_reference': data.update(photo_enabled=True, photo_consent=True)
    async def run():
        generate=AsyncMock(); worker=ProductionRecovery(refund,generate)
        assert await inbox.drain_once(AsyncMock(return_value=response), recovery=worker)==((0,1) if case=='foreign' else (1,0))
        assert worker.task is None
        generate.assert_not_awaited()
        await worker.close()
    asyncio.run(run())


@pytest.mark.parametrize('when', ['before','during','reconciled_during'])
def test_refund_blocks_recovery_but_not_receipt_registration(tmp_path,when):
    refund,inbox=storage(tmp_path)
    p=payment(); inbox.enqueue(p)
    if when=='before': refund.enqueue(p)
    async def api(*args):
        if when!='before': refund.enqueue(p)
        if when=='reconciled_during':
            await refund.drain_once(AsyncMock(return_value=dict(status='refunded',order_id=7,replayed=True)))
        return receipt(p)
    async def run():
        generate=AsyncMock(); worker=ProductionRecovery(refund,generate)
        assert await inbox.drain_once(api,recovery=worker)==(1,0)
        assert worker.task is None
        generate.assert_not_awaited()
        await worker.close()
    asyncio.run(run())


def test_other_family_not_blocked_and_only_one_attempt_in_flight(tmp_path):
    refund,inbox=storage(tmp_path)
    refund.enqueue(payment(8,'802'))
    p=payment(); second=payment(9,'803'); inbox.enqueue(p); inbox.enqueue(second)
    started=asyncio.Event(); release=asyncio.Event(); seen=[]
    async def generate(data,photo,allowed):
        assert allowed(); seen.append(data['order_id']); started.set(); await release.wait()
    async def api(endpoint,paid): return receipt(paid)
    async def run():
        worker=ProductionRecovery(refund,generate)
        assert await inbox.drain_once(api,recovery=worker)==(2,0)
        await started.wait(); assert len(seen)==1
        assert await inbox.drain_once(api,now=float('inf'),recovery=worker)==(2,0)
        assert len(seen)==1
        release.set(); await worker.task; await worker.close()
    asyncio.run(run())
    assert len(inbox.pending(now=float('inf')))==2


def test_guard_after_photo_download_invalidated_by_refund(tmp_path):
    refund,inbox=storage(tmp_path); p=payment(); inbox.enqueue(p)
    r=receipt(p); r['generation_payload'].update(photo_enabled=True,photo_consent=True); r['photo_file_id']='synthetic-photo'
    provider=AsyncMock()
    async def generate(data,photo,allowed):
        assert photo=='synthetic-photo' and allowed()
        refund.enqueue(p)
        await refund.drain_once(AsyncMock(return_value=dict(status='refunded',order_id=7,replayed=True)))
        if allowed(): await provider(data)
    async def run():
        worker=ProductionRecovery(refund,generate)
        assert await inbox.drain_once(AsyncMock(return_value=r),recovery=worker)==(1,0)
        await worker.task; await worker.close()
    asyncio.run(run()); provider.assert_not_awaited(); assert inbox.pending(now=float('inf'))==[]


def test_cancellation_keeps_receipt_for_fresh_server_decision(tmp_path):
    refund,inbox=storage(tmp_path); p=payment(); inbox.enqueue(p)
    entered=asyncio.Event()
    async def generate(*args): entered.set(); await asyncio.Future()
    async def run():
        worker=ProductionRecovery(refund,generate)
        assert await inbox.drain_once(AsyncMock(return_value=receipt(p)),recovery=worker)==(1,0)
        await entered.wait(); await worker.close(); assert worker.task.cancelled()
    asyncio.run(run()); assert len(PaidReceiptInbox(RefundInbox(refund.path)).pending(now=float('inf')))==1
