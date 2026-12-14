"""Real dispatcher, synthetic Telegram transport and local payment events."""

import asyncio
import importlib
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram.types import CallbackQuery, Chat, Message, PreCheckoutQuery, RefundedPayment, SuccessfulPayment, Update, User

from bot.paid_inbox import PaidReceiptInbox


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:SYNTHETIC_TEST_ONLY")
    module = importlib.import_module("bot.bot")
    monkeypatch.setattr(module.bot.session, "make_request", AsyncMock(return_value=True))
    monkeypatch.setattr(module, "_checkout_request", AsyncMock(side_effect=TimeoutError))
    # Keep these dispatcher tests independent of POSIX file mode checks.
    class Storage:
        @contextmanager
        def db(self):
            with closing(sqlite3.connect(tmp_path / "events.db")) as db, db:
                yield db

    storage = Storage()
    with storage.db() as db:
        db.execute("CREATE TABLE refund_inbox (digest TEXT PRIMARY KEY, done INTEGER)")
    monkeypatch.setattr(module.dp, "refund_inbox", storage)
    monkeypatch.setattr(module.dp, "paid_inbox", PaidReceiptInbox(storage))
    return module


buyer = User(id=813711, first_name="Synthetic", is_bot=False)
chat = Chat(id=buyer.id, type="private")
invoice = "lk1:31:" + "a" * 32
payment = SuccessfulPayment(currency="XTR", total_amount=150, invoice_payload=invoice,
                            telegram_payment_charge_id="test-charge", provider_payment_charge_id="")


def message(**fields):
    return Message(message_id=100, date=datetime.now(timezone.utc), chat=chat, from_user=buyer, **fields)


async def tap(app, code, *, sender=buyer, accessible=True):
    query = CallbackQuery(id="1", from_user=sender, chat_instance="test", data=code,
                          message=message(text="menu") if accessible else None)
    await app.dp.feed_update(app.bot, Update(update_id=1, callback_query=query))
    result = app.bot.session.make_request.await_args.args[1]
    assert result.__api_method__ == "answerCallbackQuery" and result.show_alert
    return result.text


def test_captured_payment_blocks_same_invoice_during_backend_outage_after_restart(app, monkeypatch):
    async def exercise():
        paid = app.dp.paid_inbox
        paid.capture(message(successful_payment=payment))
        assert await paid.drain_once(app._checkout_request) == (0, 1)
        monkeypatch.setattr(app.dp, "paid_inbox", PaidReceiptInbox(paid.storage))
        monkeypatch.setattr(app, "_checkout_request", AsyncMock(return_value={"ok": True}))
        for payload, expected in [(invoice, False), ("lk1:32:" + "b" * 32, True)]:
            query = PreCheckoutQuery(id="1", from_user=buyer, currency="XTR",
                                     total_amount=150, invoice_payload=payload)
            await app.dp.feed_update(app.bot, Update(update_id=1, pre_checkout_query=query))
            response = app.bot.session.make_request.await_args.args[1]
            assert response.ok is expected
            if not expected:
                assert "/paysupport" in response.error_message

    asyncio.run(exercise())


def test_paid_event_retires_retry_even_while_backend_is_down(app):
    async def exercise():
        state = app.dp.fsm.get_context(bot=app.bot, chat_id=buyer.id, user_id=buyer.id)
        try:
            await state.set_state(app.Form.invoice_retry)
            await state.set_data({"order_id": 31, "invoice_payload": invoice, "invoice_request_id": "b" * 32})
            await app.dp.feed_update(app.bot, Update(update_id=1, message=message(successful_payment=payment)))
            assert "/books" in await tap(app, "invoice:" + "b" * 32)
            await app.dp.feed_update(app.bot, Update(update_id=2, message=message(text="Где книга?")))
            answer = app.bot.session.make_request.await_args.args[1].text
            assert "повторно платить не нужно" in answer and "/paysupport" in answer
            assert [c.args[0] for c in app._checkout_request.await_args_list] == ["receipts"]
        finally:
            await state.clear()

    asyncio.run(exercise())


def test_bot_authored_refund_retires_only_the_recipient_invoice(app, monkeypatch):
    inbox = Mock(drain_once=AsyncMock(return_value=(1, 0)))
    monkeypatch.setattr(app.dp, "refund_inbox", inbox)
    refund = RefundedPayment(currency="XTR", total_amount=150, invoice_payload=invoice,
                             telegram_payment_charge_id="test-charge")
    service = User(id=app.bot.id, is_bot=True, first_name="Synthetic")

    async def exercise():
        state = app.dp.fsm.get_context(bot=app.bot, chat_id=buyer.id, user_id=buyer.id)
        try:
            await state.set_state(app.Form.invoice_retry)
            await state.set_data({"order_id": 31, "invoice_payload": invoice, "invoice_request_id": "b" * 32})
            event = Message(message_id=101, date=datetime.now(timezone.utc), chat=chat,
                            from_user=service, refunded_payment=refund)
            await app.dp.feed_update(app.bot, Update(update_id=2, message=event))
            assert await state.get_data() == {"order_id": 31}
            assert "/books" in await tap(app, "invoice:" + "b" * 32)
            app._checkout_request.assert_not_awaited()
        finally:
            await state.clear()

    asyncio.run(exercise())


def test_private_review_is_durable_deduplicated_and_does_not_refund_or_change_form(app, monkeypatch):
    async def exercise():
        state = app.dp.fsm.get_context(bot=app.bot, chat_id=buyer.id, user_id=buyer.id)
        form = {"child_name": "Synthetic", "form_nonce": "a" * 32}
        try:
            await state.set_data(form)
            await state.set_state(app.Form.name)
            await app.dp.feed_update(app.bot, Update(update_id=1, message=message(text="/paysupport")))
            menu = app.bot.session.make_request.await_args.args[1].reply_markup
            assert {b.callback_data for row in menu.inline_keyboard for b in row} == {
                "support:delivery", "support:refund"}
            ticket = await tap(app, "support:refund")
            assert ticket == await tap(app, "support:refund")
            stranger = User(id=buyer.id + 1, is_bot=False, first_name="Synthetic")
            assert "личном чате" in await tap(app, "support:refund", sender=stranger)
            with app.dp.refund_inbox.db() as db:
                row, = db.execute("SELECT ticket,recipient,reason FROM payment_support")
                assert row[0] in ticket and row[1:] == (buyer.id, "refund")
                assert not db.execute("SELECT * FROM refund_inbox").fetchall()
            monkeypatch.setattr(app.dp, "refund_inbox", None)
            assert "Не удалось сохранить" in await tap(app, "support:delivery")
            assert await state.get_data() == form and await state.get_state() == app.Form.name.state
            app._checkout_request.assert_not_awaited()
        finally:
            await state.clear()

    asyncio.run(exercise())


def test_expired_and_inaccessible_buttons_have_recovery_instructions(app):
    async def exercise():
        assert "/start" in await tap(app, "age:7:" + "f" * 32)
        assert "/books" in await tap(app, "continue:31", accessible=False)
        app._checkout_request.assert_not_awaited()

    asyncio.run(exercise())
