"""Free-text preference guards through the real dispatcher; synthetic transport only."""
import asyncio
import importlib
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from aiogram.types import Chat, Message, Update, User


@pytest.mark.parametrize("kind,field,following", [
    ("color", "favorite_color", "hobby"),
    ("hobby", "hobby", "place"),
    ("place", "favorite_place", "photo_choice"),
    ("parent_note", "parent_note", "photo_choice"),
])
@pytest.mark.parametrize("case", [
    "valid", "pending_selection", "missing_nonce", "malformed_nonce",
    "invalid_input", "valid_continuation", "wrong_stage_direct",
])
def test_preference_text_current_form(monkeypatch, tmp_path, kind, field, following, case):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:SYNTHETIC_TEST_ONLY")
    app = importlib.import_module("bot.bot")
    monkeypatch.setattr(app, "STEP_IMAGES_DIR", tmp_path)
    checkout = AsyncMock(side_effect=AssertionError("Unexpected checkout"))
    monkeypatch.setattr(app, "_checkout_request", checkout)
    buyer = User(id=831609, first_name="Synthetic", is_bot=False)
    chat = Chat(id=buyer.id, type="private")
    sender = User(id=app.bot.id, first_name="Synthetic bot", is_bot=True)
    now = datetime.now(timezone.utc)

    def prompt(mid, text="Synthetic question"):
        return Message(message_id=mid, chat=chat, date=now, from_user=sender, text=text)

    async def exercise():
        state = app.dp.fsm.get_context(bot=app.bot, chat_id=buyer.id, user_id=buyer.id)
        await state.clear()
        sends = []

        async def send(bot, method, **kwargs):
            assert method.__api_method__ == "sendMessage"
            sends.append(method)
            return prompt(200 + len(sends), method.text).as_(bot)

        monkeypatch.setattr(app.bot.session, "make_request", send)
        key = "a" * 32
        data = dict(form_nonce=key, invoice_request_id=key, story_mode="new",
                    source_code="clip_01a", **{field: "before"},
                    text_question=dict(nonce=key, step=getattr(app.Form, kind).state,
                                       chat_id=chat.id, attempt="c" * 32, message_id=80))
        if case == "pending_selection":
            data["profile_selection_id"] = "b" * 32
        elif case == "missing_nonce":
            del data["form_nonce"]
        elif case == "malformed_nonce":
            data["form_nonce"] = "bad"
        elif case == "valid_continuation":
            data.update(story_mode="continue", source_story_id=11, child_id=21)
        step = getattr(app.Form, "name" if case == "wrong_stage_direct" else kind)
        message = Message(message_id=81, chat=chat, date=now, from_user=buyer,
                          text=" " if case == "invalid_input" else "synthetic answer",
                          reply_to_message=prompt(80))
        try:
            await state.set_state(step)
            await state.set_data(data)
            if case == "wrong_stage_direct":
                handler = app.form_parent_note if kind == "parent_note" else app.written_preference
                await handler(message, state)
            else:
                await app.dp.feed_update(app.bot, Update(update_id=81, message=message))
            if case in ("valid", "valid_continuation"):
                actual = await state.get_data()
                expected = {**data, field: "synthetic answer"}
                if kind in ("color", "hobby"):
                    prompt_binding = actual.pop("text_question")
                    expected.pop("text_question")
                    assert prompt_binding["nonce"] == key
                    assert prompt_binding["step"] == getattr(app.Form, following).state
                    assert prompt_binding["chat_id"] == chat.id
                    assert prompt_binding["message_id"] == 201
                assert actual == expected
                assert await state.get_state() == getattr(app.Form, following).state
                assert len(sends) == 1
            else:
                assert await state.get_data() == data
                assert await state.get_state() == step.state
                assert len(sends) == (1 if case == "invalid_input" else 0)
        finally:
            checkout.assert_not_awaited()
            await state.clear()

    asyncio.run(exercise())
