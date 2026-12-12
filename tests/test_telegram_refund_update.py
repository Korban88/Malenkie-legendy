"""Synthetic Telegram refund update through Dispatcher, authenticated API and isolated DB."""
import asyncio
import importlib
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from aiogram.types import Chat, Message, RefundedPayment, Update, User
from fastapi import FastAPI
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.app import internal_auth
from backend.app.db import get_db
from backend.app.models import Order, Story
from backend.app.routers.payment import router
from backend.app.services.telegram_checkout import accept_telegram_receipt, create_telegram_invoice
from test_telegram_checkout import checkout_engine, checkout_postgres, payment, questionnaire


@pytest.mark.parametrize("fixture", ["checkout_engine", "checkout_postgres"])
def test_refund_service_message_is_authenticated_and_durable(request, fixture, monkeypatch, tmp_path):
    engine = request.getfixturevalue(fixture)
    buyer_id = 831722
    key = "test-only-confirmed-refund-" + "x" * 32
    monkeypatch.setattr(internal_auth, "get_settings", lambda: SimpleNamespace(backend_internal_token=key))
    with Session(engine) as db:
        invoice = create_telegram_invoice(db, questionnaire(external_user_id=str(buyer_id), story_mode="new"))
        event = payment(invoice, external_user_id=str(buyer_id), telegram_payment_charge_id="synthetic-refund-event")
        receipt = accept_telegram_receipt(db, event)
        before = dict(db.get(Order, invoice["order_id"]).meta)

    api = FastAPI()
    api.include_router(router)

    def sessions():
        with Session(engine) as db:
            yield db

    api.dependency_overrides[get_db] = sessions
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:SYNTHETIC_TEST_ONLY")
    bot = importlib.import_module("bot.bot")
    inbox = bot.RefundInbox(tmp_path / "private" / "refunds.sqlite3")
    monkeypatch.setattr(bot.dp, "refund_inbox", inbox)
    monkeypatch.setattr(bot, "BACKEND_URL", "http://refund.test")
    monkeypatch.setattr(bot, "BACKEND_INTERNAL_TOKEN", key)
    original_client = httpx.AsyncClient
    transport = httpx.ASGITransport(app=api)
    requests = []

    async def observe(req):
        requests.append(req.url.path)

    def client(**kwargs):
        return original_client(transport=transport, event_hooks={"request": [observe]}, **kwargs)

    monkeypatch.setattr(bot, "httpx", SimpleNamespace(AsyncClient=client))
    forbidden = AsyncMock(side_effect=AssertionError("No external Telegram calls"))
    monkeypatch.setattr(bot.bot.session, "make_request", forbidden)
    buyer = User(id=buyer_id, is_bot=False, first_name="Synthetic")
    service = User(id=bot.bot.id, is_bot=True, first_name="Synthetic bot")
    chat = Chat(id=buyer_id, type="private")
    refunded = RefundedPayment(currency="XTR", total_amount=invoice["total_amount"],
                               invoice_payload=invoice["invoice_payload"],
                               telegram_payment_charge_id=event["telegram_payment_charge_id"])
    path = "/api/payments/telegram/refund-receipts"
    headers = {"X-Legend-Internal-Key": key}

    async def exercise():
        state = bot.dp.fsm.get_context(bot=bot.bot, chat_id=buyer_id, user_id=buyer_id)
        await state.clear()
        form = {"form_nonce": "a" * 32, "child_name": "Synthetic next", "source_code": "clip_01a"}
        try:
            await state.set_state(bot.Form.name)
            await state.set_data(form)
            async with original_client(transport=transport, base_url="http://refund.test") as http:
                assert (await http.post(path, json=event)).status_code == 401
                assert (await http.post(path, json={**event, "external_user_id": "831723"},
                                        headers=headers)).status_code == 400
                assert (await http.post(path, json={**event, "total_amount": True},
                                        headers=headers)).status_code == 422
            with Session(engine) as db:
                assert db.get(Order, invoice["order_id"]).status == "paid"
            for index, sender in enumerate((service, buyer), start=1):
                message = Message(message_id=500 + index, chat=chat, date=datetime.now(timezone.utc),
                                  from_user=sender, refunded_payment=refunded)
                await bot.dp.feed_update(bot.bot, Update(update_id=500 + index, message=message))
            assert requests == [path]
            assert inbox.pending(now=float('inf')) == []
            assert await state.get_state() == bot.Form.name.state
            assert await state.get_data() == form
            with Session(engine) as db:
                order = db.get(Order, invoice["order_id"])
                assert order.status == "refunded"
                assert order.meta == {**before, "telegram_refund_v1": {
                    "version": 1, "currency": "XTR", "minor_units": invoice["total_amount"],
                    "telegram_payment_charge_id": event["telegram_payment_charge_id"]}}
                assert db.scalar(select(func.count()).select_from(Story)) == 0
            async with original_client(transport=transport, base_url="http://refund.test") as http:
                replay = await http.post(path, json=event, headers=headers)
                assert replay.status_code == 200 and replay.json() == {
                    "order_id": invoice["order_id"], "status": "refunded", "replayed": True}
                delayed = await http.post("/api/payments/telegram/receipts", json=event, headers=headers)
                assert delayed.status_code == 400
            forbidden.assert_not_awaited()
        finally:
            await state.clear()

    asyncio.run(exercise())


def test_refund_backend_unavailable_does_not_change_form_or_send_success(monkeypatch, caplog, tmp_path):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456789:SYNTHETIC_TEST_ONLY")
    bot = importlib.import_module("bot.bot")
    inbox = bot.RefundInbox(tmp_path / "private" / "refunds.sqlite3")
    monkeypatch.setattr(bot.dp, "refund_inbox", inbox)
    backend = AsyncMock(side_effect=OSError("Synthetic backend outage"))
    monkeypatch.setattr(bot, "_checkout_request", backend)
    outgoing = AsyncMock(side_effect=AssertionError("Unexpected outgoing Telegram call"))
    monkeypatch.setattr(bot.bot.session, "make_request", outgoing)
    buyer = User(id=831724, is_bot=False, first_name="Synthetic")
    chat = Chat(id=buyer.id, type="private")
    refund = RefundedPayment(currency="XTR", total_amount=150, invoice_payload="synthetic",
                             telegram_payment_charge_id="synthetic")

    async def exercise():
        state = bot.dp.fsm.get_context(bot=bot.bot, chat_id=buyer.id, user_id=buyer.id)
        await state.clear()
        try:
            await state.set_state(bot.Form.name)
            await state.set_data({"form_nonce": "b" * 32, "child_name": "New"})
            before = await state.get_data()
            await bot.dp.feed_update(bot.bot, Update(update_id=601, message=Message(
                message_id=601, chat=chat, date=datetime.now(timezone.utc), from_user=buyer,
                refunded_payment=refund)))
            assert backend.await_count == 1
            assert len(inbox.pending(now=float('inf'))) == 1
            assert await state.get_state() == bot.Form.name.state and await state.get_data() == before
            outgoing.assert_not_awaited()
        finally:
            await state.clear()

    asyncio.run(exercise())
    assert "Confirmed Telegram refund could not be recorded" in caplog.text
