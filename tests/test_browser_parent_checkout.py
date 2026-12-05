"""Browser preparation with real product ORM and isolated databases; no provider calls."""
import secrets

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.app.config import get_settings
from backend.app.db import get_db
from backend.app.models import Child, Order
from backend.app.routers.web_parent_session import COOKIE, make_parent_router
from backend.app.services.payment_service import prepared_input_digest
from test_telegram_checkout import checkout_engine, checkout_postgres


@pytest.mark.parametrize("fixture", ["checkout_engine", "checkout_postgres"])
@pytest.mark.parametrize("corruption", ["none", "amount", "questionnaire", "missing_digest"])
def test_parent_session_prepares_owned_order(request, monkeypatch, fixture, corruption):
    engine = request.getfixturevalue(fixture)
    cfg = get_settings()
    monkeypatch.setattr(cfg, "backend_internal_token", secrets.token_hex(32))
    monkeypatch.setattr(cfg, "web_session_issuer_token", secrets.token_hex(32))
    origin = "https://closed.example.invalid"
    app = FastAPI()
    app.include_router(make_parent_router(origin))

    def dependency():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_db] = dependency
    client = TestClient(app, base_url=origin)
    other = TestClient(app, base_url=origin)
    headers = {"Origin": origin}
    issuer = {"X-Legend-Web-Issuer-Key": cfg.web_session_issuer_token}
    login_path = "/api/internal/web/parent-session"
    profile_path = "/api/web/first-profile"
    prepare_path = "/api/web/prepare"
    profile = {"name": "Synthetic child", "age": 6, "gender": "neutral"}
    try:
        assert client.post(profile_path, headers=headers, json=profile).status_code == 401
        assert client.post(login_path, json={"parent_subject": "1" * 32}).status_code == 401
        assert client.post(login_path, headers=issuer, json={"parent_subject": "1" * 32}).status_code == 200
        assert client.post(profile_path, json=profile).status_code == 403
        created = client.post(profile_path, headers=headers, json=profile)
        assert created.status_code == 200, created.text
        child = created.json()["child_id"]
        assert other.post(login_path, headers=issuer, json={"parent_subject": "2" * 32}).status_code == 200
        stranger = other.post(profile_path, headers=headers, json=profile).json()["child_id"]
        assert child != stranger
        payload = {"child_id": child, "tariff": "story", "story_mode": "new",
                   "client_request_id": "a" * 32,
                   "questionnaire": {"purpose": "bedtime", "style": "adventure",
                                     "image_style": "watercolor", "favorite_color": "green"}}
        assert other.post(prepare_path, headers=headers, json=payload).status_code == 404
        assert client.post(prepare_path, headers=headers, json={**payload, "child_id": stranger}).status_code == 404
        response = client.post(prepare_path, headers=headers, json=payload)
        assert response.status_code == 200, response.text
        original = response.json()
        assert original["status"] == "created"
        assert original["money"]["minor_units"] == 35000
        assert "payment_url" not in original
        with Session(engine) as db:
            order = db.get(Order, original["order_id"])
            meta = dict(order.meta)
            assert meta["questionnaire_v1"]["purpose"] == "bedtime"
            assert meta["questionnaire_v1"]["photo_enabled"] is False
            assert meta["prepared_input_v1"] == prepared_input_digest(
                meta, order_id=order.id, owner_id=order.user_id, child_id=order.child_id,
                tariff=order.tariff, amount_rub=order.amount_rub, provider=order.provider)
            db.get(Child, child).name = "Changed synthetic profile"
            if corruption == "amount":
                order.amount_rub = 1
                meta["money_v1"] = {"currency": "RUB", "minor_units": 100}
            elif corruption == "questionnaire":
                meta["questionnaire_v1"] = {**meta["questionnaire_v1"], "purpose": "fear"}
            elif corruption == "missing_digest":
                meta.pop("prepared_input_v1")
            order.meta = meta
            db.commit()
        replay = client.post(prepare_path, headers=headers, json=payload)
        assert replay.status_code == (200 if corruption == "none" else 409), replay.text
        if corruption == "none":
            assert replay.json() == original
        with Session(engine) as db:
            order = db.get(Order, original["order_id"])
            assert db.scalar(select(func.count()).select_from(Order)) == 1
            assert order.status == "created" and order.provider_payment_id is None
            assert order.meta["questionnaire_v1"]["child_name"] == profile["name"]
        token = client.cookies.get(COOKIE)
        assert client.post("/api/web/logout", headers=headers).status_code == 200
        client.cookies.set(COOKIE, token)
        assert client.post(prepare_path, headers=headers, json=payload).status_code == 401
    finally:
        client.close()
        other.close()

