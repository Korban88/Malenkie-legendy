"""In-process order smoke: actual aiogram handlers, API, database and PDF engine.

Telegram events and text/image providers are synthetic. No external network or
real payment. SQLite is not evidence of PostgreSQL concurrency or crash recovery.
"""
import asyncio
import base64
import importlib
import io
import os
import uuid

import pytest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from PIL import Image, ImageDraw
from pypdf import PdfReader
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage

from backend.app.config import get_settings
from backend.app import book_release, private_media
from backend.app.services import pdf_service, story_service
from backend.app.models import Order, Story


@pytest.mark.parametrize("db_kind", ["sqlite", "postgresql"])
@pytest.mark.parametrize("with_photo", [False, True])
@pytest.mark.parametrize("preview_failure,progress_failure,pdf_failure,auto_recovery", [
    (False, False, False, False), (False, True, False, False), (True, False, False, False),
    (True, True, False, False), (False, False, True, False),
    (False, False, False, True),
])
def test_synthetic_order_through_real_handlers_and_api(
        tmp_path, monkeypatch, db_kind, with_photo, preview_failure, progress_failure, pdf_failure, auto_recovery):
    db_module = importlib.import_module("backend.app.db")
    images_dir = tmp_path / "images"
    stories_dir = tmp_path / "stories"
    images_dir.mkdir()
    stories_dir.mkdir()
    secret = "test-only-" + "x" * 40
    monkeypatch.setenv("BACKEND_INTERNAL_TOKEN", secret)
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://example.invalid")
    monkeypatch.setenv("BACKEND_URL", "http://testserver")
    monkeypatch.setenv("IMAGES_DIR", str(images_dir))
    monkeypatch.setenv("STORIES_DIR", str(stories_dir))
    # No production token or provider API is used.
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:TEST_ONLY_NOT_A_REAL_TOKEN")
    get_settings.cache_clear()
    settings = get_settings()
    with patch.object(db_module.Base.metadata, "create_all"):
        main = importlib.import_module("backend.app.main")
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(pdf_service, "settings", settings)
    monkeypatch.setattr(private_media, "get_settings", lambda: settings)
    monkeypatch.setattr(book_release, "get_settings", lambda: settings)
    monkeypatch.setattr(story_service, "get_settings", lambda: settings)

    # SQLite-only type compilation for this isolated smoke. The production model
    # remains PostgreSQL JSONB; concurrency must be separately tested on PG.
    from sqlalchemy.ext.compiler import deregister

    @compiles(JSONB, "sqlite")
    def compile_test_jsonb(type_, compiler, **kwargs):
        return "JSON"

    pg_admin = None
    schema = None
    if db_kind == "postgresql":
        dsn = os.getenv("LEGENDKIDS_TEST_POSTGRES_DSN")
        if not dsn:
            deregister(JSONB)
            pytest.skip("Dedicated loopback test PostgreSQL not configured")
        url = make_url(dsn)
        if (url.drivername != "postgresql+psycopg"
                or url.host not in {"127.0.0.1", "localhost"}
                or url.database != "legendkids_test"
                or url.username != "legendkids_test"
                or url.query):
            deregister(JSONB)
            raise RuntimeError("Only the dedicated loopback legendkids_test DB is allowed")
        schema = "lk_smoke_" + uuid.uuid4().hex
        pg_admin = create_engine(url)
        with pg_admin.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    else:
        engine = create_engine(
            "sqlite://", poolclass=StaticPool,
            connect_args={"check_same_thread": False},
        )
    try:
        db_module.Base.metadata.create_all(engine)

        def isolated_db():
            with Session(engine) as db:
                yield db

        monkeypatch.setitem(main.app.dependency_overrides, db_module.get_db, isolated_db)
        from backend.app.routers.delivery import delivery_sessions
        from backend.app.services.telegram_delivery import DeliveryReservation
        monkeypatch.setitem(main.app.dependency_overrides, delivery_sessions, lambda: lambda: Session(engine))

        generation_calls = []

        def fake_text(payload):
            generation_calls.append(payload)
            assert payload["child_name"] == "Лена"
            assert payload["age"] == 7
            assert payload["favorite_animal"] == "лиса"
            assert payload["favorite_place"] == "лес"
            paragraphs = [
                ("Глава 1. Находка", "Лена увидела свет на лесной тропинке."),
                ("Глава 2. Друг", "Лена и лиса позвали знакомого лесника."),
                ("Глава 3. Фонарь", "Вместе они вернули свет старому фонарю."),
                ("Глава 4. Домой", "Лена вернулась домой к своей семье."),
            ]
            return {
                "title": "ТЕСТ: Лена и свет",
                "story_text": "До рассвета было тихо.\r\n\r\n"
                              + "\r\n\r\n".join(a + "\r\n" + b for a, b in paragraphs),
                "image_prompts": ["test only"] * 5,
                "recap": [], "memory": {}, "next_hook": "",
            }

        def fake_images(**kwargs):
            assert kwargs["count"] == 5
            expected_photo = base64.b64encode(b"synthetic-photo").decode() if with_photo else None
            assert kwargs["photo_base64"] == expected_photo
            result = []
            for i in range(5):
                filename = uuid.uuid4().hex + ".png"
                im = Image.new("RGB", (960, 540), (35 + 30*i, 95, 140))
                ImageDraw.Draw(im).text((30, 30), f"TEST SLOT {i+1}", fill="white")
                im.save(images_dir / filename)
                result.append("https://example.invalid/files/images/" + filename)
            return result, None

        monkeypatch.setattr(story_service, "generate_story_payload", fake_text)
        monkeypatch.setattr(story_service, "generate_images", fake_images)
        bot = importlib.import_module("bot.bot")
        monkeypatch.setattr(bot, "STEP_IMAGES_DIR", tmp_path / "nonexistent-ui")
        monkeypatch.setattr(bot, "BACKEND_URL", "http://testserver")
        monkeypatch.setattr(bot, "BACKEND_INTERNAL_TOKEN", secret)
        get_photo = AsyncMock(return_value=SimpleNamespace(file_path="synthetic.png"))
        download_photo = AsyncMock(return_value=io.BytesIO(b"synthetic-photo"))
        monkeypatch.setattr(bot.bot, "get_file", get_photo)
        monkeypatch.setattr(bot.bot, "download_file", download_photo)
        original_async_client = httpx.AsyncClient

        def in_process_client(**kwargs):
            return original_async_client(
                transport=httpx.ASGITransport(app=main.app),
                base_url="http://testserver", **kwargs,
            )

        # Replace only the bot's client namespace, not the global HTTP library.
        monkeypatch.setattr(bot, "httpx", SimpleNamespace(
            AsyncClient=in_process_client,
            ReadTimeout=httpx.ReadTimeout,
            HTTPStatusError=httpx.HTTPStatusError,
        ))

        async def exercise():
            storage = MemoryStorage()
            state = FSMContext(storage=storage, key=StorageKey(bot_id=123456789, chat_id=42, user_id=42))
            message = SimpleNamespace(
                chat=SimpleNamespace(id=42, type="private"),
                from_user=SimpleNamespace(id=42),
                text="Лена", answer=AsyncMock(), answer_photo=AsyncMock(),
                answer_document=AsyncMock(), answer_invoice=AsyncMock(),
                edit_reply_markup=AsyncMock(), reply_to_message=None,
            )

            sent_questions = []

            async def accept_message(text, **kwargs):
                receipt = SimpleNamespace(chat=message.chat,
                                          message_id=1000 + len(sent_questions),
                                          text=text)
                sent_questions.append(receipt)
                return receipt

            message.answer.side_effect = accept_message

            def reply_to_latest_question():
                receipt = sent_questions[-1]
                assert receipt.chat.id == message.chat.id and type(receipt.message_id) is int
                assert receipt.message_id > 0
                message.reply_to_message = receipt

            async def accept_document(**kwargs):
                attachment = kwargs["document"]
                return SimpleNamespace(chat=message.chat, message_id=73,
                                       document=SimpleNamespace(file_name=attachment.filename,
                                                                file_size=len(attachment.data),
                                                                file_id="synthetic-document"))
            message.answer_document.side_effect = accept_document

            def callback(value):
                return SimpleNamespace(data=value, message=message, from_user=message.from_user, answer=AsyncMock())

            def question(value):
                markup = message.answer.await_args.kwargs["reply_markup"]
                codes = [b.callback_data for row in markup.inline_keyboard for b in row
                         if b.callback_data.startswith(value + ":")]
                assert len(codes) == 1, (value, markup)
                code = codes[0]
                assert len(code.encode()) <= 64
                return callback(code)

            # Enter the current navigation path using the isolated library API.
            # The legacy start_story callback only displays the choice menu.
            monkeypatch.setattr(bot, "Message", type(message))
            await bot.select_book(callback("new_story"), state)
            assert await state.get_state() == bot.Form.name.state
            assert len((await state.get_data())["form_nonce"]) == 32
            reply_to_latest_question()
            await bot.form_name(message, state)
            await bot.cb_age(question("age:7"), state)
            await bot.cb_gender(question("gender:female"), state)
            await bot.cb_purpose(question("purpose:bedtime"), state)
            await bot.cb_style(question("style:magic"), state)
            await bot.cb_img_style(question("img_style:watercolor"), state)
            message.text = "лиса"
            reply_to_latest_question()
            await bot.form_animal(message, state)
            await bot.cb_color(question("color:синий"), state)
            await bot.cb_hobby(question("hobby:рисование"), state)
            await bot.cb_place(question("place:лес"), state)
            if with_photo:
                await bot.cb_photo_choice(question("photo:yes"), state)
                message.photo = [SimpleNamespace(file_id="synthetic-photo-reference")]
                await bot.form_photo(message, state)
            else:
                await bot.cb_photo_choice(question("photo:no"), state)
            amount = 200 if with_photo else 150
            message.answer_invoice.assert_awaited_once()
            invoice = message.answer_invoice.await_args.kwargs
            assert invoice["currency"] == "XTR"
            assert invoice["prices"][0].amount == amount

            # The invoice exists in a new DB session BEFORE Telegram payment.
            with Session(engine) as observer:
                unpaid = observer.scalar(select(Order))
                assert unpaid.status == "created"
                assert unpaid.provider_payment_id is None
                assert unpaid.meta["questionnaire_v1"]["child_name"] == "Лена"
                assert observer.scalar(select(func.count()).select_from(Story)) == 0

            # A fresh MemoryStorage models loss of every conversational field.
            # Checkout must still use the committed invoice and original price.
            await storage.close()
            storage = MemoryStorage()
            state = FSMContext(storage=storage, key=StorageKey(bot_id=123456789, chat_id=42, user_id=42))
            assert not await state.get_data()

            checkout = SimpleNamespace(
                invoice_payload=invoice["payload"], total_amount=amount,
                currency="XTR", from_user=message.from_user, answer=AsyncMock(),
            )
            await bot.pre_checkout(checkout, state)
            assert checkout.answer.await_args.kwargs["ok"] is True
            checkout.total_amount = 1
            await bot.pre_checkout(checkout, state)
            assert checkout.answer.await_args.kwargs["ok"] is False

            message.successful_payment = SimpleNamespace(
                invoice_payload=invoice["payload"], total_amount=amount,
                currency="XTR", telegram_payment_charge_id="synthetic-charge-001",
            )
            # A second memory loss between checkout approval and receipt must
            # not lose the paid order, either.
            await storage.close()
            storage = MemoryStorage()
            state = FSMContext(storage=storage, key=StorageKey(bot_id=123456789, chat_id=42, user_id=42))
            if auto_recovery:
                # Model interruption after durable receipt registration but before
                # provider work. Reopen SQLite and discard the old FSM; do not
                # deliver another successful_payment update to start production.
                path = tmp_path / "private" / "events.sqlite3"
                refund = bot.RefundInbox(path)
                paid = bot.PaidReceiptInbox(refund)
                assert paid.capture(message)
                assert await paid.drain_once(bot._checkout_request, now=float("inf")) == (1, 0)
                assert not generation_calls
                with Session(engine) as observer:
                    order = observer.scalar(select(Order))
                    assert order.status == "paid"
                    assert order.provider_payment_id == "synthetic-charge-001"
                    assert observer.scalar(select(func.count()).select_from(Story)) == 0

                refund = bot.RefundInbox(path)
                paid = bot.PaidReceiptInbox(refund)
                monkeypatch.setattr(bot.dp, "refund_inbox", refund)
                monkeypatch.setattr(bot.dp, "paid_inbox", paid)
                monkeypatch.setattr(bot.dp, "refund_inbox_required", True)
                assert not await state.get_data()
                recovery = bot.ProductionRecovery(refund, bot._recover_unstarted_order)
                try:
                    assert await paid.drain_once(bot._checkout_request, now=float("inf"),
                                                 recovery=recovery) == (1, 0)
                    assert recovery.task is not None
                    await asyncio.wait_for(recovery.task, timeout=30)
                    assert len(generation_calls) == 1
                    assert len(list(images_dir.glob("*.png"))) == 5
                    with Session(engine) as observer:
                        saved = observer.scalar(select(Story))
                        assert saved is not None and saved.status == "ready"
                        assert saved.episode_number == 1
                        story_id = saved.id
                        assert observer.scalar(select(DeliveryReservation)) is None

                    async def send_recovered(chat_id, **kwargs):
                        assert chat_id == 42
                        return await accept_document(**kwargs)

                    transport = SimpleNamespace(send_document=AsyncMock(side_effect=send_recovered))
                    await bot._dispatch_recovered_page(transport)
                    transport.send_document.assert_awaited_once()
                    pdf = transport.send_document.await_args.kwargs["document"].data
                    reader = PdfReader(io.BytesIO(pdf))
                    assert sum(len(page.images) for page in reader.pages) >= 5
                    assert "Лена" in "\n".join(page.extract_text() or "" for page in reader.pages)
                    with Session(engine) as observer:
                        claim = observer.scalar(select(DeliveryReservation))
                        assert claim.story_id == story_id and claim.telegram_message_id == 73
                    # A second scan and a paid receipt replay cannot start a second
                    # automatic delivery or generate another set of assets.
                    assert await paid.drain_once(bot._checkout_request, now=float("inf"),
                                                 recovery=recovery) == (1, 0)
                    assert not paid.pending(now=float("inf"))
                    await bot._dispatch_recovered_page(transport)
                    transport.send_document.assert_awaited_once()
                    assert len(generation_calls) == 1
                    with pytest.raises(httpx.HTTPStatusError) as denied:
                        await bot._checkout_request(f"library/{story_id}", {"external_user_id": "43"})
                    assert denied.value.response.status_code == 404

                    # Reopen the private event store again; explicit retrieval
                    # uses the same book and bytes, without needing the old photo.
                    monkeypatch.setattr(bot.dp, "refund_inbox", bot.RefundInbox(path))
                    get_photo.side_effect = RuntimeError("original photo no longer available")
                    await bot.select_book(SimpleNamespace(message=message, from_user=message.from_user,
                                                          data=f"book:{story_id}", answer=AsyncMock()))
                    message.answer_document.assert_awaited_once()
                    assert message.answer_document.await_args.kwargs["document"].data == pdf
                    assert len(generation_calls) == 1
                    assert get_photo.await_count == int(with_photo)
                    assert download_photo.await_count == int(with_photo)
                finally:
                    await recovery.close()
                    await storage.close()
                    await bot.bot.session.close()
                return
            if pdf_failure:
                with patch.object(story_service, "generate_pdf", side_effect=OSError("synthetic render failure")):
                    await bot.successful_payment_handler(message, state)
                message.answer_document.assert_not_awaited()
                with Session(engine) as observer:
                    saved = observer.scalar(select(Story))
                    assert saved.status == "pdf_retry" and saved.pdf_url is None
                    assert len(saved.images_urls) == 5 and saved.story_text
                # The source photo can expire between payment and this retry.
                get_photo.side_effect = RuntimeError("original photo no longer available")
            rejected_progress = []
            rejected_previews = []
            async def reject_optional(text, **kwargs):
                if progress_failure and ("Подготавливаю книгу" in text or "Создаю персональную сказку" in text):
                    rejected_progress.append(True)
                    raise TelegramBadRequest(
                        method=SendMessage(chat_id=42, text="synthetic progress"),
                        message="synthetic Telegram progress rejection",
                    )
                if preview_failure and "Лена увидела свет" in text:
                    rejected_previews.append(True)
                    raise TelegramBadRequest(
                        method=SendMessage(chat_id=42, text="synthetic preview"),
                        message="synthetic Telegram preview rejection",
                    )
            message.answer.side_effect = reject_optional
            await bot.successful_payment_handler(message, state)
            assert len(rejected_progress) == (2 if progress_failure else 0)
            message.answer.side_effect = None
            message.answer_document.assert_awaited_once()
            pdf = message.answer_document.await_args.kwargs["document"]
            reader = PdfReader(io.BytesIO(pdf.data))
            assert len(reader.pages) >= 5
            assert sum(len(page.images) for page in reader.pages) >= 5
            assert "Лена" in "\n".join(page.extract_text() or "" for page in reader.pages)
            preface = next(page for page in reader.pages if "До рассвета" in (page.extract_text() or ""))
            assert len(preface.images) == 0
            assert await state.get_state() is None
            assert len(rejected_previews) == int(preview_failure)
            assert message.answer_photo.await_count == (2 if preview_failure else 5)
            captions = [call.kwargs["caption"] for call in message.answer_photo.await_args_list]
            assert captions[0].endswith("ТЕСТ: Лена и свет")
            assert captions[1:] == (["Глава 1. Находка"] if preview_failure else [
                "Глава 1. Находка", "Глава 2. Друг", "Глава 3. Фонарь", "Глава 4. Домой",
            ])
            if preview_failure:
                assert "Предпросмотр в чате мог быть неполным" in message.answer.await_args.args[0]
            with Session(engine) as observer:
                claim = observer.scalar(select(DeliveryReservation))
                assert claim.telegram_message_id == 73
                story_id = claim.story_id

            # A replay must not automatically send again. Explicit library
            # retrieval remains repeatable and returns the same saved bytes.
            # A newer questionnaire must remain untouched by an old payment.
            await state.set_state(bot.Form.name)
            await state.update_data(child_name="Новая анкета")
            assert get_photo.await_count == int(with_photo)
            assert download_photo.await_count == int(with_photo)
            get_photo.side_effect = RuntimeError("original photo no longer available")
            await bot.successful_payment_handler(message, state)
            assert message.answer_document.await_count == 1
            assert '/books' in message.answer.await_args.args[0]
            # Exercise the actual library callback with a synthetic Message.
            monkeypatch.setattr(bot, "Message", type(message))
            await bot.select_book(SimpleNamespace(message=message, from_user=message.from_user,
                                                  data=f"book:{story_id}", answer=AsyncMock()))
            assert get_photo.await_count == int(with_photo)
            assert download_photo.await_count == int(with_photo)
            assert message.answer_document.await_count == 2
            assert message.answer_document.await_args.kwargs["document"].data == pdf.data
            assert len(generation_calls) == 1
            assert len(list(images_dir.glob("*.png"))) == 5
            assert await state.get_state() == bot.Form.name.state
            assert (await state.get_data())["child_name"] == "Новая анкета"
            await storage.close()
            await bot.bot.session.close()

        asyncio.run(exercise())
        with Session(engine) as db:
            assert db.scalar(select(func.count()).select_from(Order)) == 1
            assert db.scalar(select(func.count()).select_from(Story)) == 1
            story = db.scalar(select(Story))
            assert story.status == "ready"
            assert story.pdf_url
    finally:
        engine.dispose()
        if pg_admin is not None:
            try:
                with pg_admin.begin() as conn:
                    conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            finally:
                pg_admin.dispose()
        deregister(JSONB)
        get_settings.cache_clear()
