"""Exercise returning buyers through real Telegram dispatch, checkout, generation and PDF delivery."""

import asyncio
import importlib
import io
import json
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from aiogram.types import CallbackQuery, Chat, Document, Message, PreCheckoutQuery, RefundedPayment, SuccessfulPayment, Update
from aiogram.types import User as TelegramUser
from PIL import Image
from pypdf import PdfReader
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.app import book_release, private_media
from backend.app.config import get_settings
from backend.app.db import Base, get_db
from backend.app.models import Child, Order, Story
from backend.app.routers.delivery import delivery_sessions
from backend.app.services import pdf_service, story_service
from test_family_library import books_dir, engine, family, illustrated_pdf, purchase


@pytest.mark.parametrize('refund_after_continuation', [False, True])
@pytest.mark.parametrize('recover_continuation', [False, True])
def test_parent_can_continue_an_exact_book_or_start_over_after_payment(
        engine, books_dir, tmp_path, monkeypatch, refund_after_continuation, recover_continuation):
    images_dir = tmp_path / 'images'
    images_dir.mkdir()
    key = 'only-for-the-in-process-series-test-' + 'x' * 32
    for name, value in {'BACKEND_INTERNAL_TOKEN': key, 'PUBLIC_BASE_URL': 'https://example.invalid',
                        'IMAGES_DIR': str(images_dir), 'TELEGRAM_BOT_TOKEN': '123456789:TEST_ONLY_NOT_A_REAL_TOKEN'}.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    settings = get_settings()
    with patch.object(Base.metadata, 'create_all'):
        main = importlib.import_module('backend.app.main')
    for module in (main, pdf_service):
        monkeypatch.setattr(module, 'settings', settings)
    for module in (book_release, private_media, story_service):
        monkeypatch.setattr(module, 'get_settings', lambda: settings)

    def session():
        with Session(engine) as db:
            yield db

    monkeypatch.setitem(main.app.dependency_overrides, get_db, session)
    monkeypatch.setitem(main.app.dependency_overrides, delivery_sessions, lambda: lambda: Session(engine))
    source_pdf = illustrated_pdf()
    with Session(engine) as db:
        parent, child = family(db, 701)
        child.name, child.gender = 'Ася', 'female'
        child.parent_note = 'В прежней истории искали синюю коробку.'
        second_child = Child(user_id=parent.id, name='Ян', age=5, gender='male')
        db.add(second_child)
        other_parent, other_child = family(db, 702)
        ids = []
        for owner, who, title, goal in [(parent, child, 'Мостик', 'fear'), (parent, child, 'Почта', 'friendship'),
                                         (parent, second_child, 'Поезд', 'creativity'),
                                         (other_parent, other_child, 'Качели', 'confidence')]:
            book = purchase(db, owner, who, title)
            order = db.get(Order, book.order_id)
            book.episode_number = 1
            book.story_text = f'{title}. Мастер закрепил красную ленточку.'
            book.next_hook = f'{title}: кто перенёс колокольчик?'
            book.recap, book.memory = [f'Вчера: {title}'], {'landmark': title}
            story_service._paid_questionnaire(order, who, {'purpose': goal, 'style': 'adventure',
                                                          'favorite_animal': 'крот', 'parent_note': 'Прочитаем ' + title})
            (books_dir / book.pdf_url.rsplit('/', 1)[1]).write_bytes(source_pdf)
            ids.append(book.id)
        child_id = child.id
        db.commit()
    bridge, post, sibling, stranger = ids

    generations = []

    def synthetic_story(payload):
        generations.append(payload)
        paragraphs = ['Глава 1. Тропинка\nАся пошла к мосту.', 'Глава 2. Крот\nУ моста ждал крот.',
                      'Глава 3. Доска\nАся подала кроту доску.', 'Глава 4. Берег\nТеперь крот мог пройти домой.']
        return {'title': 'Две дощечки', 'story_text': '\n\n'.join(paragraphs), 'image_prompts': ['scene'] * 5,
                'recap': ['Крот перебрался домой.'], 'memory': {'friend': 'крот'}, 'next_hook': 'Кто стучит под мостом?'}

    def synthetic_images(**kwargs):
        result = []
        for slot in range(kwargs['count']):
            filename = uuid.uuid4().hex + '.png'
            Image.new('RGB', (960, 540), (20 + 35 * slot, 45, 145)).save(images_dir / filename)
            result.append('https://example.invalid/files/images/' + filename)
        return result, None

    monkeypatch.setattr(story_service, 'generate_story_payload', synthetic_story)
    monkeypatch.setattr(story_service, 'generate_images', synthetic_images)
    bot = importlib.import_module('bot.bot')
    monkeypatch.setattr(bot, 'BACKEND_URL', 'http://series.test')
    monkeypatch.setattr(bot, 'BACKEND_INTERNAL_TOKEN', key)
    monkeypatch.setattr(bot, 'STEP_IMAGES_DIR', tmp_path / 'no-step-images')
    if refund_after_continuation or recover_continuation:
        refund_path = tmp_path / 'private' / 'refunds.sqlite3'
        monkeypatch.setattr(bot.dp, 'refund_inbox', bot.RefundInbox(refund_path))
        monkeypatch.setattr(bot.dp, 'refund_inbox_required', True)
    if recover_continuation:
        monkeypatch.setattr(bot.dp, 'paid_inbox', bot.PaidReceiptInbox(bot.dp.refund_inbox))
    transport = httpx.ASGITransport(app=main.app)
    client = lambda **kwargs: httpx.AsyncClient(transport=transport, **kwargs)
    monkeypatch.setattr(bot, 'httpx', SimpleNamespace(AsyncClient=client, HTTPError=httpx.HTTPError,
                                                    ReadTimeout=httpx.ReadTimeout, HTTPStatusError=httpx.HTTPStatusError))
    account = TelegramUser(id=701, first_name='Parent', is_bot=False)
    service = TelegramUser(id=bot.bot.id, first_name='Synthetic', is_bot=True)
    chat = Chat(id=701, type='private')
    outgoing = []

    def message(sender, **fields):
        return Message(message_id=701, date=datetime.now(timezone.utc), chat=chat, from_user=sender, **fields)

    async def sent(bot_instance, method, **kwargs):
        outgoing.append(method)
        if method.__api_method__ == 'sendDocument':
            assert method.chat_id == account.id
            data = method.document
            return message(service, document=Document(file_id='synthetic-pdf', file_unique_id='unique',
                                                       file_name=data.filename, file_size=len(data.data)))
        return True

    monkeypatch.setattr(bot.bot.session, 'make_request', sent)

    async def dispatch(**fields):
        return await bot.dp.feed_update(bot.bot, Update(update_id=len(outgoing) + 10, **fields))

    async def tap(callback):
        await dispatch(callback_query=CallbackQuery(id='synthetic', from_user=account, chat_instance='series',
                                                   message=message(service, text='Выбор'), data=callback))

    def buttons():
        keyboard = next(method.reply_markup for method in reversed(outgoing) if getattr(method, 'reply_markup', None))
        return [button.callback_data for row in keyboard.inline_keyboard for button in row]

    def of_kind(name):
        return [method for method in outgoing if method.__api_method__ == name]

    async def exercise():
        await dispatch(message=message(account, text='/start'))
        assert {'pick_continue', 'new_story'} <= set(buttons())
        await tap('pick_continue')
        options = buttons()
        assert all(f'continue:{identifier}' in options for identifier in (bridge, post, sibling))
        assert f'continue:{stranger}' not in options
        # A guessed callback to another family's real book cannot create an order.
        await tap(f'continue:{stranger}')
        assert 'Не удалось открыть анкету' in of_kind('sendMessage')[-1].text
        assert not of_kind('sendInvoice')
        for mode, source in [('continue', bridge), ('new', post)]:
            if mode == 'new':
                await tap('new_story')
                assert f'new_from:{source}' in buttons()
            await tap(f'{"continue" if mode == "continue" else "new_from"}:{source}')
            prefix = f'edit:{mode}:{source}:' if mode == 'continue' else f'keep:{mode}:{source}:'
            confirm = next(code for code in buttons() if code.startswith(prefix))
            await tap(confirm)
            if mode == 'continue':
                for option in ('purpose:bedtime', 'style:nature', 'img_style:storybook'):
                    choice = next(code for code in buttons() if code.startswith(option + ':'))
                    await tap(choice)
            await tap(next(code for code in buttons() if code.startswith('photo:no:')))
            invoice = of_kind('sendInvoice')[-1]
            assert invoice.currency == 'XTR' and invoice.prices[0].amount == 150
            checkout_data = dict(currency='XTR', total_amount=150, invoice_payload=invoice.payload)
            saved = SuccessfulPayment(**checkout_data, telegram_payment_charge_id='fake-series-' + mode,
                                      provider_payment_charge_id='fake-provider-' + mode)
            await dispatch(pre_checkout_query=PreCheckoutQuery(id='synthetic', from_user=account, **checkout_data))
            assert of_kind('answerPreCheckoutQuery')[-1].ok is True
            if recover_continuation and mode == 'continue':
                # Persist the incoming payment before any generation, then reopen
                # both inboxes and clear the FSM as at a restart. No second update.
                assert bot.dp.paid_inbox.capture(message(account, successful_payment=saved))
                assert await bot.dp.paid_inbox.drain_once(bot._checkout_request, now=float('inf')) == (1, 0)
                assert not generations and not of_kind('sendDocument')
                with Session(engine) as db:
                    paid_order = db.scalar(select(Order).where(Order.provider_payment_id == saved.telegram_payment_charge_id))
                    assert paid_order.status == 'paid'
                    assert paid_order.meta['series_v1']['parent_story_id'] == bridge
                    assert db.scalar(select(Story).where(Story.order_id == paid_order.id)) is None
                reopened = bot.RefundInbox(refund_path)
                paid_inbox = bot.PaidReceiptInbox(reopened)
                monkeypatch.setattr(bot.dp, 'refund_inbox', reopened)
                monkeypatch.setattr(bot.dp, 'paid_inbox', paid_inbox)
                await dispatch(message=message(account, text='/start'))
                worker = bot.ProductionRecovery(reopened, bot._recover_unstarted_order)
                try:
                    assert await paid_inbox.drain_once(bot._checkout_request, now=float('inf'), recovery=worker) == (1, 0)
                    assert worker.task is not None
                    await asyncio.wait_for(worker.task, timeout=30)
                    assert len(generations) == 1 and not of_kind('sendDocument')
                    await bot._dispatch_recovered_page(bot.bot)
                    assert len(of_kind('sendDocument')) == 1
                    assert await paid_inbox.drain_once(bot._checkout_request, now=float('inf'), recovery=worker) == (1, 0)
                    assert not paid_inbox.pending(now=float('inf'))
                    await bot._dispatch_recovered_page(bot.bot)
                    assert len(of_kind('sendDocument')) == 1 and len(generations) == 1
                finally:
                    await worker.close()
            else:
                await dispatch(message=message(account, successful_payment=saved))
            documents = of_kind('sendDocument')
            assert len(documents) == len(generations)
            rendered = documents[-1].document.data
            reader = PdfReader(io.BytesIO(rendered))
            assert sum(len(page.images) for page in reader.pages) >= 5
            pages = [page.extract_text() or '' for page in reader.pages]
            notice = 'Продолжение — в следующей сказке.'
            assert notice in pages[-1] and sum(page.count(notice) for page in pages) == 1
            with Session(engine) as db:
                order = db.scalar(select(Order).where(Order.provider_payment_id == saved.telegram_payment_charge_id))
                book = db.scalar(select(Story).where(Story.order_id == order.id))
                assert order.child_id == book.child_id == child_id
                assert book.status == 'ready' and book.episode_number == (2 if mode == 'continue' else 1)
                assert order.meta['series_v1']['parent_story_id'] == (bridge if mode == 'continue' else None)
                assert (books_dir / book.pdf_url.rsplit('/', 1)[1]).read_bytes() == rendered
                issued_id, issued_order = book.id, order.id
            if recover_continuation and mode == 'continue':
                from backend.app.services.telegram_delivery import DeliveryReservation
                with Session(engine) as db:
                    claim = db.scalar(select(DeliveryReservation).where(DeliveryReservation.story_id == issued_id))
                    assert claim is not None and claim.telegram_message_id == 701
            # Telegram sends the same charge again after the client's state is cleared.
            await dispatch(message=message(account, successful_payment=saved))
            assert len(of_kind('sendDocument')) == len(documents)
            assert len(generations) == len(documents)
            if refund_after_continuation and mode == 'continue':
                refund = RefundedPayment(**checkout_data,
                                         telegram_payment_charge_id=saved.telegram_payment_charge_id)
                real_checkout = bot._checkout_request

                async def unavailable_refund(endpoint, payload, **kwargs):
                    if endpoint == 'refund-receipts':
                        raise httpx.ReadTimeout('synthetic refund endpoint outage')
                    return await real_checkout(endpoint, payload, **kwargs)

                # Only refund registration fails; the old paid library row is
                # still visible. The private local inbox must block the PDF.
                with patch.object(bot, '_checkout_request', unavailable_refund):
                    await dispatch(message=message(service, refunded_payment=refund))
                assert len(bot.dp.refund_inbox.pending(now=float('inf'))) == 1
                with Session(engine) as db:
                    assert db.get(Order, issued_order).status == 'paid'
                await tap(f'book:{issued_id}')
                assert len(of_kind('sendDocument')) == len(documents)

                # Reopen the real SQLite file to model a bot process restart.
                monkeypatch.setattr(bot.dp, 'refund_inbox', bot.RefundInbox(refund_path))
                await dispatch(message=message(account, text='/start'))
                await tap(f'book:{issued_id}')
                assert len(of_kind('sendDocument')) == len(documents)
                assert await bot.dp.refund_inbox.drain_once(
                    real_checkout, now=float('inf')) == (1, 0)
                assert not bot.dp.refund_inbox.pending(now=float('inf'))
                with Session(engine) as db:
                    assert db.get(Order, issued_order).status == 'refunded'
                    assert db.get(Story, issued_id).status == 'ready'
                # The backend now refuses a delayed payment replay and a guessed book
                # callback cannot bypass the current paid-library policy.
                await dispatch(message=message(service, refunded_payment=refund))
                await dispatch(message=message(account, successful_payment=saved))
                await tap(f'book:{issued_id}')
                assert len(of_kind('sendDocument')) == len(documents)
                assert len(generations) == 1
            if refund_after_continuation and mode == 'new':
                # The other paid order remains accessible, with byte-identical
                # PDF and no new provider calls after navigation/reset.
                await dispatch(message=message(account, text='/start'))
                await dispatch(message=message(account, text='/books'))
                assert f'book:{issued_id}' in buttons()
                await tap(f'book:{issued_id}')
                assert len(of_kind('sendDocument')) == len(documents) + 1
                assert of_kind('sendDocument')[-1].document.data == rendered
                assert len(generations) == 2
        continued, fresh = generations
        assert continued['previous_story'] == {'title': 'Мостик', 'story_text': 'Мостик. Мастер закрепил красную ленточку.',
                                              'next_hook': 'Мостик: кто перенёс колокольчик?'}
        assert continued['previous_memory'] == {'landmark': 'Мостик'} and continued['previous_recap'] == ['Вчера: Мостик']
        assert fresh['previous_story'] is None and not fresh['previous_memory'] and not fresh['previous_recap']
        history = json.loads(continued['series_notes'])
        assert [item['text'] for item in history['open']] == [continued['previous_story']['next_hook']]
        assert [item['text'] for item in history['events']] == continued['previous_recap']
        assert fresh['series_notes'] == ''
        assert [book['purpose'] for book in generations] == ['bedtime', 'friendship']
        assert continued['style'] == 'nature' and continued['image_style'] == 'storybook'
        assert continued['parent_note'] == 'Прочитаем Мостик' and fresh['parent_note'] is None
        assert all(book['favorite_animal'] == 'крот' for book in generations)

    asyncio.run(exercise())
