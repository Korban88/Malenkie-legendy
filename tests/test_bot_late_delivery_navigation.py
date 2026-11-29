"""Late delivery must not erase a newer library/profile choice. No network."""
import asyncio
import importlib
from datetime import datetime, timezone
from itertools import count
from unittest.mock import AsyncMock

import pytest
from aiogram.types import CallbackQuery, Chat, Message, SuccessfulPayment, Update, User


@pytest.mark.parametrize("selection", [None, "continue:20", "new_from:20", "books", "new_story"])
def test_late_delivery_during_navigation(monkeypatch, selection):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:SYNTHETIC_TEST_ONLY")
    app = importlib.import_module("bot.bot")
    buyer = User(id=831409, first_name="Synthetic", is_bot=False)
    sender = User(id=app.bot.id, first_name="Bot", is_bot=True)
    private = Chat(id=buyer.id, type="private")
    seq = count(1)
    paid_data = dict(order_id=11, child_id=100, child_name="Synthetic",
                     external_user_id=str(buyer.id), source_story_id=10, source_code="clip_01a")
    generated = dict(status="ready", story_id=12, title="Synthetic", story_text="Synthetic text",
                     pdf_url="https://example.invalid/book.pdf", episode_number=2,
                     images_urls=["https://example.invalid/scene.png"] * 5)

    async def exercise():
        entered, release = asyncio.Event(), asyncio.Event()
        sent, requests = [], []
        async def backend(endpoint, payload):
            requests.append((endpoint, payload.copy()))
            if endpoint == "receipts":
                return dict(order_id=11, generation_payload=paid_data.copy(), photo_file_id=None)
            if endpoint == "library/12":
                return dict(pdf_url=generated["pdf_url"], episode_number=2, pdf_sha256="a"*64)
            if endpoint in {"library/20/profile", "library"}:
                entered.set()
                await release.wait()
                if endpoint.endswith("/profile"):
                    return dict(story_id=20, child_id=200, child_name="Synthetic",
                                title="Second", can_continue=True, purpose="friendship",
                                image_style="watercolor", style="adventure", age=7, gender="female")
                return dict(books=[dict(story_id=20, title="Second", episode_number=1,
                                        child_name="Synthetic", can_continue=True)], next_before_story_id=None)
            raise AssertionError(endpoint)

        async def send_pdf(message, url, episode, **kwargs):
            sent.append((message.chat.id, url, episode, kwargs))
            return True

        async def generate(message, state, data, photo_file_id=None):
            assert data == paid_data
            await app._deliver_generated_book(message, state, data, generated)

        monkeypatch.setattr(app, "_checkout_request", backend)
        monkeypatch.setattr(app, "_send_pdf", send_pdf)
        monkeypatch.setattr(app, "_send_image", AsyncMock(return_value=True))
        monkeypatch.setattr(app, "_generate", generate)
        monkeypatch.setattr(app.bot.session, "make_request", AsyncMock(return_value=True))
        state = app.dp.fsm.get_context(bot=app.bot, chat_id=buyer.id, user_id=buyer.id)
        await state.clear()
        await state.set_data(dict(order_id=11, form_nonce="old", source_code="clip_01a"))
        await state.set_state(app.Form.awaiting_payment)

        def message(author, **kwargs):
            return Message(message_id=next(seq), chat=private, date=datetime.now(timezone.utc),
                           from_user=author, **kwargs)

        pending = None
        try:
            if selection:
                callback = CallbackQuery(id=str(next(seq)), from_user=buyer, chat_instance="synthetic",
                                         data=selection, message=message(sender, text="Synthetic button"))
                pending = asyncio.create_task(app.dp.feed_update(
                    app.bot, Update(update_id=next(seq), callback_query=callback)))
                await asyncio.wait_for(entered.wait(), 5)
                before = await state.get_data()
                stage = await state.get_state()
                assert before["order_id"] == 11 and before["profile_selection_id"]

            payment = SuccessfulPayment(currency="XTR", total_amount=150, invoice_payload="fixture",
                                        telegram_payment_charge_id="charge", provider_payment_charge_id="")
            await asyncio.wait_for(app.dp.feed_update(app.bot, Update(
                update_id=next(seq), message=message(buyer, successful_payment=payment))), 5)
            assert len(sent) == 1
            assert sent[0] == (buyer.id, generated["pdf_url"], 2,
                               dict(expected_sha256="a"*64, automatic_order=(11, 12, str(buyer.id))))
            assert ("receipts", dict(invoice_payload="fixture", external_user_id=str(buyer.id),
                       currency="XTR", total_amount=150, telegram_payment_charge_id="charge")) in requests
            if selection:
                assert await state.get_data() == before
                assert await state.get_state() == stage
                release.set()
                await asyncio.wait_for(pending, 5)
                if ":" in selection:
                    current = await state.get_data()
                    assert current["selected_story_id"] == 20
                    assert current["child_id"] == 200
                    assert current.get("source_story_id") == (20 if selection.startswith("continue:") else None)
                    assert "source_code" not in current
                    assert await state.get_state() == app.Form.profile_options.state
                else:
                    assert (await state.get_data()) == before
            else:
                assert await state.get_data() == {}
                assert await state.get_state() is None
        finally:
            release.set()
            if pending is not None:
                if not pending.done():
                    pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            await state.clear()

    asyncio.run(exercise())
