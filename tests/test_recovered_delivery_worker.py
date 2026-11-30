import ast
import asyncio
import hashlib
import re
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pypdf import PdfWriter

SOURCE = Path(__file__).resolve().parents[1] / 'bot' / 'bot.py'


def load_handlers(**overrides):
    names = {'_send_pdf', '_dispatch_recovered_page', '_recovered_delivery_loop', '_run_bot'}
    ctx = dict(Message=object, hashlib=hashlib, re=re, asyncio=asyncio,
               dp=SimpleNamespace(refund_inbox=None, refund_inbox_required=False),
               kb_after_story=lambda url, episode, name, story: ('book-actions', story),
               BufferedInputFile=lambda content, filename: SimpleNamespace(content=content, filename=filename))
    ctx.update(overrides)
    nodes = [n for n in ast.parse(SOURCE.read_text(encoding='utf-8')).body
             if isinstance(n, ast.AsyncFunctionDef) and n.name in names]
    assert {n.name for n in nodes} == names
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(SOURCE), 'exec'), ctx)
    return ctx


@pytest.mark.parametrize('case', ['ok', 'stale', 'changed', 'timeout', 'wrong_receipt',
                                  'ack_timeout', 'ack_retry', 'bad_recipient', 'bad_digest',
                                  'invalid_page', 'cursor_only', 'wrong_claim'])
def test_recovered_dispatch(case):
    # Synthetic transport and authenticated API doubles. No external traffic.
    pdf = BytesIO(); writer = PdfWriter(); writer.add_blank_page(width=100, height=100); writer.write(pdf)
    content = pdf.getvalue(); digest = hashlib.sha256(content).hexdigest()
    item = dict(order_id=3, story_id=4, episode_number=1, recipient='101',
                pdf_url='/files/stories/fixture.pdf', pdf_sha256=digest)
    if case == 'bad_recipient': item['recipient'] = '-101'
    if case == 'bad_digest': item['pdf_sha256'] = 'bad'
    calls = []; reserved = False; ack_count = 0

    async def api(endpoint, payload):
        nonlocal reserved, ack_count
        calls.append(endpoint)
        if endpoint == 'delivery/pending':
            assert payload == {'after_story_id': 0}
            return dict(candidates=[] if case == 'cursor_only' else [item],
                        next_after_story_id=12 if case == 'cursor_only' else 0 if case == 'invalid_page' else None)
        if endpoint == 'delivery/reserve-recovered':
            assert payload == dict(order_id=3, story_id=4, external_user_id='101', expected_sha256=digest)
            if reserved or case == 'stale': return {'reservation': None}
            reserved = True
            return {'reservation': dict(order_id=3, story_id=4, recipient='999' if case == 'wrong_claim' else '101',
                                        pdf_url=item['pdf_url'], pdf_sha256=digest, token='a'*32)}
        assert endpoint == 'delivery/acknowledge'
        assert payload == dict(order_id=3, token='a'*32, message_id=17)
        ack_count += 1
        if case == 'ack_timeout' or (case == 'ack_retry' and ack_count == 1): raise TimeoutError()
        return {'acknowledged': True}

    async def send(**kwargs):
        assert kwargs['chat_id'] == 101
        assert kwargs['reply_markup'] == ('book-actions', 4)
        assert kwargs['document'].content == content
        if case == 'timeout': raise TimeoutError()
        return SimpleNamespace(chat=SimpleNamespace(type='private', id=999 if case == 'wrong_receipt' else 101),
                               message_id=17, document=SimpleNamespace(file_name=kwargs['document'].filename,
                               file_size=len(content), file_id='synthetic'))

    transport = SimpleNamespace(send_document=AsyncMock(side_effect=send))
    download = AsyncMock(return_value=('fixture.pdf', content + b'x' if case == 'changed' else content))
    ctx = load_handlers(_checkout_request=api, _download_private_media=download)
    dispatch = ctx['_dispatch_recovered_page']
    if case == 'invalid_page':
        with pytest.raises(ValueError): asyncio.run(dispatch(transport))
    else:
        assert asyncio.run(dispatch(transport)) == (12 if case == 'cursor_only' else 0)
        # Recreate the handlers to mimic a restart; the API reservation remains.
        ctx = load_handlers(_checkout_request=api, _download_private_media=download)
        asyncio.run(ctx['_dispatch_recovered_page'](transport))
    assert transport.send_document.await_count == int(case in {'ok','timeout','wrong_receipt','ack_timeout','ack_retry'})
    assert ack_count == (2 if case in {'ack_timeout','ack_retry'} else int(case == 'ok'))
    assert 'delivery/reserve' not in calls
    if case in {'bad_recipient','bad_digest','invalid_page','cursor_only'}: download.assert_not_awaited()
    if case == 'changed': assert 'delivery/reserve-recovered' not in calls

