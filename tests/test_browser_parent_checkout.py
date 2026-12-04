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
