"""Concurrent navigation through the real aiogram Dispatcher; all I/O is synthetic."""
import asyncio
import importlib
from datetime import datetime, timezone
from itertools import count
from unittest.mock import AsyncMock

import pytest
from aiogram.types import CallbackQuery, Chat, Message, Update, User


@pytest.mark.parametrize("scenario", [
    "single", "two_books", "switch_new", "new_tag", "untagged_restart",
    "stale_error", "ack_order", "ack_restart", "menu", "command",
    "menu_ack", "menu_api", "menu_api_error", "child_ack",
])
def test_latest_navigation_controls_invoice(monkeypatch, tmp_path, scenario):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:SYNTHETIC_TEST_ONLY")
    app = importlib.import_module("bot.bot")
    monkeypatch.setattr(app, "STEP_IMAGES_DIR", tmp_path)
    buyer = User(id=831406, first_name="Synthetic", is_bot=False)
    sender = User(id=app.bot.id, first_name="Bot", is_bot=True)
    private = Chat(id=buyer.id, type="private")
    events = count(1)
    invoices = []
    defaults = dict(age=7, gender="female", style="adventure", image_style="watercolor",
                    purpose="friendship", favorite_animal="cat", favorite_color="blue",
                    hobby="music", favorite_place="park", parent_note=None,
                    photo_file_id=None, photo_consent=False, photo_enabled=False,
                    can_continue=True, child_id=3, child_name="Synthetic", episode_number=1)
    catalogue = {n: dict(defaults, story_id=n, title=f"Book {n}") for n in (10, 20)}

    async def exercise():
        entered, release = asyncio.Event(), asyncio.Event()

        async def transport(bot, method, *args, **kwargs):
            if (method.__api_method__ == "answerCallbackQuery"
                    and method.callback_query_id == "old"
                    and scenario in {"ack_order", "ack_restart", "menu_ack", "child_ack"}):
                entered.set()
                await release.wait()
            return True

        sent = AsyncMock(side_effect=transport)
        monkeypatch.setattr(app.bot.session, "make_request", sent)

        async def backend(endpoint, payload):
            assert payload["external_user_id"] == str(buyer.id)
            if endpoint == "library":
                if scenario in {"menu_api", "menu_api_error"}:
                    entered.set()
                    await release.wait()
                    if scenario == "menu_api_error":
                        raise ValueError("Synthetic library failure")
                return {"books": list(catalogue.values()), "next_before_story_id": None}
            if endpoint.startswith("library/") and endpoint.endswith("/profile"):
                sid = int(endpoint.split("/")[1])
                if sid == 10 and scenario in {
                    "two_books", "switch_new", "new_tag", "untagged_restart",
                    "stale_error", "menu", "command",
                }:
                    entered.set()
                    await release.wait()
                    if scenario == "stale_error":
                        raise ValueError("Synthetic profile failure")
                return catalogue[sid]
            assert endpoint == "invoices"
            invoices.append(payload.copy())
            return dict(order_id=1, child_name=payload["child_name"], invoice_payload="fixture",
                        currency="XTR", photo_enabled=False, total_amount=150)

        monkeypatch.setattr(app, "_checkout_request", backend)

        def message(author, value):
            return Message(message_id=next(events), chat=private, date=datetime.now(timezone.utc),
                           from_user=author, text=value)

        async def say(value):
            await app.dp.feed_update(app.bot, Update(update_id=next(events), message=message(buyer, value)))

        async def tap(data, old=False):
            number = next(events)
            query = CallbackQuery(id="old" if old else str(number), from_user=buyer,
                                  chat_instance="synthetic", data=data,
                                  message=message(sender, "Synthetic buttons"))
            await app.dp.feed_update(app.bot, Update(update_id=number, callback_query=query))

        def messages():
            return [call.args[1] for call in sent.await_args_list
                    if call.args[1].__api_method__ == "sendMessage"]

        def photo_button():
            for method in reversed(messages()):
                if method.reply_markup:
                    for row in method.reply_markup.inline_keyboard:
                        for button in row:
                            if button.callback_data.startswith("photo:no:"):
                                return button.callback_data
            raise AssertionError("No photo choice")

        state = app.dp.fsm.get_context(bot=app.bot, chat_id=buyer.id, user_id=buyer.id)
        await state.clear()
        pending = None
        try:
            await say("/start clip_01a")
            expected_source = "clip_01a"
            mode, selected = "continue", 20
            if scenario == "single":
                selected = 10
                await tap("continue:10")
            else:
                action = ("pick_continue" if scenario in {"menu_ack", "menu_api", "menu_api_error"}
                          else "new_child" if scenario == "child_ack" else "continue:10")
                pending = asyncio.create_task(tap(action, old=True))
                await asyncio.wait_for(entered.wait(), 5)
                reset = scenario in {"new_tag", "ack_restart", "untagged_restart", "menu", "command"}
                if scenario in {"new_tag", "ack_restart", "untagged_restart"}:
                    expected_source = None if scenario == "untagged_restart" else "clip_02b"
                    await say("/start" + (" " + expected_source if expected_source else ""))
                elif scenario == "menu":
                    await tap("pick_continue")
                elif scenario == "command":
                    await say("/books")
                elif scenario == "switch_new":
                    mode = "new"
                    await tap("new_from:20")
                else:
                    await tap("continue:20")
                before = len(messages())
                release.set()
                await asyncio.wait_for(pending, 5)
                assert len(messages()) == before, "obsolete navigation emitted a new screen"
                data = await state.get_data()
                if reset:
                    assert data.get("selected_story_id") is None
                    assert data.get("source_story_id") is None
                    assert data.get("source_code") == expected_source
                    await tap("continue:20")
            data = await state.get_data()
            assert data["selected_story_id"] == selected
            assert data["story_mode"] == mode
            assert data.get("source_code") == expected_source
            assert data.get("source_story_id") == (selected if mode == "continue" else None)
            await tap(f"keep:{mode}:{selected}:" + (await state.get_data())["form_nonce"])
            await tap(photo_button())
            invoice, = invoices
            assert invoice["child_id"] == 3
            assert invoice["story_mode"] == mode
            assert invoice.get("source_story_id") == (selected if mode == "continue" else None)
            assert invoice.get("source_code") == expected_source
            assert ("source_code" in invoice) == bool(expected_source)
            assert await state.get_state() == app.Form.awaiting_payment.state
        finally:
            release.set()
            if pending is not None:
                if not pending.done():
                    pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            await state.clear()

    asyncio.run(exercise())


