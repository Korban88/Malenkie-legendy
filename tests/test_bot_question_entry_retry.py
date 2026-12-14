"""Failed text-question entry must leave the preceding choice usable.

The real dispatcher is exercised with synthetic transport. No checkout or API calls.
"""
import asyncio
import importlib
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.types import CallbackQuery, Chat, Message, Update, User


@pytest.mark.parametrize("entry,previous_step,target_step", [
    ("animal", "img_style", "animal"),
    ("parent_note", "photo_choice", "parent_note"),
])
@pytest.mark.parametrize("case", [
    "success", "network", "cancel", "invalid", "unrelated", "new_form",
])
def test_text_question_entry_retry(monkeypatch, tmp_path, entry, previous_step, target_step, case):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:SYNTHETIC_TEST_ONLY")
    app = importlib.import_module("bot.bot")
    monkeypatch.setattr(app, "STEP_IMAGES_DIR", tmp_path)
    checkout = AsyncMock(side_effect=AssertionError("Unexpected checkout"))
    monkeypatch.setattr(app, "_checkout_request", checkout)
    buyer = User(id=831709, first_name="Synthetic", is_bot=False)
    chat = Chat(id=buyer.id, type="private")
    sender = User(id=app.bot.id, first_name="Synthetic bot", is_bot=True)
    now = datetime.now(timezone.utc)
    nonce = "a" * 32
    new_nonce = "b" * 32

    async def exercise():
        state = app.dp.fsm.get_context(bot=app.bot, chat_id=buyer.id, user_id=buyer.id)
        previous = getattr(app.Form, previous_step)
        target = getattr(app.Form, target_step)
        calls = []
        removed = []
        next_data = dict(form_nonce=new_nonce, invoice_request_id=new_nonce,
                         source_code="clip_02b", story_mode="new")

        async def send(bot, method, **kwargs):
            kind = method.__api_method__
            if kind == "editMessageReplyMarkup":
                removed.append(method)
                return True
            if kind == "answerCallbackQuery":
                return True
            assert kind == "sendMessage"
            calls.append(method)
            if len(calls) == 1 and case != "success":
                if case == "new_form":
                    await state.set_data(next_data)
                    await state.set_state(previous)
                if case == "unrelated":
                    await state.update_data(unrelated="keep")
                if case == "cancel":
                    raise asyncio.CancelledError()
                if case == "invalid":
                    return Message(message_id=0, chat=chat, date=now,
                                   from_user=sender, text=method.text).as_(bot)
                raise TelegramNetworkError(method=method, message="Synthetic send failure")
            return Message(message_id=200 + len(calls), chat=chat, date=now,
                           from_user=sender, text=method.text).as_(bot)

        monkeypatch.setattr(app.bot.session, "make_request", send)
        callback_data = ("img_style:storybook:" if entry == "animal" else "note:write:") + nonce

        async def feed(update_id):
            update = Update(update_id=update_id, callback_query=CallbackQuery(
                id=str(update_id), from_user=buyer, chat_instance="synthetic",
                data=callback_data, message=Message(message_id=80, chat=chat,
                    date=now, from_user=sender, text="Synthetic choice")))
            await app.dp.feed_update(app.bot, update)

        try:
            await state.clear()
            await state.set_state(previous)
            await state.set_data(dict(form_nonce=nonce, invoice_request_id=nonce,
                story_mode="new", source_code="clip_01a", child_name="Synthetic",
                image_style="watercolor",
                text_question=dict(nonce=nonce, step=app.Form.name.state,
                                   chat_id=chat.id, attempt="c" * 32, message_id=79)))
            original = await state.get_data()
            if case == "success":
                await feed(81)
            else:
                exc_type = {"cancel": asyncio.CancelledError,
                            "invalid": app.TextQuestionReceiptError}.get(case, TelegramNetworkError)
                with pytest.raises(exc_type):
                    await feed(81)
                assert len(calls) == 1
                assert not removed, "The preceding choice must survive the failed send"
                assert await state.get_state() == previous.state
                if case == "new_form":
                    assert await state.get_data() == next_data
                    return
                expected = {**original, "unrelated": "keep"} if case == "unrelated" else original
                assert await state.get_data() == expected
                await feed(82)
            data = await state.get_data()
            assert await state.get_state() == target.state
            assert data["form_nonce"] == nonce
            assert data["source_code"] == "clip_01a"
            assert data["image_style"] == ("storybook" if entry == "animal" else "watercolor")
            assert data["text_question"]["step"] == target.state
            assert data["text_question"]["nonce"] == nonce
            assert data["text_question"]["chat_id"] == chat.id
            assert data["text_question"]["message_id"] == 200 + len(calls)
            if case == "unrelated":
                assert data["unrelated"] == "keep"
            assert len(calls) == (1 if case == "success" else 2)
        finally:
            checkout.assert_not_awaited()
            await state.clear()

    asyncio.run(exercise())
