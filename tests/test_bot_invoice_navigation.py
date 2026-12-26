"""Delayed confirmation cannot submit a different form. Synthetic transport only."""
import asyncio
import importlib
from datetime import datetime, timezone
from itertools import count
from unittest.mock import AsyncMock

import pytest
from aiogram.types import CallbackQuery, Chat, Message, PhotoSize, Update, User


@pytest.mark.parametrize("action,barrier,change", [
    ("no", "edit", "new_book"),
    ("no", "message", "new_book"),
    ("yes", "message", "new_book"),
    ("upload", "message", "new_book"),
    ("retry", "ack", "new_book"),
    ("no", "edit", "restart"),
    ("retry", "ack", "restart"),
    ("no", "edit", "pending_navigation"),
    ("no", None, None),
    ("yes", None, None),
    ("upload", None, None),
    ("retry", None, None),
])
def test_invoice_confirmation_cannot_migrate(monkeypatch, tmp_path, action, barrier, change):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:SYNTHETIC_TEST_ONLY")
    app = importlib.import_module("bot.bot")
    monkeypatch.setattr(app, "STEP_IMAGES_DIR", tmp_path)
    buyer = User(id=831407, first_name="Synthetic", is_bot=False)
    sender = User(id=app.bot.id, first_name="Bot", is_bot=True)
    private = Chat(id=buyer.id, type="private")
    seq = count(1)
    invoices = []

    async def exercise():
        entered, release = asyncio.Event(), asyncio.Event()

        async def transport(bot, method, *args, **kwargs):
            kind = {"editMessageReplyMarkup": "edit", "sendMessage": "message",
                    "answerCallbackQuery": "ack"}.get(method.__api_method__)
            if barrier is not None and kind == barrier and not entered.is_set():
                entered.set()
                await release.wait()
            return True

        sent = AsyncMock(side_effect=transport)
        monkeypatch.setattr(app.bot.session, "make_request", sent)

        async def backend(endpoint, payload):
            assert endpoint == "invoices"
            assert payload["external_user_id"] == str(buyer.id)
            invoices.append(payload.copy())
            return dict(order_id=1, child_name=payload["child_name"], invoice_payload="fixture",
                        currency="XTR", photo_enabled=payload.get("photo_enabled", False), total_amount=150)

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

        def message(author, **fields):
            return Message(message_id=next(seq), chat=private, date=datetime.now(timezone.utc),
                           from_user=author, **fields)

        async def tap(data):
            query = CallbackQuery(id=str(next(seq)), from_user=buyer, chat_instance="synthetic",
                                  data=data, message=message(sender, text="Synthetic button"))
            await app.dp.feed_update(app.bot, Update(update_id=next(seq), callback_query=query))

        async def say(value):
            await app.dp.feed_update(app.bot, Update(update_id=next(seq),
                                                   message=message(buyer, text=value)))

        await state.set_data(form(10, "clip_01a"))
        initial = {"retry": app.Form.invoice_retry, "upload": app.Form.photo_upload}.get(action, app.Form.photo_choice)
        await state.set_state(initial)
        old = f"{10:032x}"
        if action == "upload":
            update = Update(update_id=next(seq), message=message(buyer, photo=[
                PhotoSize(file_id="synthetic_photo", file_unique_id="synthetic_unique", width=16, height=16)]))
            operation = app.dp.feed_update(app.bot, update)
        elif action == "retry":
            operation = tap(f"invoice:{old}")
        else:
            operation = tap(f"photo:{action}:{old}")
        pending = asyncio.create_task(operation)
        try:
            if barrier is not None:
                await asyncio.wait_for(entered.wait(), 5)
                if change == "new_book":
                    # Simulate the exact state replacement of a completed profile selection.
                    await state.set_data(form(20, "clip_02b"))
                    await state.set_state(app.Form.photo_choice)
                elif change == "restart":
                    await say("/start clip_02b")
                elif change == "pending_navigation":
                    await state.update_data(profile_selection_id="later-selection")
                release.set()
            await asyncio.wait_for(pending, 5)
            if change:
                assert not invoices, "old confirmation submitted a different or cancelled form"
                assert not any(c.args[1].__api_method__ == "sendInvoice" for c in sent.await_args_list)
                if change == "new_book":
                    data = await state.get_data()
                    assert data["selected_story_id"] == 20
                    assert data["source_code"] == "clip_02b"
                    assert not data.get("photo_file_id")
                    assert await state.get_state() == app.Form.photo_choice.state
                elif change == "restart":
                    assert await state.get_state() is None
                    assert (await state.get_data()).get("source_code") == "clip_02b"
                else:
                    assert (await state.get_data()).get("profile_selection_id") == "later-selection"
                    assert await state.get_state() == app.Form.photo_choice.state
            elif action == "yes":
                assert not invoices
                assert await state.get_state() == app.Form.photo_upload.state
            else:
                invoice, = invoices
                assert invoice["source_story_id"] == 10
                assert invoice["source_code"] == "clip_01a"
                assert invoice["client_request_id"] == old
                assert invoice["photo_enabled"] == (action == "upload")
                assert await state.get_state() == app.Form.awaiting_payment.state
        finally:
            release.set()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            await state.clear()

    asyncio.run(exercise())