@pytest.mark.parametrize("failure,spent,mode", [
    ("timeout", False, "continue"),
    ("malformed", False, "continue"),
    ("unavailable", False, "continue"),
    ("timeout", True, "continue"),
    ("unavailable", True, "new"),
    ("malformed", False, "new"),
])
def test_failed_profile_invalidates_old_invoice_button(monkeypatch, tmp_path, failure, spent, mode):
    """The actual dispatcher must never invoice an abandoned form after a failed selection."""
    import httpx

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:SYNTHETIC_TEST_ONLY")
    app = importlib.import_module("bot.bot")
    monkeypatch.setattr(app, "STEP_IMAGES_DIR", tmp_path)
    buyer = User(id=831409, first_name="Synthetic", is_bot=False)
    sender = User(id=app.bot.id, first_name="Bot", is_bot=True)
    private = Chat(id=buyer.id, type="private")
    seq = count(1)
    invoices = []
    sent = AsyncMock(return_value=True)
    monkeypatch.setattr(app.bot.session, "make_request", sent)

    async def backend(endpoint, payload):
        assert payload["external_user_id"] == str(buyer.id)
        if endpoint.startswith("library/"):
            sid = int(endpoint.split("/")[1])
            if sid == 10 and failure == "timeout":
                raise httpx.ReadTimeout("Synthetic timeout")
            return dict(story_id=999 if sid == 10 and failure == "malformed" else sid,
                        child_id=3, child_name="Synthetic", title="Synthetic book",
                        age=7, gender="female", style="adventure", image_style="watercolor",
                        purpose="friendship", photo_enabled=False, photo_consent=False,
                        can_continue=not (sid == 10 and failure == "unavailable"))
        assert endpoint == "invoices"
        invoices.append(payload.copy())
        return dict(order_id=2, child_name=payload["child_name"], invoice_payload="fixture",
                    currency="XTR", photo_enabled=False, total_amount=150)

    monkeypatch.setattr(app, "_checkout_request", backend)

    async def tap(data):
        query = CallbackQuery(id=str(next(seq)), from_user=buyer, chat_instance="synthetic",
                              data=data, message=Message(message_id=next(seq), chat=private,
                              date=datetime.now(timezone.utc), from_user=sender, text="Synthetic button"))
        await app.dp.feed_update(app.bot, Update(update_id=next(seq), callback_query=query))

    async def exercise():
        state = app.dp.fsm.get_context(bot=app.bot, chat_id=buyer.id, user_id=buyer.id)
        old = "a" * 32
        form = dict(form_nonce=old, invoice_request_id=old, child_id=3, child_name="Synthetic",
                    story_mode="continue", source_story_id=5, selected_story_id=5,
                    source_code="clip_01a", age=7, gender="female", style="adventure",
                    image_style="watercolor", purpose="friendship", photo_enabled=False)
        if spent:
            form.update(order_id=1, invoice_payload="old-fixture")
        await state.clear()
        await state.set_data(form)
        await state.set_state(app.Form.invoice_retry)
        try:
            await tap("continue:10")
            expected = {} if spent else {"source_code": "clip_01a"}
            assert await state.get_state() is None
            assert await state.get_data() == expected
            await tap(f"invoice:{old}")
            assert not invoices
            assert not any(c.args[1].__api_method__ == "sendInvoice" for c in sent.await_args_list)
            await tap(("continue:" if mode == "continue" else "new_from:") + "20")
            data = await state.get_data()
            assert data["selected_story_id"] == 20
            assert data["form_nonce"] != old
            assert data.get("source_code") == expected.get("source_code")
            await tap(f"invoice:{old}")
            assert not invoices
            await tap(f"keep:{mode}:20:" + (await state.get_data())["form_nonce"])
            photo = next(b.callback_data for c in reversed(sent.await_args_list)
                         if c.args[1].__api_method__ == "sendMessage" and c.args[1].reply_markup
                         for row in c.args[1].reply_markup.inline_keyboard for b in row
                         if b.callback_data and b.callback_data.startswith("photo:no:"))
            await tap(photo)
            invoice, = invoices
            assert invoice["child_id"] == 3
            assert invoice["story_mode"] == mode
            assert invoice.get("source_story_id") == (20 if mode == "continue" else None)
            assert invoice.get("source_code") == expected.get("source_code")
            assert invoice["client_request_id"] != old
            assert await state.get_state() == app.Form.awaiting_payment.state
        finally:
            await state.clear()

    asyncio.run(exercise())


