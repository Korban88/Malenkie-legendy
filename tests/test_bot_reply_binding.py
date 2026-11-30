"""Pin known stale text-answer behavior through the actual dispatcher.

Only the observed stale-answer mutation is an expected failure. Remove the
strict xfail marks when the reply-binding fix is integrated. Synthetic transport.
"""
import asyncio
import importlib
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from aiogram.types import Chat, Message, Update, User


class StaleReplyAccepted(AssertionError):
    pass


@pytest.mark.parametrize("kind,field,following,answer", [
    ("name", "child_name", "age", "Synthetic"),
    ("animal", "favorite_animal", "color", "cat"),
    ("color", "favorite_color", "hobby", "blue"),
    ("hobby", "hobby", "place", "drawing"),
    ("place", "favorite_place", "photo_choice", "forest"),
    ("parent_note", "parent_note", "photo_choice", "quiet"),
])
@pytest.mark.parametrize("case", [
    "current",
    pytest.param("old", marks=pytest.mark.xfail(
        strict=True, raises=StaleReplyAccepted, reason="Known stale reply mutation")),
    pytest.param("unbound", marks=pytest.mark.xfail(
        strict=True, raises=StaleReplyAccepted, reason="Known unbound reply mutation")),
])
def test_text_reply_binding_dispatcher(monkeypatch, tmp_path, kind, field, following, answer, case):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:SYNTHETIC_TEST_ONLY")
    app = importlib.import_module("bot.bot")
    monkeypatch.setattr(app, "STEP_IMAGES_DIR", tmp_path)
    checkout = AsyncMock(side_effect=AssertionError("Unexpected checkout"))
    monkeypatch.setattr(app, "_checkout_request", checkout)
    buyer = User(id=831611, first_name="Synthetic", is_bot=False)
    sender = User(id=app.bot.id, first_name="Synthetic bot", is_bot=True)
    chat = Chat(id=buyer.id, type="private")
    now = datetime.now(timezone.utc)

    def prompt(mid):
        return Message(message_id=mid, chat=chat, date=now, from_user=sender,
                       text="Synthetic question")

    async def exercise():
        state = app.dp.fsm.get_context(bot=app.bot, chat_id=buyer.id, user_id=buyer.id)
        await state.clear()
        sent = []

        async def send(bot, method, **kwargs):
            assert method.__api_method__ == "sendMessage"
            msg = Message(message_id=300 + len(sent), chat=chat, date=now,
                          from_user=sender, text=method.text).as_(bot)
            sent.append(msg)
            return msg

        monkeypatch.setattr(app.bot.session, "make_request", send)
        stage = getattr(app.Form, kind).state
        nonce = "a" * 32
        data = dict(form_nonce=nonce, invoice_request_id=nonce, story_mode="new",
                    source_code="clip_01a", **{field: "before"},
                    text_question=dict(nonce=nonce, step=stage, chat_id=chat.id,
                                       attempt="b" * 32, message_id=200))
        reply = prompt(200) if case == "current" else prompt(100) if case == "old" else None
        message = Message(message_id=201, chat=chat, date=now, from_user=buyer,
                          text=answer, reply_to_message=reply)
        try:
            await state.set_state(getattr(app.Form, kind))
            await state.set_data(data)
            await app.dp.feed_update(app.bot, Update(update_id=201, message=message))
            after = await state.get_data()
            after_stage = await state.get_state()
            checkout.assert_not_awaited()
            if case == "current":
                assert after[field] == answer
                assert after_stage == getattr(app.Form, following).state
                assert after["form_nonce"] == nonce
                assert after["source_code"] == "clip_01a"
                assert len(sent) == 1
            else:
                if (after[field] == answer and after_stage == getattr(app.Form, following).state
                        and after["form_nonce"] == nonce):
                    raise StaleReplyAccepted("An unrelated reply advanced the questionnaire")
                assert after == data
                assert after_stage == stage
        finally:
            await state.clear()

    asyncio.run(exercise())