@pytest.mark.parametrize("fixture", ["checkout_engine", "checkout_postgres"])
def test_browser_confirm_reserved_test_payment(request, monkeypatch, fixture):
    from backend.app.models import Story
    from backend.app.services.web_test_invoice import bind_test_invoice
    from test_web_test_invoice import _mock_invoice_readback, PAYMENT

    engine = request.getfixturevalue(fixture)
    cfg = get_settings()
    monkeypatch.setattr(cfg, "backend_internal_token", secrets.token_hex(32))
    monkeypatch.setattr(cfg, "web_session_issuer_token", secrets.token_hex(32))
    monkeypatch.setattr(cfg, "web_yookassa_test_readback_enabled", False)
    monkeypatch.setattr(cfg, "web_yookassa_test_account_id", "12345")
    monkeypatch.setattr(cfg, "web_yookassa_test_secret", "synthetic-key")
    origin = "https://closed.example.invalid"
    app = FastAPI()
    app.include_router(make_parent_router(origin))

    def dependency():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_db] = dependency
    client = TestClient(app, base_url=origin)
    other = TestClient(app, base_url=origin)
    headers = {"Origin": origin}
    issuer = {"X-Legend-Web-Issuer-Key": cfg.web_session_issuer_token}
    login_path = "/api/internal/web/parent-session"
    path = "/api/web/confirm-test-payment"
    profile = {"name": "Synthetic child", "age": 6, "gender": "neutral"}
    # Block any real provider call even if an unexpected path reaches the adapter.
    from backend.app.services import yookassa_test_readback as adapter
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected external provider call")
    monkeypatch.setattr(adapter.http.client, "HTTPSConnection", forbidden)
    try:
        assert client.post(path, headers=headers, json={"order_id": 1}).status_code == 401
        assert client.post(login_path, headers=issuer, json={"parent_subject": "1" * 32}).status_code == 200
        assert other.post(login_path, headers=issuer, json={"parent_subject": "2" * 32}).status_code == 200
        child = client.post("/api/web/first-profile", headers=headers, json=profile).json()["child_id"]
        other.post("/api/web/first-profile", headers=headers, json=profile).raise_for_status()
        payload = {"child_id": child, "tariff": "story", "story_mode": "new",
                   "client_request_id": "a" * 32,
                   "questionnaire": {"purpose": "bedtime", "style": "adventure", "image_style": "watercolor"}}
        prepared = client.post("/api/web/prepare", headers=headers, json=payload)
        assert prepared.status_code == 200, prepared.text
        body = {"order_id": prepared.json()["order_id"]}
        assert client.post(path, headers=headers, json=body).status_code == 503
        monkeypatch.setattr(cfg, "web_yookassa_test_readback_enabled", True)
        assert client.post(path, json=body).status_code == 403
        assert other.post(path, headers=headers, json=body).status_code == 404
        assert client.post(path, headers=headers, json={**body, "payment_id": PAYMENT}).status_code == 422
        assert client.post(path, headers=headers, json=body).status_code == 409
        with Session(engine) as db:
            order = db.get(Order, body["order_id"])
            args = dict(order_id=order.id, owner_id=order.user_id, account_id="12345",
                        payment_id=PAYMENT, quote_digest=order.meta["prepared_input_v1"])
        with Session(engine) as db:
            bind_test_invoice(db, **args)
        pending = _mock_invoice_readback(monkeypatch, args, change={"status": "pending"})
        assert client.post(path, headers=headers, json=body).status_code == 409
        assert len(pending) == 1
        with Session(engine) as db:
            assert db.get(Order, body["order_id"]).status == "created"
        calls = _mock_invoice_readback(monkeypatch, args)
        for _ in range(2):
            confirmed = client.post(path, headers=headers, json=body)
            assert confirmed.status_code == 200, confirmed.text
            assert confirmed.json() == {**body, "status": "paid"}
            assert confirmed.headers["cache-control"] == "no-store"
        assert len(calls) == 2
        with Session(engine) as db:
            order = db.get(Order, body["order_id"])
            assert order.status == "paid"
            assert order.meta["rub_production_v1"] == "unstarted"
            assert order.meta["yookassa_test_receipt_v1"] == order.meta["yookassa_test_invoice_v1"]
        refunded = _mock_invoice_readback(monkeypatch, args, change={
            "refunded_amount": {"value": "350.00", "currency": "RUB"}})
        for _ in range(2):
            response = client.post(path, headers=headers, json=body)
            assert response.status_code == 200, response.text
            assert response.json() == {**body, "status": "refunded"}
        assert len(refunded) == 1
        with Session(engine) as db:
            assert db.get(Order, body["order_id"]).status == "refunded"
            assert db.scalar(select(func.count()).select_from(Story)) == 0
        token = client.cookies.get(COOKIE)
        client.post("/api/web/logout", headers=headers).raise_for_status()
        client.cookies.set(COOKIE, token)
        assert client.post(path, headers=headers, json=body).status_code == 401
    finally:
        client.close()
        other.close()


