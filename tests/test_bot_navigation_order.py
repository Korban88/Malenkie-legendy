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
            await tap(f"keep:{mode}:{selected}")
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