@pytest.mark.parametrize("old_action", ["invoice", "photo"])
@pytest.mark.parametrize("mode", ["new", "continue"])
@pytest.mark.parametrize("failure", [False, True])
def test_pending_selection_blocks_abandoned_invoice(monkeypatch, tmp_path, old_action, mode, failure):
    """An old button cannot create a durable invoice while a new profile is loading."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:SYNTHETIC_TEST_ONLY")
    app = importlib.import_module("bot.bot")
    monkeypatch.setattr(app, "STEP_IMAGES_DIR", tmp_path)
    buyer = User(id=831410, first_name="Synthetic", is_bot=False)
    sender = User(id=app.bot.id, first_name="Bot", is_bot=True)
    private = Chat(id=buyer.id, type="private")
    seq = count(1)
    invoices = []
    sent = AsyncMock(return_value=True)
    monkeypatch.setattr(app.bot.session, "make_request", sent)

    async def exercise():
        entered, release = asyncio.Event(), asyncio.Event()

        async def backend(endpoint, payload):
            assert payload["external_user_id"] == str(buyer.id)
            if endpoint.startswith("library/"):
                sid = int(endpoint.split("/")[1])
                if sid == 10:
                    entered.set()
                    await release.wait()
                    if failure:
                        raise ValueError("Synthetic profile failure")
                return dict(story_id=sid, child_id=3, child_name="Synthetic",
                            title="Synthetic book", age=7, gender="female",
                            style="adventure", image_style="watercolor",
                            purpose="friendship", photo_enabled=False,
                            photo_consent=False, can_continue=True)
            assert endpoint == "invoices"
            invoices.append(payload.copy())
            return dict(order_id=2, child_name=payload["child_name"],
                        invoice_payload="fixture", currency="XTR",
                        photo_enabled=False, total_amount=150)

        monkeypatch.setattr(app, "_checkout_request", backend)

        async def tap(data):
            query = CallbackQuery(id=str(next(seq)), from_user=buyer,
                                  chat_instance="synthetic", data=data,
                                  message=Message(message_id=next(seq), chat=private,
                                                  date=datetime.now(timezone.utc),
                                                  from_user=sender, text="Synthetic button"))
            await app.dp.feed_update(app.bot, Update(update_id=next(seq), callback_query=query))

        state = app.dp.fsm.get_context(bot=app.bot, chat_id=buyer.id, user_id=buyer.id)
        old = "a" * 32
        await state.clear()
        await state.set_data(dict(form_nonce=old, invoice_request_id=old, child_id=3,
                                  child_name="Synthetic", story_mode="continue",
                                  source_story_id=5, selected_story_id=5,
                                  source_code="clip_01a", age=7, gender="female",
                                  style="adventure", image_style="watercolor",
                                  purpose="friendship", photo_enabled=False))
        await state.set_state(app.Form.invoice_retry if old_action == "invoice" else app.Form.photo_choice)
        prefix = "continue:" if mode == "continue" else "new_from:"
        pending = asyncio.create_task(tap(prefix + "10"))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            await tap(f"invoice:{old}" if old_action == "invoice" else f"photo:no:{old}")
            assert not invoices, "abandoned form reached the durable invoice endpoint"
            assert not any(c.args[1].__api_method__ == "sendInvoice" for c in sent.await_args_list)
            release.set()
            await asyncio.wait_for(pending, 5)
            selected = 10
            if failure:
                assert await state.get_state() is None
                await tap(prefix + "20")
                selected = 20
            data = await state.get_data()
            assert data["selected_story_id"] == selected
            assert data["form_nonce"] != old
            assert data["source_code"] == "clip_01a"
            await tap(f"keep:{mode}:{selected}:" + (await state.get_data())["form_nonce"])
            photo = next(b.callback_data for c in reversed(sent.await_args_list)
                         if c.args[1].__api_method__ == "sendMessage" and c.args[1].reply_markup
                         for row in c.args[1].reply_markup.inline_keyboard for b in row
                         if b.callback_data and b.callback_data.startswith("photo:no:"))
            await tap(photo)
            invoice, = invoices
            assert invoice["child_id"] == 3
            assert invoice["story_mode"] == mode
            assert invoice.get("source_story_id") == (selected if mode == "continue" else None)
            assert invoice["source_code"] == "clip_01a"
            assert invoice["client_request_id"] != old
            assert await state.get_state() == app.Form.awaiting_payment.state
        finally:
            release.set()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            await state.clear()

    asyncio.run(exercise())


@pytest.mark.parametrize("action", ["keep", "edit"])
@pytest.mark.parametrize("mode", ["new", "continue"])
@pytest.mark.parametrize("case", ["reselect", "pending", "legacy"])
def test_profile_confirmation_is_bound_to_form_nonce(monkeypatch, tmp_path, action, mode, case):
    """Old profile confirmation must not advance a newer or pending form, even for the same book."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:SYNTHETIC_TEST_ONLY")
    app = importlib.import_module("bot.bot")
    monkeypatch.setattr(app, "STEP_IMAGES_DIR", tmp_path)
    buyer = User(id=831411, first_name="Synthetic", is_bot=False)
    sender = User(id=app.bot.id, first_name="Bot", is_bot=True)
    private = Chat(id=buyer.id, type="private")
    seq = count(1)
    invoices = []
    receipts = {}

    async def transport(bot, method, **kwargs):
        if method.__api_method__ == "sendMessage":
            receipt = Message(message_id=next(seq), chat=private, date=datetime.now(timezone.utc),
                              from_user=sender, text=method.text).as_(bot)
            receipts[receipt.message_id] = receipt
            return receipt
        return True

    sent = AsyncMock(side_effect=transport)
    monkeypatch.setattr(app.bot.session, "make_request", sent)

    async def exercise():
        entered, release = asyncio.Event(), asyncio.Event()
        async def backend(endpoint, payload):
            assert payload["external_user_id"] == str(buyer.id)
            if endpoint.startswith("library/"):
                sid = int(endpoint.split("/")[1])
                if sid == 20 and case == "pending":
                    entered.set()
                    await release.wait()
                return dict(story_id=sid, child_id=3, child_name="Synthetic",
                            title="Synthetic book", age=7, gender="female",
                            style="adventure", image_style="watercolor",
                            purpose="friendship", photo_enabled=False,
                            photo_consent=False, can_continue=True)
            assert endpoint == "invoices"
            invoices.append(payload.copy())
            return dict(order_id=3, child_name=payload["child_name"],
                        invoice_payload="fixture", currency="XTR",
                        photo_enabled=False, total_amount=150)

        monkeypatch.setattr(app, "_checkout_request", backend)

        async def tap(data):
            query = CallbackQuery(id=str(next(seq)), from_user=buyer,
                                  chat_instance="synthetic", data=data,
                                  message=Message(message_id=next(seq), chat=private,
                                                  date=datetime.now(timezone.utc),
                                                  from_user=sender, text="Synthetic button"))
            await app.dp.feed_update(app.bot, Update(update_id=next(seq), callback_query=query))

        async def say(value):
            binding = (await state.get_data())["text_question"]
            receipt = receipts[binding["message_id"]]
            assert receipt.chat.id == private.id
            msg = Message(message_id=next(seq), chat=private, date=datetime.now(timezone.utc),
                          from_user=buyer, text=value, reply_to_message=receipt)
            await app.dp.feed_update(app.bot, Update(update_id=next(seq), message=msg))

        def current(prefix):
            return next(b.callback_data for c in reversed(sent.await_args_list)
                        if c.args[1].__api_method__ == "sendMessage" and getattr(c.args[1].reply_markup, "inline_keyboard", None)
                        for row in c.args[1].reply_markup.inline_keyboard for b in row
                        if b.callback_data and b.callback_data.startswith(prefix))

        def message_count():
            return sum(c.args[1].__api_method__ == "sendMessage" for c in sent.await_args_list)

        state = app.dp.fsm.get_context(bot=app.bot, chat_id=buyer.id, user_id=buyer.id)
        await state.clear()
        await state.update_data(source_code="clip_01a")
        select = "continue:" if mode == "continue" else "new_from:"
        pending = None
        try:
            await tap(select + "10")
            old = current(f"{action}:{mode}:10:")
            first_nonce = (await state.get_data())["form_nonce"]
            assert old.endswith(first_nonce)
            if case == "pending":
                pending = asyncio.create_task(tap(select + "20"))
                await asyncio.wait_for(entered.wait(), 5)
            else:
                await tap(select + "10")
                assert (await state.get_data())["form_nonce"] != first_nonce
            before = await state.get_data()
            count_before = message_count()
            await tap(f"{action}:{mode}:10" if case == "legacy" else old)
            assert await state.get_state() == app.Form.profile_options.state
            assert await state.get_data() == before
            assert message_count() == count_before
            assert sent.await_args.args[1].__api_method__ == "answerCallbackQuery"
            assert sent.await_args.args[1].show_alert is True
            assert not invoices
            if pending:
                release.set()
                await asyncio.wait_for(pending, 5)
            selected = 20 if case == "pending" else 10
            fresh = current(f"{action}:{mode}:{selected}:")
            assert fresh != old and len(fresh.encode()) <= 64
            await tap(fresh)
            if action == "edit":
                assert await state.get_state() == app.Form.purpose.state
                for option in ("purpose:bedtime", "style:adventure", "img_style:watercolor"):
                    await tap(current(option + ":"))
                if mode == "new":
                    # A new story can edit all preferences, not just genre and art.
                    assert await state.get_state() == app.Form.animal.state
                    await say("лиса")
                    assert await state.get_state() == app.Form.color.state
                    await tap(current("color:зелёный"))
                    assert await state.get_state() == app.Form.hobby.state
                    await tap(current("hobby:рисование"))
                    assert await state.get_state() == app.Form.place.state
                    await tap(current("place:лес"))
            assert await state.get_state() == app.Form.photo_choice.state
            await tap(current("photo:no:"))
            invoice, = invoices
            assert invoice["child_id"] == 3 and invoice["story_mode"] == mode
            assert invoice.get("source_story_id") == (selected if mode == "continue" else None)
            assert invoice["source_code"] == "clip_01a"
            if action == "edit" and mode == "new":
                assert invoice["favorite_animal"] == "лиса"
                assert invoice["favorite_color"] == "зелёный"
                assert invoice["hobby"] == "рисование"
                assert invoice["favorite_place"] == "лес"
            assert await state.get_state() == app.Form.awaiting_payment.state
        finally:
            release.set()
            if pending is not None:
                if not pending.done():
                    pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            await state.clear()

    asyncio.run(exercise())