@pytest.mark.parametrize("fixture", ["checkout_engine", "checkout_postgres"])
def test_browser_open_test_invoice_recovers_after_lost_response(request, monkeypatch, fixture):
    from backend.app.services import yookassa_test_transport as transport
    from test_web_test_invoice import _mock_invoice_readback, PAYMENT

    engine = request.getfixturevalue(fixture)
    cfg = get_settings()
    monkeypatch.setattr(cfg, "backend_internal_token", secrets.token_hex(32))
    monkeypatch.setattr(cfg, "web_session_issuer_token", secrets.token_hex(32))
    monkeypatch.setattr(cfg, "web_yookassa_test_creation_enabled", False)
    monkeypatch.setattr(cfg, "web_yookassa_test_readback_enabled", True)
    monkeypatch.setattr(cfg, "web_yookassa_test_account_id", "12345")
    monkeypatch.setattr(cfg, "web_yookassa_test_secret", "test_synthetic")
    origin = "https://closed.example.invalid"
    app = FastAPI()
    app.include_router(make_parent_router(origin))
    def dependency():
        with Session(engine) as db:
            yield db
    app.dependency_overrides[get_db] = dependency
    posts, reads = [], []
    saved = {}
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected external provider call")
    monkeypatch.setattr(transport.http.client, "HTTPSConnection", forbidden)
    def post(self, *, account_id, idempotency_key, request):
        assert account_id == "12345"
        posts.append((idempotency_key, request))
        assert request["confirmation"]["return_url"] == origin + "/"
        saved.update(id=PAYMENT, test=True, amount=request["amount"],
                     recipient={"account_id": account_id}, metadata=request["metadata"],
                     status="pending", paid=False,
                     confirmation={"type": "redirect", "confirmation_url": "https://yoomoney.ru/test"})
        if len(posts) == 1:
            raise transport.TestTransportRejected("Synthetic lost response")
        return dict(saved)
    def get(self, *, account_id, payment_id):
        reads.append((account_id, payment_id))
        return dict(saved)
    monkeypatch.setattr(transport.TestShopTransport, "post_test_payment", post)
    monkeypatch.setattr(transport.TestShopTransport, "get_test_payment", get)
    headers = {"Origin": origin}
    issuer = {"X-Legend-Web-Issuer-Key": cfg.web_session_issuer_token}
    path = "/api/web/open-test-invoice"
    with TestClient(app, base_url=origin) as client, TestClient(app, base_url=origin) as other:
        assert client.post(path, headers=headers, json={"order_id": 1}).status_code == 401
        for c, subject in ((client, "1"*32), (other, "2"*32)):
            c.post("/api/internal/web/parent-session", headers=issuer,
                   json={"parent_subject": subject}).raise_for_status()
        profile = client.post("/api/web/first-profile", headers=headers,
                              json={"name": "Synthetic child", "age": 6, "gender": "neutral"})
        profile.raise_for_status()
        prepared = client.post("/api/web/prepare", headers=headers, json={
            "child_id": profile.json()["child_id"], "tariff": "story", "story_mode": "new",
            "client_request_id": "a"*32, "questionnaire": {
                "purpose": "bedtime", "style": "adventure", "image_style": "watercolor"}})
        prepared.raise_for_status()
        body = {"order_id": prepared.json()["order_id"]}
        assert client.post(path, headers=headers, json=body).status_code == 503
        monkeypatch.setattr(cfg, "web_yookassa_test_creation_enabled", True)
        assert client.post(path, json=body).status_code == 403
        assert other.post(path, headers=headers, json=body).status_code == 404
        assert client.post(path, headers=headers, json={**body, "amount": 1}).status_code == 422
        assert not posts and not reads
        assert client.post(path, headers=headers, json=body).status_code == 409
        with Session(engine) as db:
            order = db.get(Order, body["order_id"])
            assert order.status == "created" and order.provider_payment_id is None
            assert order.meta["yookassa_test_creation_v1"]["idempotency_key"] == posts[0][0]
        for _ in range(2):
            opened = client.post(path, headers=headers, json=body)
            assert opened.status_code == 200, opened.text
            assert opened.json() == {**body, "status": "payment_required",
                                     "payment_url": "https://yoomoney.ru/test"}
            assert opened.headers["cache-control"] == "no-store"
        assert len(posts) == 2 and posts[0] == posts[1]
        assert reads == [("12345", PAYMENT)]
        with Session(engine) as db:
            order = db.get(Order, body["order_id"])
            assert order.status == "created" and order.provider_payment_id == PAYMENT
            args = dict(order_id=order.id, owner_id=order.user_id, account_id="12345",
                        payment_id=PAYMENT, quote_digest=order.meta["prepared_input_v1"])
        saved.update(status="succeeded", paid=True)
        assert client.post(path, headers=headers, json=body).json() == {
            **body, "status": "verification_required"}
        _mock_invoice_readback(monkeypatch, args)
        response = client.post("/api/web/confirm-test-payment", headers=headers, json=body)
        assert response.json() == {**body, "status": "paid"}
        assert len(posts) == 2
        with Session(engine) as db:
            order = db.get(Order, body["order_id"])
            assert order.status == "paid"
            assert order.meta["rub_production_v1"] == "unstarted"
