import asyncio
import importlib
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest


def load(monkeypatch):
    monkeypatch.setenv('TELEGRAM_BOT_TOKEN','123456789:SYNTHETIC_TEST_ONLY')
    module = importlib.import_module('bot.bot')
    monkeypatch.setattr(module,'BACKEND_INTERNAL_TOKEN','a'*32)
    monkeypatch.setattr(module,'BACKEND_URL','http://synthetic.invalid/')
    return module


@pytest.mark.parametrize('mode',['new','continue'])
def test_headless_recovery_posts_exact_snapshot_without_telegram_message(monkeypatch,mode):
    module=load(monkeypatch)
    transport=AsyncMock(side_effect=AssertionError('unexpected Telegram call'))
    monkeypatch.setattr(module.bot.session,'make_request',transport)
    http=AsyncMock(); response=MagicMock(); http.post.return_value=response
    ctx=AsyncMock(); ctx.__aenter__.return_value=http
    monkeypatch.setattr(module.httpx,'AsyncClient',lambda **kwargs:ctx)
    data=dict(order_id=7, child_id=9, external_user_id='801',channel='telegram',
              telegram_payment_charge_id='synthetic',story_mode=mode,
              source_story_id=21 if mode=='continue' else None,resume_unstarted_only=True)
    asyncio.run(module._recover_unstarted_order(data,None,lambda:True))
    http.post.assert_awaited_once_with('http://synthetic.invalid/api/story/generate',json=data,
                                      headers={'X-Legend-Internal-Key':'a'*32})
    response.raise_for_status.assert_called_once(); transport.assert_not_awaited()


def test_refund_after_photo_io_prevents_http(monkeypatch):
    module=load(monkeypatch); allowed=True
    async def download(*args):
        nonlocal allowed
        allowed=False
        return BytesIO(b'synthetic')
    monkeypatch.setattr(module.bot,'get_file',AsyncMock(return_value=SimpleNamespace(file_path='synthetic')))
    monkeypatch.setattr(module.bot,'download_file',download)
    http=MagicMock(side_effect=AssertionError('unexpected backend request'))
    monkeypatch.setattr(module.httpx,'AsyncClient',http)
    asyncio.run(module._recover_unstarted_order({'resume_unstarted_only':True},'synthetic-photo',lambda:allowed))
    http.assert_not_called()


def test_missing_recovery_flag_does_not_make_backend_request(monkeypatch):
    module=load(monkeypatch)
    http=MagicMock(side_effect=AssertionError('unexpected backend request'))
    monkeypatch.setattr(module.httpx,'AsyncClient',http)
    asyncio.run(module._recover_unstarted_order({},None,lambda:True))
    http.assert_not_called()


@pytest.mark.parametrize('production,delivery,expected',[(False,False,False),(True,False,False),
                                                       (False,True,False),(True,True,True)])
def test_startup_recovery_requires_both_explicit_flags(monkeypatch,tmp_path,production,delivery,expected):
    module=load(monkeypatch)
    # Startup deliberately leaves the production dispatcher fail-closed after
    # shutdown. Restore its singleton state at test teardown, not in product code.
    for field in ('refund_inbox', 'paid_inbox', 'refund_inbox_required'):
        monkeypatch.setattr(module.dp, field, getattr(module.dp, field))
    monkeypatch.setenv('LEGENDKIDS_REFUND_INBOX_PATH',str(tmp_path/'private'/'events.sqlite3'))
    monkeypatch.setenv('LEGENDKIDS_AUTO_RECOVERY_PRODUCTION','1' if production else '0')
    monkeypatch.setenv('LEGENDKIDS_AUTO_RECOVERY_DELIVERY','1' if delivery else '0')
    seen=[]
    async def scenario():
        started=asyncio.Event()
        async def paid_loop(inbox,recovery=None):
            seen.append(recovery is not None); started.set(); await asyncio.Future()
        async def wait(*args): await asyncio.Future()
        async def polling(*args): await started.wait()
        monkeypatch.setattr(module,'_paid_reconciliation_loop',paid_loop)
        monkeypatch.setattr(module,'_refund_reconciliation_loop',wait)
        monkeypatch.setattr(module,'_recovered_delivery_loop',wait)
        monkeypatch.setattr(module.dp,'start_polling',polling)
        await module._run_bot()
        assert module.dp.refund_inbox_required is True
        assert module.dp.refund_inbox is None and module.dp.paid_inbox is None
    asyncio.run(scenario()); assert seen==[expected]
