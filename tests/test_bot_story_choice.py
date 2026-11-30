import asyncio
import importlib
from datetime import datetime, timezone
from itertools import count
from unittest.mock import AsyncMock

import httpx
import pytest
from aiogram.types import CallbackQuery, Chat, Message, Update, User


@pytest.mark.parametrize("entry", [None, "clip_01a", "clip_01b", "clip_02a", "clip_02b", "clip_03a", "clip_03b", "unknown", "clip_01a extra"])
def test_story_buttons_select_a_book_and_keep_custom_answers(monkeypatch, tmp_path, entry):
    """Real Telegram dispatcher, synthetic family catalogue and payment transport."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:SYNTHETIC_TEST_ONLY")
    app = importlib.import_module("bot.bot")
    monkeypatch.setattr(app, "STEP_IMAGES_DIR", tmp_path)
    buyer = User(id=831405, first_name="Родитель", is_bot=False)
    sender = User(id=app.bot.id, first_name="Бот", is_bot=True)
    private = Chat(id=buyer.id, type="private")
    events = count(1)
    invoices = []
    invoice_attempts = []
    receipts = {}

    async def transport(bot, method, **kwargs):
        if method.__api_method__ == "sendMessage":
            receipt = Message(message_id=next(events), chat=private, date=datetime.now(timezone.utc),
                              from_user=sender, text=method.text).as_(bot)
            receipts[receipt.message_id] = receipt
            return receipt
        return True

    sent = AsyncMock(side_effect=transport)
    monkeypatch.setattr(app.bot.session, "make_request", sent)
    defaults = dict(age=7, gender="female", style="adventure", image_style="watercolor",
                    purpose="friendship", favorite_animal="улитка", favorite_color="бирюзовый",
                    hobby="придумывать звуки", favorite_place="театр за кулисами",
                    parent_note="Просьба к прошлой книге", photo_file_id="old-photo",
                    photo_consent=True, photo_enabled=True, can_continue=True)
    catalogue = {
        34: dict(defaults, story_id=34, child_id=8, child_name="Лёва", title="Летняя речка", episode_number=1),
        33: dict(defaults, story_id=33, child_id=7, child_name="Нина", title="Синий мост", episode_number=1),
        32: dict(defaults, story_id=32, child_id=7, child_name="Нина", title="Тихие стуки", episode_number=2),
        31: dict(defaults, story_id=31, child_id=7, child_name="Нина", title="Давняя книга",
                 episode_number=1, can_continue=False),
        30: dict(defaults, story_id=30, child_id=7, child_name="Нина", title="Кораблик",
                 episode_number=1, image_style=None, purpose=None),
    }

    async def backend(endpoint, payload):
        assert payload["external_user_id"] == str(buyer.id)
        if endpoint == "library":
            assert payload["include_profile"] is True
            return {"books": list(catalogue.values()), "next_before_story_id": None}
        if endpoint.startswith("library/") and endpoint.endswith("/profile"):
            book_id = int(endpoint.split("/")[1])
            if book_id not in catalogue:
                raise httpx.HTTPStatusError("unknown", request=httpx.Request("POST", "http://test"),
                                            response=httpx.Response(404))
            return catalogue[book_id]
        assert endpoint == "invoices"
        invoice_attempts.append(payload.copy())
        if not any(order["client_request_id"] == payload["client_request_id"] for order in invoices):
            invoices.append(payload.copy())
            if payload.get("source_story_id") == 30:
                raise httpx.ReadTimeout("Lost invoice response")
        return dict(order_id=len(invoices), child_name=payload["child_name"], invoice_payload="fixture",
                    currency="XTR", photo_enabled=False, total_amount=150)

    monkeypatch.setattr(app, "_checkout_request", backend)

    def message(author, text):
        return Message(message_id=next(events), chat=private, date=datetime.now(timezone.utc),
                       from_user=author, text=text)

    async def say(text):
        incoming = message(buyer, text)
        state = app.dp.fsm.get_context(bot=app.bot, chat_id=buyer.id, user_id=buyer.id)
        if not text.startswith("/") and await state.get_state() in {
                app.Form.name.state, app.Form.animal.state, app.Form.color.state,
                app.Form.hobby.state, app.Form.place.state, app.Form.parent_note.state}:
            binding = (await state.get_data())["text_question"]
            receipt = receipts[binding["message_id"]]
            assert receipt.chat.id == private.id
            incoming = Message(message_id=incoming.message_id, chat=private, date=incoming.date,
                               from_user=buyer, text=text, reply_to_message=receipt)
        await app.dp.feed_update(app.bot, Update(update_id=next(events), message=incoming))

    async def tap(data):
        number = next(events)
        query = CallbackQuery(id=str(number), from_user=buyer, chat_instance="synthetic",
                              data=data, message=message(sender, "Кнопки заказа"))
        await app.dp.feed_update(app.bot, Update(update_id=number, callback_query=query))

    def buttons():
        for call in reversed(sent.await_args_list):
            method = call.args[1]
            if method.__api_method__ == "sendMessage" and getattr(method.reply_markup, "inline_keyboard", None):
                return {b.callback_data: b.text for row in method.reply_markup.inline_keyboard for b in row}
        raise AssertionError("No menu")

    def current(prefix):
        return next(key for key in buttons() if key.startswith(prefix))

    async def exercise():
        state = app.dp.fsm.get_context(bot=app.bot, chat_id=buyer.id, user_id=buyer.id)
        source = entry if entry in app.CLIP_SOURCE_CODES else None
        start = "/start" + (" " + entry if entry else "")
        await say(start)
        assert {"pick_continue", "new_story", "books"} == set(buttons())
        await tap("pick_continue")
        choices = buttons()
        assert {"continue:30", "continue:32", "continue:33", "continue:34"} == set(choices)
        assert "Нина" in choices["continue:32"] and "Тихие стуки" in choices["continue:32"]
        assert "Лёва" in choices["continue:34"]
        await tap("continue:31")
        assert "new_from:31" in buttons()
        await tap("continue:999")
        assert not invoices

        await tap("continue:32")
        old_keep = current("keep:continue:32:")
        await tap(current("edit:continue:32:"))
        await tap(current("purpose:confidence:"))
        await tap(current("style:adventure:"))
        await tap(current("img_style:watercolor:"))
        old_photo = current("photo:no:")
        await tap(current("note:write:"))
        await say("Пусть сказка поможет решиться попросить о помощи.")
        await tap(old_photo)
        first, = invoices
        assert first.get("source_code") == source
        assert ("source_code" in first) == bool(source)
        assert (first["story_mode"], first["source_story_id"], first["child_id"]) == ("continue", 32, 7)
        assert (first["purpose"], first["style"], first["image_style"]) == ("confidence", "adventure", "watercolor")
        assert first["parent_note"] == "Пусть сказка поможет решиться попросить о помощи."
        assert first["photo_file_id"] is None and first["photo_consent"] is False

        await tap("new_story")
        assert {"new_from:32", "new_from:33", "new_from:34", "new_child"} <= buttons().keys()
        await tap("new_from:32")
        assert buttons()["new_story"] == "Выбрать другого ребёнка"
        await tap(old_keep)
        assert await state.get_state() == app.Form.profile_options.state
        await tap(current("keep:new:32:"))
        fresh_photo = current("photo:no:")
        assert fresh_photo != old_photo
        await tap(old_photo)
        assert len(invoices) == 1
        await tap(fresh_photo)
        second = invoices[1]
        assert "source_code" not in second  # A separate order needs its own tagged entry.
        assert second["story_mode"] == "new" and second["child_id"] == 7 and "source_story_id" not in second
        assert second.get("parent_note") is None
        assert (second["favorite_color"], second["hobby"], second["favorite_place"]) == (
            "бирюзовый", "придумывать звуки", "театр за кулисами")

        await say(start)
        await tap("new_child")
        await say("Нина")
        for action in ("age:7", "gender:female", "purpose:bedtime", "style:magic", "img_style:storybook"):
            await tap(current(action + ":"))
        await say("Улитка")
        for field, value, limit, step in (
                ("color", "бирюзовый", 50, app.Form.color), ("hobby", "придумывать звуки", 120, app.Form.hobby),
                ("place", "театр за кулисами", 120, app.Form.place)):
            assert buttons()[current(f"custom:{field}:")] == "Свой вариант"
            await tap(current(f"custom:{field}:"))
            await say(" ")
            await say("а" * (limit + 1))
            assert await state.get_state() == step.state
            await say(value)
        await tap(current("note:write:"))
        await tap(current("note:clear:"))
        await tap(current("photo:yes:"))
        assert buttons()[current("photo:no:")] == "Продолжить без фото"
        await tap(current("photo:no:"))
        third = invoices[2]
        assert third.get("source_code") == source
        assert "child_id" not in third and "source_story_id" not in third
        assert third["story_mode"] == "new" and third["child_name"] == "Нина"
        assert (third["age"], third["gender"], third["purpose"], third["style"], third["image_style"]) == (
            7, "female", "bedtime", "magic", "storybook")
        assert (third["favorite_animal"], third["favorite_color"], third["hobby"], third["favorite_place"]) == (
            "улитка", "бирюзовый", "придумывать звуки", "театр за кулисами")
        assert len({item["client_request_id"] for item in invoices}) == 3

        await say(start)
        await tap("continue:30")
        summary = next(op.args[1].text for op in reversed(sent.await_args_list)
                       if op.args[1].__api_method__ == "sendMessage")
        assert "заново выбрать цель и стиль иллюстраций" in summary
        assert "Сказка на ночь" in summary and "Акварель" in summary
        confirm = current("keep:continue:30:")
        assert buttons()[confirm] == "Подтвердить параметры"
        await tap(confirm)
        await tap(current("photo:no:"))
        assert await state.get_state() == app.Form.invoice_retry.state
        await tap(current("invoice:"))
        assert await state.get_state() == app.Form.awaiting_payment.state
        assert len(invoices) == 4 and invoice_attempts[-2] == invoice_attempts[-1]
        assert invoices[-1]["purpose"] == "bedtime" and invoices[-1]["image_style"] == "watercolor"
        assert invoices[-1].get("source_code") == source
        await say(start)
        await tap("new_story")
        await tap("new_from:32")
        await tap(current("keep:new:32:"))
        await tap(current("photo:no:"))
        assert invoices[-1]["story_mode"] == "new" and invoices[-1]["child_id"] == 7
        assert "source_story_id" not in invoices[-1] and invoices[-1].get("source_code") == source
        await state.clear()

    asyncio.run(exercise())
