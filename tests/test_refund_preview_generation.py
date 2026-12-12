"""Synthetic regression tests for refund boundaries around paid PDF previews."""
import ast, asyncio, hashlib, re
from pathlib import Path
from types import SimpleNamespace as NS
import httpx, pytest
from bot.refund_inbox import RefundInbox, canonical

SOURCE = Path(__file__).resolve().parents[1] / "bot" / "bot.py"

class TelegramAPIError(Exception):
    pass

@pytest.mark.parametrize('case', [
    'normal', 'refund_before_send', 'refund_in_ack', 'refund_reconciled_in_ack',
    'refund_during_first_photo', 'refund_during_photo_download', 'different_family',
    'refund_reconciled_in_library', 'inbox_replaced_in_ack', 'inbox_deleted_in_ack',
])
def test_refund_preview_generation(tmp_path, case):
    inbox = RefundInbox(tmp_path/'private'/'refund.sqlite')
    payload = {'invoice_payload':'lk1:3:'+('a'*32),
               'external_user_id':'102' if case=='different_family' else '101',
               'currency':'XTR', 'total_amount':10,
               'telegram_payment_charge_id':'synthetic-charge'}
    events = []
    receipt = []
    state_data = {'order_id':3}
    content = b'%PDF synthetic fixture bytes'
    digest = hashlib.sha256(content).hexdigest()
    old_ticket = inbox.delivery_ticket('101')

    def refund(reconciled=False):
        key = inbox.enqueue(payload)
        events.append(('refund', payload['external_user_id']))
        if reconciled:
            inbox.acknowledge(key, canonical(payload))
            events.append(('reconciled',''))

    class State:
        async def get_data(self):
            return dict(state_data)
        async def clear(self):
            state_data.clear()

    class Msg:
        from_user = NS(id=101)
        chat = NS(type='private', id=101)
        async def answer_document(self, document, caption, **kw):
            events.append(('pdf',''))
            return NS(chat=NS(type='private', id=101), message_id=99,
                      document=NS(file_name=document.filename, file_size=len(content), file_id='synthetic'))
        async def answer(self, text, **kw):
            events.append(('text',text))
        async def answer_photo(self, **kw):
            events.append(('photo',''))
            if case=='refund_during_first_photo' and sum(k=='photo' for k,v in events)==1:
                refund()

    async def api(path, p):
        if path=='library/9':
            if case=='refund_reconciled_in_library':
                refund(True)
            return {'pdf_url':'synthetic.pdf','pdf_sha256':digest,'episode_number':1}
        if path=='delivery/reserve':
            if case=='refund_before_send':
                refund()
            return {'reservation':{'order_id':3,'story_id':9,'recipient':'101',
                    'pdf_url':'synthetic.pdf','pdf_sha256':digest,'token':'a'*32}}
        if path=='delivery/acknowledge':
            receipt.append(p)
            if case=='inbox_replaced_in_ack':
                events.append(('refund','inbox replaced'))
                ns['dp'].refund_inbox=RefundInbox(tmp_path/'other'/'refund.sqlite')
            if case=='inbox_deleted_in_ack':
                events.append(('refund','inbox lost'))
                inbox.path.unlink()
            if case in ('refund_in_ack','refund_reconciled_in_ack','different_family'):
                refund(case=='refund_reconciled_in_ack')
            return {'acknowledged':True}
        raise AssertionError(path)

    async def download(url, scope):
        if scope=='images' and case=='refund_during_photo_download' and url=='image0':
            refund()
        return 'fixture',content

    names = {'_send_pdf','kb_after_story','_deliver_generated_book','_send_image'}
    nodes = [n for n in ast.parse(SOURCE.read_text(encoding='utf-8')).body
             if getattr(n,'name',None) in names]
    ns = dict(Message=Msg, FSMContext=State, InlineKeyboardMarkup=NS, InlineKeyboardButton=NS,
              BufferedInputFile=lambda content,filename:NS(content=content,filename=filename),
              dp=NS(refund_inbox=inbox,refund_inbox_required=True),
              hashlib=hashlib,re=re,httpx=httpx,TelegramAPIError=TelegramAPIError,
              _download_private_media=download,_checkout_request=api,_genitive=lambda s:s)
    exec(compile(ast.Module(body=nodes,type_ignores=[]),'bot/bot.py','exec'),ns)
    result = dict(status='ready',pdf_url='synthetic.pdf',story_id=9,episode_number=1,
                  story_text='\n'.join(f'Глава {i}.\nСинтетическая сцена {i}.' for i in range(1,5)),
                  images_urls=[f'image{i}' for i in range(5)],title='Тест',next_hook='Вопрос')
    asyncio.run(ns['_deliver_generated_book'](Msg(),State(),{'external_user_id':'101','order_id':3},result))
    if case in ('refund_before_send','refund_reconciled_in_library'):
        assert not receipt and not any(k in ('pdf','photo','text') for k,v in events)
        return
    assert len(receipt)==1 and sum(k=='pdf' for k,v in events)==1
    if case in ('normal','different_family'):
        assert inbox.delivery_allowed('101',ticket=old_ticket)
        assert sum(k=='photo' for k,v in events)==5
        assert len([e for e in events if e[0] in ('pdf','photo','text')]) <= 14
        return
    if case!='inbox_replaced_in_ack':
        assert not inbox.delivery_allowed('101',ticket=old_ticket)
    if case=='refund_reconciled_in_ack':
        assert inbox.delivery_allowed('101')
    tail = events[next(i for i,e in enumerate(events) if e[0]=='refund')+1:]
    assert not any(k in ('photo','text','pdf') for k,v in tail), 'New send after refund/pause'
