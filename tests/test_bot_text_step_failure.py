"""Text question transport failure: real dispatcher, synthetic Telegram transport."""
import asyncio
import importlib
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.types import Chat, Message, Update, User


@pytest.mark.parametrize("kind,next_kind,later_kind,field,answer,normalized", [
    ("name", "age", "gender", "child_name", "Synthetic", "Synthetic"),
    ("animal", "color", "hobby", "favorite_animal", "CAT", "cat"),
    ("color", "hobby", "place", "favorite_color", "blue", "blue"),
    ("hobby", "place", "photo_choice", "hobby", "drawing", "drawing"),
    ("place", "photo_choice", "awaiting_payment", "favorite_place", "forest", "forest"),
    ("parent_note", "photo_choice", "awaiting_payment", "parent_note", "quiet", "quiet"),
])
@pytest.mark.parametrize("case", [
    "success", "failed_retry", "late_reset", "late_new_form",
    "late_advance", "late_pending", "late_new_data",
])
def test_text_question_send_failure(monkeypatch, tmp_path, kind, next_kind, later_kind,
                                    field, answer, normalized, case):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:SYNTHETIC_TEST_ONLY")
    app = importlib.import_module("bot.bot")
    monkeypatch.setattr(app, "STEP_IMAGES_DIR", tmp_path)
    checkout = AsyncMock(side_effect=AssertionError("Unexpected checkout"))
    monkeypatch.setattr(app, "_checkout_request", checkout)
    buyer = User(id=831608, first_name="Synthetic", is_bot=False)
    chat = Chat(id=buyer.id, type="private")
    sender = User(id=app.bot.id, first_name="Synthetic bot", is_bot=True)
    now = datetime.now(timezone.utc)
    prompt = Message(message_id=80, chat=chat, date=now, from_user=sender,
                     text="Synthetic question")

    async def exercise():
        state = app.dp.fsm.get_context(bot=app.bot, chat_id=buyer.id, user_id=buyer.id)
        await state.clear()
        current = getattr(app.Form, kind)
        following = getattr(app.Form, next_kind)
        later = getattr(app.Form, later_kind)
        old = "a" * 32
        new = "b" * 32
        entered = asyncio.Event()
        release = asyncio.Event()
        calls = []

        async def send(bot, method, **kwargs):
            assert method.__api_method__ == "sendMessage"
            calls.append(method)
            if len(calls) == 1 and case != "success":
                entered.set()
                await release.wait()
                raise TelegramNetworkError(method=method, message="Synthetic send failure")
            return Message(message_id=200 + len(calls), chat=chat, date=now,
                           from_user=sender, text=method.text).as_(bot)

        monkeypatch.setattr(app.bot.session, "make_request", send)

        async def feed(update_id):
            update = Update(update_id=update_id, message=Message(
                message_id=update_id, chat=chat, date=datetime.now(timezone.utc),
                from_user=buyer, text=answer, reply_to_message=prompt))
            return await app.dp.feed_update(app.bot, update)

        task = None
        try:
            await state.set_state(current)
            await state.set_data(dict(form_nonce=old, invoice_request_id=old, story_mode="new",
                                      source_code="clip_01a", **{field: "before"},
                                      text_question=dict(nonce=old, step=current.state,
                                                         chat_id=chat.id, attempt="c" * 32,
                                                         message_id=prompt.message_id)))
            original = await state.get_data()
            if case == "success":
                await feed(81)
            else:
                task = asyncio.create_task(feed(81))
                await asyncio.wait_for(entered.wait(), 2)
                assert await state.get_state() == following.state
                if case == "late_reset":
                    await state.clear()
                elif case == "late_new_form":
                    await state.set_data(dict(form_nonce=new, invoice_request_id=new,
                                              story_mode="continue", source_story_id=11))
                    await state.set_state(current)
                elif case == "late_advance":
                    await state.set_state(later)
                    await state.update_data(next_answer="selected")
                elif case == "late_pending":
                    await state.update_data(profile_selection_id="pending")
                elif case == "late_new_data":
                    await state.update_data(unrelated="changed")
                expected_data = await state.get_data()
                expected_step = await state.get_state()
                release.set()
                with pytest.raises(TelegramNetworkError):
                    await asyncio.wait_for(task, 2)
                if case in ("failed_retry", "late_new_data"):
                    assert await state.get_state() == current.state
                    expected = original if case == "failed_retry" else {**original, "unrelated": "changed"}
                    assert await state.get_data() == expected
                    await feed(82)
                    if case == "late_new_data":
                        assert (await state.get_data())["unrelated"] == "changed"
                else:
                    assert await state.get_data() == expected_data
                    assert await state.get_state() == expected_step
                    assert len(calls) == 1
                    return
            assert await state.get_state() == following.state
            data = await state.get_data()
            assert data[field] == normalized
            assert data["form_nonce"] == old and data["source_code"] == "clip_01a"
            assert len(calls) == (2 if case in ("failed_retry", "late_new_data") else 1)
        finally:
            release.set()
            if task is not None:
                await asyncio.gather(task, return_exceptions=True)
            checkout.assert_not_awaited()
            await state.clear()

    asyncio.run(exercise())