@pytest.mark.parametrize('case', ['pending', 'restart_backoff', 'during_download',
                                  'during_reserve', 'other_family', 'manual_pending',
                                  'manual_during_download', 'missing_db', 'required_missing'])
def test_local_refund_gate_on_real_pdf_handler(case, tmp_path):
    from bot.refund_inbox import RefundInbox

    path = tmp_path / 'private' / 'refunds.sqlite3'
    inbox = RefundInbox(path)
    payload = dict(invoice_payload='synthetic-invoice', external_user_id='101',
                   currency='XTR', total_amount=150, telegram_payment_charge_id='synthetic-charge')
    if case in {'pending', 'restart_backoff', 'manual_pending', 'other_family'}:
        inbox.enqueue({**payload, 'external_user_id': '102'} if case == 'other_family' else payload)
    if case == 'restart_backoff':
        assert asyncio.run(inbox.drain_once(AsyncMock(side_effect=TimeoutError()))) == (0, 1)
        inbox = RefundInbox(path)
        # Backoff must not open delivery even if no receipt is currently due.
        assert inbox.pending(now=0) == []
    if case == 'missing_db':
        path.unlink()

    buf = BytesIO(); writer = PdfWriter(); writer.add_blank_page(width=100, height=100); writer.write(buf)
    content = buf.getvalue(); digest = hashlib.sha256(content).hexdigest()
    locator = '/files/stories/fixture.pdf'
    manual = case.startswith('manual_')
    calls = []

    async def download(*args):
        if case in {'during_download', 'manual_during_download'}:
            inbox.enqueue(payload)
        return 'fixture.pdf', content

    async def api(endpoint, data):
        calls.append(endpoint)
        if endpoint == 'delivery/reserve-recovered':
            if case == 'during_reserve':
                inbox.enqueue(payload)
            return {'reservation': dict(order_id=3, story_id=4, recipient='101',
                                        pdf_url=locator, pdf_sha256=digest, token='a'*32)}
        assert endpoint == 'delivery/acknowledge'
        return {'acknowledged': True}

    async def send(**kwargs):
        return SimpleNamespace(chat=SimpleNamespace(type='private', id=101), message_id=17,
                               document=SimpleNamespace(file_name=kwargs['document'].filename,
                               file_size=len(content), file_id='synthetic'))

    target = SimpleNamespace(chat=SimpleNamespace(type='private', id=101),
                             answer_document=AsyncMock(side_effect=send))
    loader = load_handlers(dp=SimpleNamespace(refund_inbox=None if case == 'required_missing' else inbox,
                                              refund_inbox_required=True),
                           _checkout_request=api, _download_private_media=download)
    result = asyncio.run(loader['_send_pdf'](target, locator, 1, expected_sha256=digest,
                         automatic_order=None if manual else (3, 4, '101'), recovered=not manual))
    assert result is (case == 'other_family')
    assert target.answer_document.await_count == int(case == 'other_family')
    assert calls == (['delivery/reserve-recovered', 'delivery/acknowledge'] if case == 'other_family'
                     else ['delivery/reserve-recovered'] if case == 'during_reserve' else [])

