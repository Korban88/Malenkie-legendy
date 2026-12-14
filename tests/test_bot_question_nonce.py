"""Versioned questionnaire buttons: real dispatcher and delayed-handler regression."""
import asyncio
import importlib
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.types import CallbackQuery, Chat, Message, Update, User


@pytest.mark.parametrize("kind,payload,next_step", [
    ("age", "age:7", "gender"),
    ("gender", "gender:female", "purpose"),
    ("purpose", "purpose:bedtime", "style"),
    ("style", "style:magic", "img_style"),
    ("img_style", "img_style:storybook", "animal"),
    ("color", "color:синий", "hobby"),
    ("hobby", "hobby:рисование", "place"),
    ("place", "place:лес", "photo_choice"),
    ("color", "custom:color", "hobby"),
    ("hobby", "custom:hobby", "place"),
    ("place", "custom:place", "photo_choice"),
])
@pytest.mark.parametrize("case", ["legacy", "previous_form", "after_filter"])
def test_question_button_cannot_change_wrong_form_or_stage(monkeypatch, tmp_path, kind, payload, next_step, case):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:SYNTHETIC_TEST_ONLY")
    app = importlib.import_module("bot.bot")
    monkeypatch.setattr(app, "STEP_IMAGES_DIR", tmp_path)
    sent = AsyncMock(return_value=True)
    monkeypatch.setattr(app.bot.session, "make_request", sent)
    checkout = AsyncMock(side_effect=AssertionError("Unexpected checkout"))
    monkeypatch.setattr(app, "_checkout_request", checkout)
    buyer = User(id=831607, first_name="Synthetic", is_bot=False)
    sender = User(id=app.bot.id, first_name="Bot", is_bot=True)
    chat = Chat(id=buyer.id, type="private")

    async def exercise():
        state = app.dp.fsm.get_context(bot=app.bot, chat_id=buyer.id, user_id=buyer.id)
        await state.clear()
        old = "a" * 32
        new = "b" * 32
        try:
            await state.set_state(getattr(app.Form, kind))
            await state.update_data(form_nonce=old, invoice_request_id=old, story_mode="new",
                                    child_name="Synthetic", source_code="clip_01a")
            markup = await app._question_keyboard(state, getattr(app, "kb_" + kind)())
            code = next(b.callback_data for row in markup.inline_keyboard for b in row
                        if b.callback_data.startswith(payload + ":"))
            assert code == payload + ":" + old and len(code.encode()) <= 64
            if case == "previous_form":
                await state.update_data(form_nonce=new, invoice_request_id=new)
            if case == "after_filter":
                # Model a handler already selected by the dispatcher before a
                # concurrent callback completed the preceding stage.
                await state.set_state(getattr(app.Form, next_step))
            before = await state.get_data()
            step = await state.get_state()
            if case == "after_filter":
                call = SimpleNamespace(data=code, answer=AsyncMock(), message=SimpleNamespace(
                    edit_reply_markup=AsyncMock(), answer=AsyncMock(), answer_photo=AsyncMock()))
                handler = app.custom_preference if payload.startswith("custom:") else getattr(app, "cb_" + kind)
                await handler(call, state)
                assert call.answer.await_args.kwargs["show_alert"] is True
                call.message.edit_reply_markup.assert_not_awaited()
                call.message.answer.assert_not_awaited()
                call.message.answer_photo.assert_not_awaited()
                sent.assert_not_awaited()
            else:
                query = CallbackQuery(id="synthetic", from_user=buyer, chat_instance="synthetic",
                                      data=payload if case == "legacy" else code,
                                      message=Message(message_id=7, chat=chat, date=datetime.now(timezone.utc),
                                                      from_user=sender, text="Synthetic button"))
                await app.dp.feed_update(app.bot, Update(update_id=77, callback_query=query))
                sent.assert_awaited_once()
                method = sent.await_args.args[1]
                assert method.__api_method__ == "answerCallbackQuery" and method.show_alert is True
            assert await state.get_data() == before
            assert await state.get_state() == step
            checkout.assert_not_awaited()
        finally:
            await state.clear()

    asyncio.run(exercise())
