"""An invoice response may not take over a later navigation. No network."""
import asyncio
import importlib
from datetime import datetime, timezone
from itertools import count
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, Chat, Message, Update, User


@pytest.mark.parametrize("barrier,failure,change", [
    *[(b, f, c) for b, f in [("backend", None), ("backend", "backend"), ("send", "send")]
      for c in ["pending", "new", "restart"]],
    *[(None, f, None) for f in [None, "backend", "send"]],
])
def test_invoice_in_flight(monkeypatch, tmp_path, barrier, failure, change):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:SYNTHETIC_TEST_ONLY")
    app = importlib.import_module("bot.bot")
    monkeypatch.setattr(app, "STEP_IMAGES_DIR", tmp_path)
    buyer = User(id=831408, first_name="Synthetic", is_bot=False)
    sender = User(id=app.bot.id, first_name="Bot", is_bot=True)
    private = Chat(id=buyer.id, type="private")
    seq = count(1)
    invoices, sent_invoices, retry_messages = [], [], []

    async def exercise():
        entered, release = asyncio.Event(), asyncio.Event()

        async def hold(name):
            if barrier == name:
                entered.set()
                await release.wait()

        async def transport(bot, method, *args, **kwargs):
            if method.__api_method__ == "sendInvoice":
                sent_invoices.append(method)
                await hold("send")
                if failure == "send":
                    raise TelegramAPIError(method=method, message="Synthetic send failure")
            elif method.__api_method__ == "sendMessage" and "Не удалось показать счёт" in method.text:
                retry_messages.append(method)
            return True

        monkeypatch.setattr(app.bot.session, "make_request", AsyncMock(side_effect=transport))

        async def backend(endpoint, payload):
            assert endpoint == "invoices"
            invoices.append(payload.copy())
            await hold("backend")
            if failure == "backend":
                raise RuntimeError("Synthetic backend failure")
            return dict(order_id=1, child_name=payload["child_name"], invoice_payload="fixture",
                        currency="XTR", photo_enabled=False, total_amount=150)

        monkeypatch.setattr(app, "_checkout_request", backend)
        state = app.dp.fsm.get_context(bot=app.bot, chat_id=buyer.id, user_id=buyer.id)
        await state.clear()

        def form(n, source):
            token = f"{n:032x}"
            return dict(form_nonce=token, invoice_request_id=token, child_id=n,
                        child_name="Synthetic", story_mode="continue", source_story_id=n,
                        selected_story_id=n, source_code=source, photo_enabled=False,
                        photo_consent=False, age=7, gender="female", style="adventure",
                        image_style="watercolor", purpose="friendship")

        def message(author, value):
            return Message(message_id=next(seq), chat=private, date=datetime.now(timezone.utc),
                           from_user=author, text=value)

        await state.set_data(form(10, "clip_01a"))
        await state.set_state(app.Form.photo_choice)
        query = CallbackQuery(id=str(next(seq)), from_user=buyer, chat_instance="synthetic",
                              data=f"photo:no:{10:032x}", message=message(sender, "Synthetic button"))
        pending = asyncio.create_task(app.dp.feed_update(
            app.bot, Update(update_id=next(seq), callback_query=query)))
        try:
            if barrier:
                await asyncio.wait_for(entered.wait(), 5)
                if change == "pending":
                    # Exact token mutation done before awaiting a library/profile response.
                    await state.update_data(profile_selection_id="later-selection")
                elif change == "new":
                    await state.set_data(form(20, "clip_02b"))
                    await state.set_state(app.Form.photo_choice)
                else:
                    await app.dp.feed_update(app.bot, Update(update_id=next(seq),
                        message=message(buyer, "/start clip_02b")))
                snapshot, stage = await state.get_data(), await state.get_state()
                release.set()
            await asyncio.wait_for(pending, 5)
            invoice, = invoices
            assert invoice["source_story_id"] == 10
            assert invoice["source_code"] == "clip_01a"
            assert invoice["client_request_id"] == f"{10:032x}"
            if change:
                assert await state.get_data() == snapshot
                assert await state.get_state() == stage
                assert not retry_messages
                # Already initiated transport cannot be recalled by this handler.
                assert len(sent_invoices) == int(barrier == "send")
            elif failure:
                assert await state.get_state() == app.Form.invoice_retry.state
                assert len(retry_messages) == 1
            else:
                assert await state.get_state() == app.Form.awaiting_payment.state
                assert len(sent_invoices) == 1
        finally:
            release.set()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            await state.clear()

    asyncio.run(exercise())
