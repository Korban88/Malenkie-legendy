"""Offline regression for bot inboxes at 1b9da239. API and production are doubles."""
import asyncio
import subprocess
import sys
from pathlib import Path

import pytest
from bot.paid_inbox import PaidReceiptInbox, ProductionRecovery
from bot.refund_inbox import RefundInbox


def payment(order):
    return dict(invoice_payload=f'lk1:{order}:'+'a'*32, external_user_id='801',
                currency='XTR', total_amount=150, telegram_payment_charge_id=f'test-charge-{order}')


def receipt(payload, ready=None):
    order = int(payload['invoice_payload'].split(':')[1])
    mode, source = {7: ('continue', 21), 8: ('continue', 22), 9: ('new', None)}[order]
    return dict(status='paid', order_id=order, child_id=9, replayed=True,
                ready_story_id=ready, production_recovery_eligible=ready is None,
                generation_payload=dict(order_id=order, child_id=9,
                    external_user_id=payload['external_user_id'], channel='telegram',
                    telegram_payment_charge_id=payload['telegram_payment_charge_id'],
                    story_mode=mode, source_story_id=source, photo_enabled=False, photo_consent=False),
                photo_file_id=None)


@pytest.mark.parametrize('refund_stage', ['before_restart', 'after_restart'])
def test_refund_one_branch_and_recover_other_branches_after_process_exit(tmp_path, refund_stage):
    path = tmp_path / 'private' / 'events.sqlite3'
    # Separate interpreter really exits after the three receipts are persisted and
    # acknowledged. There is deliberately no production worker in that process.
    script = '''
import asyncio, os, runpy, sys
namespace = runpy.run_path(sys.argv[3])
payment, receipt = namespace["payment"], namespace["receipt"]
from bot.refund_inbox import RefundInbox
from bot.paid_inbox import PaidReceiptInbox
refund = RefundInbox(sys.argv[1]); inbox = PaidReceiptInbox(refund)
for order in (7,8,9):
    inbox.enqueue(payment(order))
async def request(endpoint, payload):
    assert endpoint == 'receipts'
    return receipt(payload)
assert asyncio.run(inbox.drain_once(request, now=float('inf'))) == (3,0)
if sys.argv[2] == 'before_restart':
    refund.enqueue(payment(7))
os._exit(73)
'''
    proc = subprocess.run([sys.executable, '-c', script, str(path), refund_stage, str(Path(__file__).resolve())],
                          cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=15)
    assert proc.returncode == 73, proc.stderr.decode()
    refund = RefundInbox(path); inbox = PaidReceiptInbox(refund)
    with refund.db() as conn:
        assert conn.execute('select registered,done from paid_inbox').fetchall() == [(1,0)]*3
    if refund_stage == 'after_restart':
        refund.enqueue(payment(7))
    seen = []
    ready = {}

    async def api(endpoint, payload):
        order = int(payload['invoice_payload'].split(':')[1])
        if endpoint == 'refund-receipts':
            assert order == 7
            return dict(status='refunded', order_id=order, replayed=True)
        assert endpoint == 'receipts'
        return receipt(payload, ready.get(order))

    async def produce(data, photo, allowed):
        assert allowed() and photo is None and data['resume_unstarted_only'] is True
        order = data['order_id']
        assert order not in ready and order != 7
        seen.append((order, data['story_mode'], data['source_story_id'], data['child_id']))
        ready[order] = 100 + order

    async def run():
        worker = ProductionRecovery(refund, produce)
        try:
            # Unreconciled refund conservatively blocks all orders for this family.
            assert await inbox.drain_once(api, now=float('inf'), recovery=worker) == (3,0)
            assert worker.task is None
            assert await refund.drain_once(api, now=float('inf')) == (1,0)
            assert refund.pending(now=float('inf')) == []
            assert len(inbox.pending(now=float('inf'))) == 2
            # Duplicated old refund/payment events must not resurrect the retired order.
            refund.enqueue(payment(7)); inbox.enqueue(payment(7))
            assert len(inbox.pending(now=float('inf'))) == 2
            for _ in range(4):
                await inbox.drain_once(api, now=float('inf'), recovery=worker)
                if worker.task is not None:
                    await worker.task
            assert inbox.pending(now=float('inf')) == []
            assert set(seen) == {(8,'continue',22,9),(9,'new',None,9)}
            assert len(seen) == 2
            with refund.db() as conn:
                assert conn.execute('select registered,done,payload from paid_inbox').fetchall() == [(1,1,'')]*3
        finally:
            await worker.close()
    asyncio.run(run())
    # Fresh process state does not expose or resurrect the three retired receipts.
    assert PaidReceiptInbox(RefundInbox(path)).pending(now=float('inf')) == []