@pytest.mark.parametrize('case', ['reconciled_during_reserve', 'reconciled_during_download',
                                  'manual_stale_before_entry', 'manual_during_reauthorization',
                                  'manual_valid', 'other_family_reconciled', 'shutdown',
                                  'write_failure_latched'])
def test_inflight_refund_ticket_and_manual_reauthorization(case, tmp_path):
    from bot.refund_inbox import RefundInbox

    path = tmp_path / 'private' / 'refunds.sqlite3'
    inbox = RefundInbox(path)
    dispatcher = SimpleNamespace(refund_inbox=inbox, refund_inbox_required=True)
    payload = dict(invoice_payload='synthetic-invoice', external_user_id='101',
                   currency='XTR', total_amount=150, telegram_payment_charge_id='synthetic-charge')
    manual = case.startswith('manual_') or case == 'reconciled_during_download'
    buf = BytesIO(); writer = PdfWriter(); writer.add_blank_page(width=100, height=100); writer.write(buf)
    content = buf.getvalue(); digest = hashlib.sha256(content).hexdigest()
    locator = '/files/stories/fixture.pdf'
    calls = []

    async def reconcile(owner='101'):
        inbox.enqueue({**payload, 'external_user_id': owner})
        assert await inbox.drain_once(AsyncMock(return_value={
            'status': 'refunded', 'order_id': 3, 'replayed': False,
        })) == (1, 0)
        assert inbox.delivery_allowed(owner)  # no unresolved receipt remains

    async def download(*args):
        if case == 'reconciled_during_download':
            await reconcile()
        if case == 'shutdown':
            dispatcher.refund_inbox = None
        if case == 'write_failure_latched':
            # Simulate storage failure then restore the file within the same process.
            moved = path.with_suffix('.bak')
            path.rename(moved)
            with pytest.raises(FileNotFoundError):
                inbox.enqueue(payload)
            moved.rename(path)
        return 'fixture.pdf', content

    async def api(endpoint, data):
        calls.append(endpoint)
        if endpoint == 'library/4':
            assert data == {'external_user_id': '101'}
            if case == 'manual_stale_before_entry':
                raise PermissionError('synthetic refunded order no longer authorized')
            if case == 'manual_during_reauthorization':
                await reconcile()
            return dict(pdf_url=locator, pdf_sha256=digest, episode_number=1)
        if endpoint == 'delivery/reserve':
            if case == 'reconciled_during_reserve':
                await reconcile()
            if case == 'other_family_reconciled':
                await reconcile('102')
            return {'reservation': dict(order_id=3, story_id=4, recipient='101',
                                        pdf_url=locator, pdf_sha256=digest, token='a'*32)}
        assert endpoint == 'delivery/acknowledge'
        return {'acknowledged': True}

    async def send(**kwargs):
        return SimpleNamespace(chat=SimpleNamespace(type='private', id=101), message_id=17,
                               document=SimpleNamespace(file_name=kwargs['document'].filename,
                               file_size=len(content), file_id='synthetic'))

    target = SimpleNamespace(chat=SimpleNamespace(type='private', id=101),
                             answer_document=AsyncMock(side_effect=send))
    loader = load_handlers(dp=dispatcher, _checkout_request=api, _download_private_media=download)

    async def run():
        if case == 'manual_stale_before_entry':
            await reconcile()
        return await loader['_send_pdf'](target, locator, 1, expected_sha256=digest,
                          automatic_order=None if manual else (3, 4, '101'),
                          choices_for_story=4 if manual else None)

    assert asyncio.run(run()) is (case in {'manual_valid', 'other_family_reconciled'})
    assert target.answer_document.await_count == int(case in {'manual_valid', 'other_family_reconciled'})
    expected = {
        'reconciled_during_reserve': ['delivery/reserve'],
        'reconciled_during_download': [],
        'manual_stale_before_entry': ['library/4'],
        'manual_during_reauthorization': ['library/4'],
        'manual_valid': ['library/4'],
        'other_family_reconciled': ['delivery/reserve', 'delivery/acknowledge'],
        'shutdown': [],
        'write_failure_latched': [],
    }
    assert calls == expected[case]
