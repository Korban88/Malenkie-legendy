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
from backend.app.routers.web_parent_session import COOKIE, FORM_GENERATION_HEADER, make_parent_router
from backend.app.services.payment_service import prepared_input_digest
from test_telegram_checkout import checkout_engine, checkout_postgres


def bind_form(client, headers):
    status = client.post("/api/web/session-status", headers=headers, json={})
    status.raise_for_status()
    generation = status.headers[FORM_GENERATION_HEADER]
    assert len(generation) == 64 and generation != client.cookies.get(COOKIE)
    client.headers[FORM_GENERATION_HEADER] = generation
    return generation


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
        status_path = "/api/web/session-status"
        assert client.post(status_path, headers=headers, json={}).status_code == 401
        assert client.post(profile_path, headers=headers, json=profile).status_code == 401
        assert client.post(login_path, json={"parent_subject": "1" * 32}).status_code == 401
        assert client.post(login_path, headers=issuer, json={"parent_subject": "1" * 32}).status_code == 200
        assert client.post(status_path, json={}).status_code == 403
        assert client.post(status_path, headers=headers, json={}).json() == {"status": "authenticated"}
        assert client.post(profile_path, json=profile).status_code == 403
        bind_form(client, headers)
        created = client.post(profile_path, headers=headers, json=profile)
        assert created.status_code == 200, created.text
        child = created.json()["child_id"]
        assert other.post(login_path, headers=issuer, json={"parent_subject": "2" * 32}).status_code == 200
        bind_form(other, headers)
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
        status = client.post(status_path, headers=headers, json={"order_id": original["order_id"]})
        assert status.status_code == 200 and status.headers["cache-control"] == "no-store"
        assert {k: status.json()[k] for k in ("status", "order_id", "money")} == {
            "status": "authenticated", "order_id": original["order_id"], "money": original["money"]}
        assert other.post(status_path, headers=headers, json={"order_id": original["order_id"]}).status_code == 404
        assert client.post(status_path, headers=headers, json={"order_id": True}).status_code == 422
        lookup = {"client_request_id": payload["client_request_id"]}
        recovered = client.post(status_path, headers=headers, json=lookup)
        assert recovered.status_code == 200 and recovered.headers["cache-control"] == "no-store"
        assert status.json() == recovered.json()
        digest = recovered.json()["checkout_digest"]
        assert len(digest) == 64 and all(c in "0123456789abcdef" for c in digest)
        assert response.headers["cache-control"] == "private, no-store"
        for key in ("checkout_status", "checkout_questionnaire", "checkout_choice", "checkout_digest"):
            assert original[key] == recovered.json()[key]
        assert recovered.json() == {"status": "authenticated", "order_id": original["order_id"],
            "money": original["money"], "checkout_status": "created", "checkout_digest": digest,
            "checkout_choice": {"child_id": child, "story_mode": "new", "source_story_id": None},
            "checkout_questionnaire": {"child_name": profile["name"], "age": profile["age"],
                "gender": profile["gender"], "purpose": "bedtime", "style": "adventure",
                "image_style": "watercolor", "favorite_color": "green", "favorite_animal": None,
                "hobby": None, "favorite_place": None, "parent_note": None}}
        assert other.post(status_path, headers=headers, json=lookup).json() == {"status": "authenticated"}
        assert client.post(status_path, headers=headers, json={"client_request_id": "b" * 32}).json() == {"status": "authenticated"}
        assert client.post(status_path, headers=headers, json={"client_request_id": "invalid"}).status_code == 422
        assert client.post(status_path, headers=headers, json={**lookup, "order_id": original["order_id"]}).status_code == 422
        with Session(engine) as db:
            order = db.get(Order, original["order_id"])
            meta = dict(order.meta)
            assert meta["questionnaire_v1"]["purpose"] == "bedtime"
            assert meta["questionnaire_v1"]["photo_enabled"] is False
            assert digest == meta["prepared_input_v1"]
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
        readback = client.post(status_path, headers=headers, json=lookup)
        assert readback.status_code == (200 if corruption == "none" else 409)
        by_order = client.post(status_path, headers=headers, json={"order_id": original["order_id"]})
        assert by_order.status_code == readback.status_code
        assert by_order.json() == readback.json()
        replay = client.post(prepare_path, headers=headers, json=payload)
        assert replay.status_code == (200 if corruption == "none" else 409), replay.text
        if corruption == "none":
            assert replay.json() == original
            assert readback.json()["checkout_questionnaire"] == recovered.json()["checkout_questionnaire"]
        with Session(engine) as db:
            order = db.get(Order, original["order_id"])
            assert db.scalar(select(func.count()).select_from(Order)) == 1
            assert order.status == "created" and order.provider_payment_id is None
            assert order.meta["questionnaire_v1"]["child_name"] == profile["name"]
        token = client.cookies.get(COOKIE)
        assert client.post("/api/web/logout", headers=headers).status_code == 200
        client.cookies.set(COOKIE, token)
        assert client.post(prepare_path, headers=headers, json=payload).status_code == 401
        assert client.post(status_path, headers=headers, json={}).status_code == 401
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
        bind_form(client, headers)
        bind_form(other, headers)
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



def _assert_redelivery_in_fresh_process(engine, tmp_path, origin, stories_dir, images_dir,
                                        body, selection, story_id, expected_pdf, old_generation,
                                        registry_required=False):
    """Cold process with a new connection pool and cookie jar, using only fixture storage."""
    import hashlib
    import json
    import os
    from pathlib import Path
    import re
    import subprocess
    import sys
    from sqlalchemy import text

    url = engine.url
    options = {}
    if url.drivername == "sqlite":
        assert Path(url.database).resolve() == (tmp_path / "checkout.db").resolve()
    else:
        assert url.drivername == "postgresql+psycopg"
        assert url.host in ("localhost", "127.0.0.1")
        assert url.username == url.database == "legendkids_test" and not url.query
        with engine.connect() as conn:
            schema = conn.scalar(text("SELECT current_schema()"))
        assert re.fullmatch(r"lk_checkout_[a-f0-9]{32}", schema)
        options = {"options": f"-csearch_path={schema} -cstatement_timeout=15000"}

    script = """
import hashlib
import http.client
import json
import os
import secrets
import sys
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session
from backend.app.config import get_settings
from backend.app.db import get_db
from backend.app.models import Child, Order, Story, User
from backend.app.routers.web_parent_session import COOKIE, FORM_GENERATION_HEADER, make_parent_router
from backend.app.services import story_service

p = json.load(sys.stdin)
assert os.getpid() != p["pid"]
def forbidden(*args, **kwargs):
    raise AssertionError("Unexpected provider or generation call")
http.client.HTTPSConnection = forbidden
for name in ("generate_story_payload", "generate_images", "generate_pdf",
             "dispatch_verified_web_order"):
    setattr(story_service, name, forbidden)
cfg = get_settings()
cfg.backend_internal_token = secrets.token_hex(32)
cfg.web_session_issuer_token = secrets.token_hex(32)
cfg.web_yookassa_test_creation_enabled = False
cfg.web_yookassa_test_readback_enabled = False
cfg.payment_identity_registry_required = p["registry_required"]
cfg.public_base_url = p["origin"]
cfg.stories_dir = p["stories_dir"]
cfg.images_dir = p["images_dir"]
engine = create_engine(p["url"], connect_args=p["options"])
app = FastAPI()
app.include_router(make_parent_router(p["origin"]))
def dependency():
    with Session(engine) as db:
        yield db
app.dependency_overrides[get_db] = dependency
def counts():
    with Session(engine) as db:
        return [db.scalar(select(func.count()).select_from(model))
                for model in (User, Child, Order, Story)]
headers = {"Origin": p["origin"]}
issuer = {"X-Legend-Web-Issuer-Key": cfg.web_session_issuer_token}
download = "/api/web/download-book"
library = "/api/web/books"
try:
    before = counts()
    with TestClient(app, base_url=p["origin"]) as owner, TestClient(app, base_url=p["origin"]) as other:
        assert not owner.cookies.get(COOKIE)
        assert owner.post(download, headers=headers, json=p["body"]).status_code == 401
        for client, subject in ((owner, "1"*32), (other, "2"*32)):
            client.post("/api/internal/web/parent-session", headers=issuer,
                        json={"parent_subject": subject}).raise_for_status()
            status = client.post("/api/web/session-status", headers=headers, json={})
            status.raise_for_status()
            client.headers[FORM_GENERATION_HEADER] = status.headers[FORM_GENERATION_HEADER]
        assert owner.headers[FORM_GENERATION_HEADER] != p["old_generation"]
        stale = owner.post(library, headers={**headers, FORM_GENERATION_HEADER: p["old_generation"]},
                           json=p["selection"])
        assert stale.status_code == 401
        response = owner.post(library, headers=headers, json=p["selection"])
        response.raise_for_status()
        assert response.json() == {"books": [{"story_id": p["story_id"], "order_id": p["body"]["order_id"],
            "title": "Синтетическая проверка", "episode_number": 1, "can_continue": True}],
            "next_after_story_id": None}
        assert response.headers["cache-control"] == "private, no-store"
        for _ in range(2):
            pdf = owner.post(download, headers=headers, json=p["body"])
            pdf.raise_for_status()
            assert pdf.headers["content-type"] == "application/pdf"
            assert pdf.headers["cache-control"] == "private, no-store"
            assert len(pdf.content) == p["pdf_size"]
            assert hashlib.sha256(pdf.content).hexdigest() == p["pdf_digest"]
        assert other.post(download, headers=headers, json=p["body"]).status_code == 404
        assert other.post(library, headers=headers, json=p["selection"]).json() == {
            "books": [], "next_after_story_id": None}
        owner.post("/api/web/logout", headers=headers).raise_for_status()
        assert owner.post(download, headers=headers, json=p["body"]).status_code == 401
    assert counts() == before
finally:
    engine.dispose()
"""
    payload = dict(pid=os.getpid(), url=url.render_as_string(hide_password=False),
                   options=options, origin=origin, stories_dir=str(stories_dir),
                   images_dir=str(images_dir), body=body, selection=selection,
                   story_id=story_id, pdf_size=len(expected_pdf),
                   pdf_digest=hashlib.sha256(expected_pdf).hexdigest(),
                   old_generation=old_generation, registry_required=registry_required)
    # No inherited production credentials or repository .env in the child.
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path),
           "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
           "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8"}
    if os.name == "nt":
        # Windows needs the system directory to load Winsock during asyncio import.
        env["SystemRoot"] = os.environ["SystemRoot"]
    result = subprocess.run([sys.executable, "-c", script], input=json.dumps(payload),
                            text=True, encoding="utf-8", capture_output=True, timeout=60,
                            cwd=tmp_path, env=env)
    assert result.returncode == 0, result.stderr[-4000:]




@pytest.mark.parametrize("auto_dispatch,fixture", [
    (mode, fixture)
    for mode in (False, True, "isolated_recovery", "isolated_page", "isolated_retry")
    for fixture in ("checkout_engine", "checkout_postgres")
] + [pytest.param("isolated_race", "checkout_postgres", id="isolated_race-postgresql")])
def test_browser_open_test_invoice_recovers_after_lost_response(request, monkeypatch, fixture, tmp_path, auto_dispatch):
    from backend.app.services import yookassa_test_transport as transport
    from test_web_test_invoice import _mock_invoice_readback, PAYMENT, OTHER_PAYMENT

    engine = request.getfixturevalue(fixture)
    retry_mode = auto_dispatch == "isolated_retry"
    if retry_mode:
        from test_payment_registry_writers import activate, rows
        activate(engine, monkeypatch)
    cfg = get_settings()
    monkeypatch.setattr(cfg, "backend_internal_token", secrets.token_hex(32))
    monkeypatch.setattr(cfg, "web_session_issuer_token", secrets.token_hex(32))
    monkeypatch.setattr(cfg, "web_yookassa_test_creation_enabled", False)
    monkeypatch.setattr(cfg, "web_yookassa_test_readback_enabled", True)
    monkeypatch.setattr(cfg, "web_yookassa_test_account_id", "12345")
    monkeypatch.setattr(cfg, "web_yookassa_test_secret", "test_synthetic")
    origin = "https://closed.example.invalid"
    app = FastAPI()
    # Inject only in this isolated test; provider calls below are synthetic.
    dispatch_attempts = []
    def isolated_executor(db, payload):
        dispatch_attempts.append(dict(payload))
        if len(dispatch_attempts) == 1:
            # The verified receipt is already committed, but no provider or
            # generation claim has been made. Simulate an interrupted handoff.
            raise ConnectionError("Synthetic interruption before production")
        return story_service.generate_story(db, payload)
    app.include_router(make_parent_router(origin,
        test_generate=isolated_executor if auto_dispatch else None))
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
        payment_id = OTHER_PAYMENT if retry_mode and idempotency_key != posts[0][0] else PAYMENT
        saved.update(id=payment_id, test=True, amount=request["amount"],
                     recipient={"account_id": account_id}, metadata=request["metadata"],
                     status="pending", paid=False,
                     confirmation={"type": "redirect", "confirmation_url": "https://yoomoney.ru/test"})
        if len(posts) == 1 or (retry_mode and len(posts) == 3):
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
            bind_form(c, headers)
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
        proof = {**body, "checkout_digest": prepared.json()["checkout_digest"]}
        assert client.post(path, headers=headers, json=body).status_code == 409
        assert client.post(path, headers=headers, json={**body, "checkout_digest": "0"*64}).status_code == 409
        assert client.post(path, headers={**headers, FORM_GENERATION_HEADER: "0"*64}, json=proof).status_code == 401
        assert not posts and not reads
        with Session(engine) as db:
            order = db.get(Order, body["order_id"])
            assert "yookassa_test_creation_v1" not in order.meta
            assert "web_checkout_confirmation_v1" not in order.meta
        # Revoke after the route has authenticated, but before the reserve transaction.
        from backend.app.routers.web_parent_session import ParentSession, _digest
        from backend.app.services import yookassa_test_creation as creation
        from sqlalchemy import update
        import time

        original_reserve = creation.reserve_test_invoice_creation
        session_key = _digest(client.cookies.get(COOKIE))
        def revoke_before_reserve(db, **kwargs):
            with Session(engine) as concurrent:
                concurrent.execute(update(ParentSession).where(
                    ParentSession.digest == session_key,
                    ParentSession.revoked_at.is_(None)).values(revoked_at=int(time.time())))
                concurrent.commit()
            return original_reserve(db, **kwargs)
        with monkeypatch.context() as patch:
            patch.setattr(creation, "reserve_test_invoice_creation", revoke_before_reserve)
            assert client.post(path, headers=headers, json=proof).status_code == 401
        assert not posts and not reads
        with Session(engine) as db:
            order = db.get(Order, body["order_id"])
            assert "yookassa_test_creation_v1" not in order.meta
            assert "web_checkout_confirmation_v1" not in order.meta
        client.post("/api/internal/web/parent-session", headers=issuer,
                    json={"parent_subject": "1"*32}).raise_for_status()
        bind_form(client, headers)
        assert client.post(path, headers=headers, json=proof).status_code == 409
        with Session(engine) as db:
            order = db.get(Order, body["order_id"])
            assert order.status == "created" and order.provider_payment_id is None
            assert order.meta["yookassa_test_creation_v1"]["idempotency_key"] == posts[0][0]
            assert order.meta["web_checkout_confirmation_v1"] == {
                "version": 1, "order_id": order.id, "owner_id": order.user_id,
                "quote_digest": proof["checkout_digest"],
                "session_generation": client.headers[FORM_GENERATION_HEADER]}
        assert client.post(path, headers=headers, json=body).status_code == 409
        assert len(posts) == 1
        for request_body in (proof, body):
            opened = client.post(path, headers=headers, json=request_body)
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
        # A bound invoice is recovered without a fresh checkout proof.
        for lookup in (body, {"client_request_id": "a"*32}):
            readback = client.post("/api/web/session-status", headers=headers, json=lookup)
            assert readback.status_code == 200
            assert "checkout_digest" not in readback.json()
            assert "checkout_questionnaire" not in readback.json()
            if "client_request_id" in lookup:
                assert readback.json()["checkout_status"] == "created"
                assert readback.json()["checkout_invoice_bound"] is True
                assert readback.json()["checkout_choice"] == {
                    "child_id": profile.json()["child_id"], "story_mode": "new",
                    "source_story_id": None}
        if retry_mode:
            from backend.app.services import web_test_invoice as invoice
            from backend.app.models import Story
            retry = "/api/web/retry-test-invoice"
            confirm = "/api/web/confirm-test-payment"
            download = "/api/web/download-book"
            assert rows(engine) == {("link", PAYMENT, body["order_id"])}
            with monkeypatch.context() as patch:
                cancellation_reads = _mock_invoice_readback(patch, args, change={
                    "status": "canceled", "paid": False, "refundable": False})
                assert other.post(confirm, headers=headers, json=body).status_code == 404
                canceled = client.post(confirm, headers=headers, json=body)
                assert canceled.status_code == 200, canceled.text
                assert canceled.json() == {**proof, "status": "canceled",
                                           "canceled_payment_id": PAYMENT}
                assert len(cancellation_reads) == 1
            assert client.post(download, headers=headers, json=body).status_code == 404
            assert client.post(path, headers=headers, json=proof).status_code == 409
            assert len(posts) == 2 and not dispatch_attempts
            retry_proof = {**proof, "canceled_payment_id": PAYMENT}
            assert other.post(retry, headers=headers, json=retry_proof).status_code == 404
            assert client.post(retry, headers=headers, json=retry_proof).status_code == 409
            with Session(engine) as db:
                order = db.get(Order, body["order_id"])
                assert order.status == "created" and order.provider_payment_id is None
                assert db.scalar(select(Story.id).where(Story.order_id == order.id)) is None
                assert order.meta[invoice.CREATION_KEY]["idempotency_key"] == posts[2][0]
                history = order.meta[invoice.CANCELLATION_HISTORY_KEY]
                assert len(history) == 1 and history[0]["invoice"]["payment_id"] == PAYMENT
            assert posts[0][0] != posts[2][0]
            assert client.post(retry, headers=headers, json=retry_proof).status_code == 409
            assert len(posts) == 3 and not dispatch_attempts
            opened = client.post(path, headers=headers, json=proof)
            assert opened.status_code == 200, opened.text
            assert opened.json() == {**body, "status": "payment_required",
                                     "payment_url": "https://yoomoney.ru/test"}
            assert posts[2] == posts[3] and len(posts) == 4
            assert rows(engine) == {("link", PAYMENT, body["order_id"]),
                                    ("link", OTHER_PAYMENT, body["order_id"])}
            with Session(engine) as db:
                order = db.get(Order, body["order_id"])
                assert order.status == "created" and order.provider_payment_id == OTHER_PAYMENT
                assert order.meta[invoice.CANCELLATION_HISTORY_KEY] == history
                assert "yookassa_test_receipt_v1" not in order.meta
            args["payment_id"] = OTHER_PAYMENT
        saved.update(status="succeeded", paid=True)
        assert client.post(path, headers=headers, json=body).json() == {
            **body, "status": "verification_required"}
        _mock_invoice_readback(monkeypatch, args)
        # Install isolated providers before any payment-confirmation dispatch.
        from io import BytesIO
        import hashlib
        import uuid
        from pypdf import PdfReader
        from backend.app import book_release
        from backend.app.models import Story
        from backend.app.services import pdf_service, story_service
        from e2e_pdf_smoke import CHAPTERS, _synthetic_image

        download = "/api/web/download-book"
        assert client.post(download, headers=headers, json=body).status_code == 404
        assert other.post(download, headers=headers, json=body).status_code == 404
        images_dir, stories_dir = tmp_path / "web-images", tmp_path / "web-books"
        images_dir.mkdir()
        stories_dir.mkdir()
        for key, value in (("images_dir", str(images_dir)), ("stories_dir", str(stories_dir)),
                           ("public_base_url", origin)):
            monkeypatch.setattr(cfg, key, value)
        monkeypatch.setattr(pdf_service, "settings", cfg)
        monkeypatch.setattr(book_release, "get_settings", lambda: cfg)
        calls = []
        def synthetic_text(payload):
            calls.append("text")
            return {"title": "Синтетическая проверка", "story_text": "\n\n".join(
                heading + "\n\n" + paragraph for heading, paragraph in CHAPTERS),
                "image_prompts": ["test"] * 5, "recap": ["Законченное приключение"],
                "memory": {}, "next_hook": "На холме мерцал новый огонёк."}
        def synthetic_images(**kwargs):
            calls.append("images")
            assert kwargs["count"] == 5
            urls = []
            for slot in range(5):
                filename = uuid.uuid4().hex + ".png"
                _synthetic_image(images_dir / filename, slot)
                urls.append(origin + "/files/images/" + filename)
            return urls, None
        def fail_pdf(**kwargs):
            raise FileNotFoundError("Synthetic storage interruption")
        monkeypatch.setattr(story_service, "generate_story_payload", synthetic_text)
        monkeypatch.setattr(story_service, "generate_images", synthetic_images)
        monkeypatch.setattr(story_service, "generate_pdf", fail_pdf)
        confirm_path = "/api/web/confirm-test-payment"
        if auto_dispatch:
            assert other.post(confirm_path, headers=headers, json=body).status_code == 404
            interrupted = client.post(confirm_path, headers=headers, json=body)
            assert interrupted.status_code == 503, interrupted.text
            assert interrupted.headers["cache-control"] == "no-store"
            with Session(engine) as db:
                order = db.get(Order, body["order_id"])
                assert order.status == "paid"
                assert order.meta["rub_production_v1"] == "unstarted"
                receipt_before = dict(order.meta["yookassa_test_receipt_v1"])
                assert db.scalar(select(Story.id).where(Story.order_id == order.id)) is None
            assert len(dispatch_attempts) == 1 and calls == []
            # The PDF-only worker must not spend or start an unstarted order.
            from sqlalchemy.orm import sessionmaker
            assert not story_service.recover_next_paid_pdf(sessionmaker(bind=engine), allow_web=True)
            assert other.post(confirm_path, headers=headers, json=body).status_code == 404
            assert len(dispatch_attempts) == 1 and calls == []
            if auto_dispatch in ("isolated_recovery", "isolated_race", "isolated_page", "isolated_retry"):
                from backend.app.routers.web_parent_session import recover_isolated_web_order
                from backend.app.services import yookassa_test_readback as readback_service
                monkeypatch.setattr(cfg, "web_checkout_origin", origin)
                client.post("/api/web/logout", headers=headers).raise_for_status()
                assert client.post(confirm_path, headers=headers, json=body).status_code == 401
                # A fresh worker session, not a second payment read or parent request.
                sessions = sessionmaker(bind=engine)
                recovery = dict(order_id=body["order_id"], owner_id=args["owner_id"],
                                test_generate=isolated_executor)
                with monkeypatch.context() as patch:
                    patch.setattr(readback_service, "read_verified_test_payment", forbidden)
                    assert not recover_isolated_web_order(cfg, sessions,
                        **{**recovery, "owner_id": args["owner_id"] + 1})
                    with Session(engine) as db:
                        order = db.get(Order, body["order_id"])
                        saved_meta = dict(order.meta)
                        order.meta = {**saved_meta, "yookassa_test_receipt_v1": {}}
                        db.commit()
                    with pytest.raises(ValueError):
                        recover_isolated_web_order(cfg, sessions, **recovery)
                    with Session(engine) as db:
                        order = db.get(Order, body["order_id"])
                        order.meta = saved_meta
                        order.status = "refunded"
                        db.commit()
                    assert not recover_isolated_web_order(cfg, sessions, **recovery)
                    assert len(dispatch_attempts) == 1 and calls == []
                    with Session(engine) as db:
                        order = db.get(Order, body["order_id"])
                        order.status = "paid"
                        db.commit()
                    # The expected renderer failure leaves staged inputs for PDF recovery.
                    if auto_dispatch == "isolated_race":
                        from concurrent.futures import ThreadPoolExecutor
                        from threading import Barrier

                        assert engine.dialect.name == "postgresql"
                        handoff = Barrier(2, timeout=15)

                        def race_executor(db, payload):
                            # Both dispatchers have verified the same receipt and released
                            # their read locks. Neither may skip the generator's own claim.
                            assert not db.in_transaction()
                            handoff.wait()
                            return isolated_executor(db, payload)

                        def recover_once():
                            try:
                                recover_isolated_web_order(cfg, sessions,
                                    **{**recovery, "test_generate": race_executor})
                            except FileNotFoundError as exc:
                                assert str(exc) == "Synthetic storage interruption"
                                return "staged"
                            except ValueError as exc:
                                assert str(exc) == "Production attempt requires reconciliation before retry"
                                return "rejected"
                            raise AssertionError("Unexpected successful recovery")

                        with ThreadPoolExecutor(max_workers=2) as pool:
                            futures = [pool.submit(recover_once) for _ in range(2)]
                            outcomes = [future.result(timeout=60) for future in futures]
                        # A late claimant may retry only the already staged PDF.
                        assert "staged" in outcomes
                        assert set(outcomes) <= {"staged", "rejected"}
                        with Session(engine) as db:
                            order = db.get(Order, body["order_id"])
                            assert order.meta["rub_production_v1"] == "started"
                            assert order.meta["yookassa_test_receipt_v1"] == receipt_before
                            assert db.scalar(select(func.count()).select_from(Story).where(
                                Story.order_id == order.id)) == 1
                    elif auto_dispatch == "isolated_page":
                        from backend.app.services.web_recovery_pass import (
                            RecoveryPage, run_isolated_web_recovery_page,
                        )
                        from backend.app.services.web_recovery_candidates import (
                            find_unstarted_web_candidates,
                        )
                        with sessions() as db:
                            assert find_unstarted_web_candidates(db, after_order_id=0, limit=1) == [
                                (body["order_id"], args["owner_id"])]
                        with pytest.raises(FileNotFoundError, match="Synthetic storage interruption"):
                            run_isolated_web_recovery_page(cfg, sessions, after_order_id=0,
                                limit=1, test_generate=isolated_executor)
                        # A restarted page must not dispatch the already staged book again.
                        assert run_isolated_web_recovery_page(cfg, sessions, after_order_id=0,
                            limit=1, test_generate=forbidden) == RecoveryPage(0, 0, 0, 0, 0)
                    else:
                        with pytest.raises(FileNotFoundError):
                            recover_isolated_web_order(cfg, sessions, **recovery)
                    assert not recover_isolated_web_order(cfg, sessions, **recovery)
                    assert calls == ["text", "images"]
                    assert client.post(download, headers=headers, json=body).status_code == 401
            # Re-establish the owner's trusted session only after isolated recovery.
            client.post("/api/internal/web/parent-session", headers=issuer,
                        json={"parent_subject": "1"*32}).raise_for_status()
            bind_form(client, headers)
            if auto_dispatch not in ("isolated_recovery", "isolated_race", "isolated_page", "isolated_retry"):
                failed = client.post(confirm_path, headers=headers, json=body)
                assert failed.status_code == 503, failed.text
                assert failed.headers["cache-control"] == "no-store"
            with Session(engine) as db:
                order = db.get(Order, body["order_id"])
                assert order.status == "paid"
                assert order.meta["yookassa_test_receipt_v1"] == receipt_before
            assert len(dispatch_attempts) == (3 if auto_dispatch == "isolated_race" else 2)
            assert all(attempt == dispatch_attempts[0] for attempt in dispatch_attempts)
            # Retrying confirmation cannot create another invoice or regenerate.
            assert client.post(confirm_path, headers=headers, json=body).json() == {
                **body, "status": "paid"}
            assert calls == ["text", "images"]
        else:
            response = client.post(confirm_path, headers=headers, json=body)
            assert response.json() == {**body, "status": "paid"}
            with Session(engine) as db:
                order = db.get(Order, body["order_id"])
                assert order.status == "paid"
                assert order.meta["rub_production_v1"] == "unstarted"
            # Explicit dispatcher with synthetic provider injection; no timer or spend.
            with Session(engine) as db:
                assert not story_service.dispatch_verified_web_order(
                    db, order_id=body["order_id"], owner_id=args["owner_id"] + 1,
                    generate=forbidden)
            with Session(engine) as db:
                order = db.get(Order, body["order_id"])
                original_receipt = order.meta["yookassa_test_receipt_v1"]
                order.meta = {**order.meta, "yookassa_test_receipt_v1": {}}
                db.commit()
                with pytest.raises(ValueError):
                    story_service.dispatch_verified_web_order(
                        db, order_id=body["order_id"], owner_id=args["owner_id"],
                        generate=forbidden)
                order = db.get(Order, body["order_id"])
                order.meta = {**order.meta, "yookassa_test_receipt_v1": original_receipt}
                db.commit()
            with Session(engine) as db, pytest.raises(FileNotFoundError):
                story_service.dispatch_verified_web_order(
                    db, order_id=body["order_id"], owner_id=args["owner_id"],
                    generate=story_service.generate_story)
        assert len(posts) == (4 if retry_mode else 2)
        with Session(engine) as db:
            assert not story_service.dispatch_verified_web_order(
                db, order_id=body["order_id"], owner_id=args["owner_id"],
                generate=forbidden)
        with Session(engine) as db:
            staged = db.scalar(select(Story).where(Story.order_id == body["order_id"]))
            assert staged.status == "pdf_pending"
            saved_id = staged.id
        assert client.post(download, headers=headers, json=body).status_code == 404
        monkeypatch.setattr(story_service, "generate_pdf", pdf_service.generate_pdf)
        # The existing startup worker, not a second paid generation request.
        from datetime import datetime, timedelta, timezone
        from sqlalchemy.orm import sessionmaker
        sessions = sessionmaker(bind=engine)
        assert not story_service.recover_next_paid_pdf(sessions, allow_web=True)
        with Session(engine) as db:
            staged = db.get(Story, saved_id)
            staged.updated_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=2)
            order = db.get(Order, body["order_id"])
            original_meta = dict(order.meta)
            order.meta = {**original_meta, "yookassa_test_receipt_v1": {}}
            db.commit()
        assert not story_service.recover_next_paid_pdf(sessions)
        # Unexpected validator errors are not evidence of a damaged receipt.
        # The worker must propagate them and preserve the staged row unchanged.
        from sqlalchemy.exc import OperationalError
        with Session(engine) as db:
            before = db.get(Story, saved_id)
            before_state = (before.status, before.error_message, before.updated_at)
        for failure in (ValueError("Synthetic validator invariant"),
                        OperationalError("synthetic", {}, RuntimeError("storage unavailable"))):
            def fail_validation(*args, **kwargs):
                raise failure
            with monkeypatch.context() as isolated:
                isolated.setattr(story_service, "require_verified_test_invoice", fail_validation)
                with pytest.raises(type(failure)) as caught:
                    story_service.recover_next_paid_pdf(sessions, allow_web=True)
                assert caught.value is failure
            with Session(engine) as db:
                unchanged = db.get(Story, saved_id)
                assert (unchanged.status, unchanged.error_message, unchanged.updated_at) == before_state
                order = db.get(Order, body["order_id"])
                assert order.status == "paid"
                assert order.meta["yookassa_test_receipt_v1"] == {}
            assert calls == ["text", "images"]
        assert story_service.recover_next_paid_pdf(sessions, allow_web=True)
        with Session(engine) as db:
            staged = db.get(Story, saved_id)
            assert staged.status == "pdf_pending"
            assert staged.error_message == "Verified test receipt unavailable"
            assert calls == ["text", "images"]
            staged.updated_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=2)
            order = db.get(Order, body["order_id"])
            order.meta = original_meta
            target_locator = staged.images_urls[0]
            db.commit()
        # The image existed during require_complete_images, then storage lost it
        # while the real renderer was resolving the path. Do not spend a PDF
        # assembly retry or save an incomplete PDF for a transient storage loss.
        target_path = images_dir / target_locator.rsplit("/", 1)[-1]
        offline_path = target_path.with_suffix(".offline")
        original_lookup = pdf_service._url_to_local_path
        def disappear_during_lookup(locator):
            if locator != target_locator:
                return original_lookup(locator)
            target_path.rename(offline_path)
            try:
                return original_lookup(locator)
            finally:
                offline_path.rename(target_path)
        before_files = set(stories_dir.glob("*.pdf"))
        with monkeypatch.context() as isolated:
            isolated.setattr(pdf_service, "_url_to_local_path", disappear_during_lookup)
            assert story_service.recover_next_paid_pdf(sessions, allow_web=True)
        assert set(stories_dir.glob("*.pdf")) == before_files
        with Session(engine) as db:
            staged = db.get(Story, saved_id)
            assert staged.status == "pdf_pending"
            assert staged.error_message == "PDF storage temporarily unavailable"
            assert staged.pdf_url is None
            order = db.get(Order, body["order_id"])
            assert order.status == "paid"
            assert order.meta == original_meta
            staged.updated_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=2)
            db.commit()
        assert calls == ["text", "images"]
        assert story_service.recover_next_paid_pdf(sessions, allow_web=True)
        assert not story_service.recover_next_paid_pdf(sessions, allow_web=True)
        with Session(engine) as db:
            ready = db.get(Story, saved_id)
            assert ready.status == "ready"
        assert calls == ["text", "images"]
        first = client.post(download, headers=headers, json=body)
        assert first.status_code == 200
        assert first.headers["content-type"] == "application/pdf"
        assert "no-store" in first.headers["cache-control"]
        assert first.content.startswith(b"%PDF-")
        assert len(PdfReader(BytesIO(first.content)).pages) == 9
        with Session(engine) as db:
            assert db.scalar(select(func.count()).select_from(Story)) == 1
            ready = db.get(Story, saved_id)
            assert book_release.require_complete_pdf(ready.pdf_url) == hashlib.sha256(first.content).hexdigest()
        assert client.post(download, headers=headers, json=body).content == first.content
        _assert_redelivery_in_fresh_process(engine, tmp_path, origin, stories_dir, images_dir,
            body, {"child_id": profile.json()["child_id"]}, saved_id, first.content,
            client.headers[FORM_GENERATION_HEADER], registry_required=retry_mode)
        if retry_mode:
            with Session(engine) as db:
                order = db.get(Order, body["order_id"])
                assert order.meta[invoice.CANCELLATION_HISTORY_KEY] == history
                assert order.meta["yookassa_test_receipt_v1"]["payment_id"] == OTHER_PAYMENT
            assert rows(engine) == {("link", PAYMENT, body["order_id"]),
                                    ("link", OTHER_PAYMENT, body["order_id"])}
        # The family library must use the same verified receipt and file gate
        # as download, not only the legacy paid/status markers.
        library = "/api/web/books"
        selection = {"child_id": profile.json()["child_id"]}
        empty_page = {"books": [], "next_after_story_id": None}
        listed = client.post(library, headers=headers, json=selection)
        assert listed.status_code == 200 and listed.headers["cache-control"] == "private, no-store"
        assert listed.json() == {"books": [{"story_id": saved_id, "order_id": body["order_id"],
            "title": "Синтетическая проверка", "episode_number": 1, "can_continue": True}],
            "next_after_story_id": None}
        assert other.post(library, headers=headers, json=selection).json() == empty_page
        assert client.post(library, json=selection).status_code == 403
        assert client.post(library, headers={**headers, FORM_GENERATION_HEADER: "0"*64},
                           json=selection).status_code == 401
        assert client.post(library, headers=headers, json={**selection, "owner_id": args["owner_id"]}).status_code == 422
        assert client.post(library, headers=headers, json={**selection, "after_story_id": saved_id}).json() == empty_page
        continuation = {**selection, "tariff": "story", "story_mode": "continue",
            "source_story_id": saved_id, "client_request_id": "b"*32,
            "questionnaire": {"purpose": "bedtime", "style": "adventure", "image_style": "watercolor"}}
        prepare = "/api/web/prepare"
        # A conflicting saved version must never be shown or downloaded, even
        # when only one version passes the ready/ownership filter.
        for duplicate_status in ("ready", "failed", "pdf_pending", "queued", "generating"):
            with Session(engine) as db:
                original = db.get(Story, saved_id)
                duplicate = Story(child_id=original.child_id, order_id=original.order_id,
                                  episode_number=2, status=duplicate_status,
                                  title="Synthetic duplicate", pdf_url=original.pdf_url)
                db.add(duplicate)
                db.flush()
                duplicate_id = duplicate.id
                db.commit()
            assert client.post(library, headers=headers, json=selection).json() == empty_page
            refused = client.post(download, headers=headers, json=body)
            assert refused.status_code == 404, refused.text
            assert other.post(download, headers=headers, json=body).status_code == 404
            blocked = client.post(prepare, headers=headers, json=continuation)
            assert blocked.status_code == 409, blocked.text
            assert other.post(prepare, headers=headers, json=continuation).status_code == 404
            with Session(engine) as db:
                assert db.scalar(select(func.count()).select_from(Order)) == 1
                assert db.get(Story, saved_id).status == "ready"
                assert db.get(Order, body["order_id"]).status == "paid"
                duplicate = db.get(Story, duplicate_id)
                assert duplicate.status == duplicate_status
                db.delete(duplicate)
                db.commit()
            assert client.post(download, headers=headers, json=body).content == first.content
        assert client.post(library, headers=headers, json=selection).json() == listed.json()
        assert calls == ["text", "images"]
        assert other.post(prepare, headers=headers, json=continuation).status_code == 404
        with Session(engine) as db:
            order = db.get(Order, body["order_id"])
            original_meta = dict(order.meta)
            order.meta = {**original_meta, "yookassa_test_receipt_v1": {}}
            db.commit()
        assert client.post(library, headers=headers, json=selection).json() == empty_page
        assert client.post(prepare, headers=headers, json=continuation).status_code == 409
        with Session(engine) as db:
            assert db.scalar(select(func.count()).select_from(Order)) == 1
            order = db.get(Order, body["order_id"])
            order.meta = original_meta
            ready = db.get(Story, saved_id)
            original_url, original_text = ready.pdf_url, ready.story_text
            ready.pdf_url = origin + "/files/stories/" + uuid.uuid4().hex + ".pdf"
            db.commit()
        assert client.post(library, headers=headers, json=selection).json() == empty_page
        with Session(engine) as db:
            ready = db.get(Story, saved_id)
            ready.pdf_url = original_url
            ready.story_text = ""
            db.commit()
        assert client.post(library, headers=headers, json=selection).json()["books"][0]["can_continue"] is False
        with Session(engine) as db:
            db.get(Story, saved_id).story_text = original_text
            db.commit()
        continued = client.post(prepare, headers=headers, json=continuation)
        assert continued.status_code == 200, continued.text
        continued_id = continued.json()["order_id"]
        assert client.post(prepare, headers=headers, json=continuation).json()["order_id"] == continued_id
        lookup = {"client_request_id": continuation["client_request_id"]}
        recovered = client.post("/api/web/session-status", headers=headers, json=lookup)
        assert recovered.status_code == 200 and recovered.json()["order_id"] == continued_id
        assert recovered.json()["checkout_choice"] == {
            "child_id": selection["child_id"], "story_mode": "continue", "source_story_id": saved_id}
        assert recovered.json()["checkout_status"] == "created"
        assert recovered.json()["checkout_questionnaire"]["purpose"] == continuation["questionnaire"]["purpose"]
        assert other.post("/api/web/session-status", headers=headers, json=lookup).json() == {"status": "authenticated"}
        with Session(engine) as db:
            order = db.get(Order, continued_id)
            assert order.status == "created"
            assert order.meta["series_v1"]["parent_story_id"] == saved_id
            assert order.meta["questionnaire_v1"]["source_story_id"] == saved_id
        assert client.post(download, json=body).status_code == 403
        assert other.post(download, headers=headers, json=body).status_code == 404
        assert other.post(download, headers=headers, json={**body, "owner_id": args["owner_id"]}).status_code == 422
        _mock_invoice_readback(monkeypatch, args, change={
            "refunded_amount": {"value": "350.00", "currency": "RUB"}})
        assert client.post("/api/web/confirm-test-payment", headers=headers, json=body).json()["status"] == "refunded"
        assert client.post(download, headers=headers, json=body).status_code == 404
        assert client.post(library, headers=headers, json=selection).json() == empty_page
        assert client.post(prepare, headers=headers,
                           json={**continuation, "client_request_id": "c"*32}).status_code == 409
        client.post("/api/web/logout", headers=headers).raise_for_status()
        assert client.post(download, headers=headers, json=body).status_code == 401
        assert client.post(library, headers=headers, json=selection).status_code == 401
        assert calls == ["text", "images"]



def test_closed_checkout_return_shell(tmp_path, monkeypatch):
    from backend.app.routers import web_parent_session as parent
    origin = "https://closed.example.invalid"
    app = FastAPI()
    app.include_router(make_parent_router(origin))
    with TestClient(app, base_url=origin) as client:
        # A redirect from the payment provider may arrive without a Strict cookie.
        assert not client.cookies
        page = client.get("/")
        assert page.status_code == 200
        assert page.content == parent.CLOSED_CHECKOUT_PAGE.read_bytes()
        assert b"/api/web/" in page.content
        assert page.headers["content-type"].startswith("text/html")
        assert page.headers["cache-control"] == "private, no-store"
        assert page.headers["x-content-type-options"] == "nosniff"
        assert page.headers["referrer-policy"] == "no-referrer"
        assert page.headers["x-frame-options"] == "DENY"
        assert client.post("/").status_code == 405
        missing = tmp_path / "missing.html"
        monkeypatch.setattr(parent, "CLOSED_CHECKOUT_PAGE", missing)
        response = client.get("/")
        assert response.status_code == 503
        assert response.headers["cache-control"] == "no-store"
        assert str(missing) not in response.text
    with TestClient(FastAPI()) as default:
        assert default.get("/").status_code == 404


@pytest.mark.parametrize("fixture", ["checkout_engine", "checkout_postgres"])
def test_form_generation_rejects_changed_parent_before_both_writes(request, monkeypatch, fixture):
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
    headers = {"Origin": origin}
    issuer = {"X-Legend-Web-Issuer-Key": cfg.web_session_issuer_token}
    login = "/api/internal/web/parent-session"
    profile = "/api/web/first-profile"
    prepare = "/api/web/prepare"
    child_data = {"name": "Synthetic child", "age": 6, "gender": "neutral"}
    with TestClient(app, base_url=origin) as client:
        client.post(login, headers=issuer, json={"parent_subject": "1"*32}).raise_for_status()
        assert client.post(profile, headers=headers, json=child_data).status_code == 401
        a = bind_form(client, headers)
        assert client.post(profile, headers={**headers, FORM_GENERATION_HEADER: "0"*64},
                           json=child_data).status_code == 401
        created = client.post(profile, headers=headers, json=child_data)
        created.raise_for_status()
        payload = {"child_id": created.json()["child_id"], "tariff": "story",
                   "story_mode": "new", "client_request_id": "a"*32,
                   "questionnaire": {"purpose": "bedtime", "style": "adventure",
                                     "image_style": "watercolor"}}
        # Replace the cookie without any foreground/status event.
        client.post(login, headers=issuer, json={"parent_subject": "2"*32}).raise_for_status()
        assert client.post(profile, headers=headers, json=child_data).status_code == 401
        assert client.post(prepare, headers=headers, json=payload).status_code == 401
        with Session(engine) as db:
            assert db.scalar(select(func.count()).select_from(Child)) == 1
            assert db.scalar(select(func.count()).select_from(Order)) == 0
        b = bind_form(client, headers)
        assert b != a
        new_child = client.post(profile, headers=headers, json=child_data)
        new_child.raise_for_status()
        assert new_child.json()["child_id"] != payload["child_id"]
        # A current marker does not grant access to the prior family's child.
        assert client.post(prepare, headers=headers, json=payload).status_code == 404
        payload["child_id"] = new_child.json()["child_id"]
        client.post(prepare, headers=headers, json=payload).raise_for_status()
        with Session(engine) as db:
            assert db.scalar(select(func.count()).select_from(Child)) == 2
            assert db.scalar(select(func.count()).select_from(Order)) == 1
        # A new generation for the same subject also invalidates a stale form.
        client.post(login, headers=issuer, json={"parent_subject": "2"*32}).raise_for_status()
        assert client.post(profile, headers=headers, json=child_data).status_code == 401
        assert bind_form(client, headers) != b
        client.post(profile, headers=headers, json=child_data).raise_for_status()


@pytest.mark.parametrize("fixture", ["checkout_engine", "checkout_postgres"])
def test_browser_profiles_are_owned_paginated_and_session_bound(request, monkeypatch, fixture):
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
    headers = {"Origin": origin}
    issuer = {"X-Legend-Web-Issuer-Key": cfg.web_session_issuer_token}
    login = "/api/internal/web/parent-session"
    path = "/api/web/profiles"
    profile = {"name": "Synthetic namesake", "age": 7, "gender": "neutral"}
    with TestClient(app, base_url=origin) as first, TestClient(app, base_url=origin) as second:
        assert first.post(path, headers=headers, json={}).status_code == 401
        first.post(login, headers=issuer, json={"parent_subject": "1" * 32}).raise_for_status()
        second.post(login, headers=issuer, json={"parent_subject": "2" * 32}).raise_for_status()
        assert first.post(path, headers=headers, json={}).status_code == 401
        generation = bind_form(first, headers)
        bind_form(second, headers)
        assert first.post(path, headers=headers, json={}).json() == {
            "profiles": [], "next_after_child_id": None}
        assert first.post(path, json={}).status_code == 403
        assert first.post(path, headers=headers, json={"after_child_id": True}).status_code == 422
        assert first.post(path, headers=headers, json={"parent_subject": "2" * 32}).status_code == 422
        a = first.post("/api/web/first-profile", headers=headers, json=profile).json()["child_id"]
        b = second.post("/api/web/first-profile", headers=headers, json=profile).json()["child_id"]
        with Session(engine) as db:
            owner = db.get(Child, a).user_id
            db.add_all([Child(user_id=owner, parent_note="Synthetic private note", **profile)
                        for _ in range(21)])
            db.commit()
            expected = db.scalars(select(Child.id).where(Child.user_id == owner)
                                  .order_by(Child.id)).all()
        page = first.post(path, headers=headers, json={})
        assert page.status_code == 200 and page.headers["cache-control"] == "private, no-store"
        rows = page.json()["profiles"]
        assert [x["child_id"] for x in rows] == expected[:20]
        assert all(set(x) == {"child_id", "name", "age", "gender"} for x in rows)
        cursor = page.json()["next_after_child_id"]
        assert cursor == expected[19]
        tail = first.post(path, headers=headers, json={"after_child_id": cursor}).json()
        assert [x["child_id"] for x in tail["profiles"]] == expected[20:]
        assert tail["next_after_child_id"] is None
        assert first.post(path, headers=headers, json={"after_child_id": expected[-1]}).json() == {
            "profiles": [], "next_after_child_id": None}
        assert [x["child_id"] for x in second.post(path, headers=headers, json={}).json()["profiles"]] == [b]
        assert second.post(path, headers={**headers, FORM_GENERATION_HEADER: generation},
                           json={}).status_code == 401
        token = first.cookies.get(COOKIE)
        first.post("/api/web/logout", headers=headers).raise_for_status()
        first.cookies.set(COOKIE, token)
        assert first.post(path, headers=headers, json={}).status_code == 401
        with Session(engine) as db:
            assert db.scalar(select(func.count()).select_from(Child)) == 23
            assert db.scalar(select(func.count()).select_from(Order)) == 0


@pytest.mark.parametrize("fixture", ["checkout_engine", "checkout_postgres"])
def test_invoice_reservation_holds_session_lock_until_commit(request, monkeypatch, fixture):
    """Two overlapping DB transactions, with no external transport or payment."""
    import time
    from fastapi import HTTPException
    from sqlalchemy import update
    from sqlalchemy.exc import OperationalError
    from backend.app.routers.web_parent_session import (
        ParentSession, _digest, _require_active_session_for_reservation,
    )
    from backend.app.services.web_test_invoice import reserve_test_invoice_creation

    engine = request.getfixturevalue(fixture)
    cfg = get_settings()
    monkeypatch.setattr(cfg, "backend_internal_token", secrets.token_hex(32))
    monkeypatch.setattr(cfg, "web_session_issuer_token", secrets.token_hex(32))
    origin = "https://closed.example.invalid"
    subject = "1" * 32
    app = FastAPI()
    app.include_router(make_parent_router(origin))

    def dependency():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_db] = dependency
    headers = {"Origin": origin}
    issuer = {"X-Legend-Web-Issuer-Key": cfg.web_session_issuer_token}
    with TestClient(app, base_url=origin) as client:
        client.post("/api/internal/web/parent-session", headers=issuer,
                    json={"parent_subject": subject}).raise_for_status()
        generation = bind_form(client, headers)
        session_key = _digest(client.cookies.get(COOKIE))
        profile = client.post("/api/web/first-profile", headers=headers,
                              json={"name": "Synthetic child", "age": 6, "gender": "neutral"})
        profile.raise_for_status()
        prepared = client.post("/api/web/prepare", headers=headers, json={
            "child_id": profile.json()["child_id"], "tariff": "story", "story_mode": "new",
            "client_request_id": "a" * 32, "questionnaire": {
                "purpose": "bedtime", "style": "adventure", "image_style": "watercolor"}})
        prepared.raise_for_status()
    order_id = prepared.json()["order_id"]
    digest = prepared.json()["checkout_digest"]
    with Session(engine) as observer:
        owner_id = observer.get(Order, order_id).user_id
    args = dict(order_id=order_id, owner_id=owner_id, account_id="12345",
                quote_digest=digest, confirmed_quote_digest=digest,
                confirmation_generation=generation, return_url=origin + "/")

    def revoke_statement():
        return update(ParentSession).where(ParentSession.digest == session_key,
            ParentSession.revoked_at.is_(None)).values(revoked_at=int(time.time()))

    def guard(db):
        _require_active_session_for_reservation(db, session_key, subject)

    def guard_with_competing_logout(db):
        guard(db)
        # A separate connection must not be able to commit logout while
        # the reservation owns the session lock. Bound the wait in the DB,
        # rather than making an assertion about thread scheduling.
        with engine.connect() as competitor:
            sqlite = engine.dialect.name == "sqlite"
            competitor.exec_driver_sql("PRAGMA busy_timeout = 0" if sqlite
                                       else "SET LOCAL lock_timeout = '250ms'")
            try:
                with pytest.raises(OperationalError) as caught:
                    competitor.execute(revoke_statement())
                if sqlite:
                    assert getattr(caught.value.orig, "sqlite_errorcode", None) == 5
                else:
                    assert getattr(caught.value.orig, "sqlstate", None) == "55P03"
            finally:
                competitor.rollback()
                if sqlite:
                    competitor.exec_driver_sql("PRAGMA busy_timeout = 5000")

    with Session(engine) as db:
        reservation = reserve_test_invoice_creation(
            db, **args, require_active_session=guard_with_competing_logout)
        assert not db.in_transaction()
    # The lock must be gone after commit; the same logout now succeeds.
    with Session(engine) as db:
        assert db.execute(revoke_statement()).rowcount == 1
        db.commit()
    with Session(engine) as db:
        with pytest.raises(HTTPException) as rejected:
            reserve_test_invoice_creation(db, **args, require_active_session=guard)
        assert rejected.value.status_code == 401
        assert not db.in_transaction()
        order = db.get(Order, order_id)
        assert order.meta["yookassa_test_creation_v1"] == reservation
        assert order.meta["web_checkout_confirmation_v1"]["quote_digest"] == digest
        assert db.get(ParentSession, session_key).revoked_at is not None
        assert order.provider_payment_id is None


@pytest.mark.parametrize("fixture", ["checkout_engine", "checkout_postgres"])
def test_browser_paid_exact_continuation_and_new_series(request, monkeypatch, fixture, tmp_path):
    """Four synthetic web orders via the real ASGI entrypoint on an isolated DB."""
    from copy import deepcopy
    from io import BytesIO
    import hashlib
    import uuid
    from pypdf import PdfReader
    from backend.app import book_release
    from backend.app.models import Story
    from backend.app.services import pdf_service, story_service
    from backend.app.services import yookassa_test_transport as transport
    from e2e_pdf_smoke import CHAPTERS, _synthetic_image
    from test_web_test_invoice import _mock_invoice_readback

    engine = request.getfixturevalue(fixture)
    cfg = get_settings()
    origin = "https://closed.example.invalid"
    images_dir, stories_dir = tmp_path / "series-images", tmp_path / "series-books"
    images_dir.mkdir()
    stories_dir.mkdir()
    for key, value in {
        "backend_internal_token": secrets.token_hex(32),
        "web_session_issuer_token": secrets.token_hex(32),
        "web_yookassa_test_creation_enabled": True,
        "web_yookassa_test_readback_enabled": True,
        "web_yookassa_test_account_id": "12345",
        "web_yookassa_test_secret": "test_synthetic",
        "public_base_url": origin,
        "web_checkout_origin": origin,
        "images_dir": str(images_dir),
        "stories_dir": str(stories_dir),
    }.items():
        monkeypatch.setattr(cfg, key, value)
    monkeypatch.setattr(pdf_service, "settings", cfg)
    monkeypatch.setattr(book_release, "get_settings", lambda: cfg)

    generations, image_calls, posts = [], [], []
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected external provider call")
    monkeypatch.setattr(transport.http.client, "HTTPSConnection", forbidden)
    def synthetic_text(payload):
        generations.append(deepcopy(payload))
        n = len(generations)
        return {"title": f"Синтетическая книга {n}", "story_text": "\n\n".join(
                    heading + "\n\n" + paragraph for heading, paragraph in CHAPTERS),
                "image_prompts": ["test"] * 5, "recap": [f"Событие {n}"],
                "memory": {"landmark": f"Метка {n}"},
                "next_hook": f"Кто оставил фонарь номер {n}?"}
    def synthetic_images(**kwargs):
        image_calls.append(kwargs["count"])
        assert kwargs["count"] == 5
        urls = []
        for slot in range(5):
            name = uuid.uuid4().hex + ".png"
            _synthetic_image(images_dir / name, slot)
            urls.append(origin + "/files/images/" + name)
        return urls, None
    def post(self, *, account_id, idempotency_key, request):
        assert account_id == "12345"
        assert request["confirmation"]["return_url"] == origin + "/"
        payment_id = str(uuid.UUID(int=len(posts) + 1))
        posts.append((idempotency_key, payment_id))
        return dict(id=payment_id, test=True, amount=request["amount"],
                    recipient={"account_id": account_id}, metadata=request["metadata"],
                    status="pending", paid=False,
                    confirmation={"type": "redirect", "confirmation_url": "https://yoomoney.ru/test"})
    monkeypatch.setattr(transport.TestShopTransport, "post_test_payment", post)
    monkeypatch.setattr(transport.TestShopTransport, "get_test_payment", forbidden)
    monkeypatch.setattr(story_service, "generate_story_payload", synthetic_text)
    monkeypatch.setattr(story_service, "generate_images", synthetic_images)
    monkeypatch.setattr(story_service, "generate_pdf", pdf_service.generate_pdf)

    # Load the actual ASGI entrypoint under a fresh module name so its
    # import-time configuration and lifespan run against this isolated DB.
    # No production environment flag is introduced for the test executor.
    from contextlib import closing
    from importlib.util import module_from_spec, spec_from_file_location
    from pathlib import Path
    from threading import Event
    from sqlalchemy.orm import sessionmaker
    from backend.app import db as db_module
    from backend.app.routers import web_parent_session

    session_factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    monkeypatch.setattr(db_module, "engine", engine)
    monkeypatch.setattr(db_module, "SessionLocal", session_factory)
    factory = web_parent_session.make_configured_parent_router
    monkeypatch.setattr(web_parent_session, "make_configured_parent_router",
                        lambda settings: factory(settings, test_generate=story_service.generate_story))
    recovery = story_service.recover_next_paid_pdf
    started, observations = Event(), []

    def observe_recovery(session_factory_arg, *, allow_web=False):
        try:
            assert session_factory_arg is session_factory
            result = recovery(session_factory_arg, allow_web=allow_web)
            observations.append((allow_web, result))
            return result
        finally:
            started.set()

    monkeypatch.setattr(story_service, "recover_next_paid_pdf", observe_recovery)
    spec = spec_from_file_location("backend.app._isolated_checkout_main",
                                  Path(db_module.__file__).with_name("main.py"))
    assert spec is not None and spec.loader is not None
    entrypoint = module_from_spec(spec)
    spec.loader.exec_module(entrypoint)
    assert entrypoint.engine is engine and entrypoint.SessionLocal is session_factory
    assert entrypoint.web_parent_router is not None
    # Run the real first recovery tick on the empty fixture; do not interleave
    # further periodic ticks with the separate foreground checkout assertions.
    entrypoint.PDF_RECOVERY_INTERVAL = 3600
    app = entrypoint.app
    assert not app.dependency_overrides
    headers = {"Origin": origin}
    issuer = {"X-Legend-Web-Issuer-Key": cfg.web_session_issuer_token}
    # One lifespan worker, two independent cookie jars.
    with TestClient(app, base_url=origin) as owner, closing(TestClient(app, base_url=origin)) as other:
        assert owner.get("/health").json() == {"status": "ok"}
        assert started.wait(timeout=10)
        assert observations == [(True, False)]
        for c, subject in ((owner, "1"*32), (other, "2"*32)):
            c.post("/api/internal/web/parent-session", headers=issuer,
                   json={"parent_subject": subject}).raise_for_status()
            bind_form(c, headers)
        profile = {"name": "Synthetic namesake", "age": 6, "gender": "neutral"}
        child = owner.post("/api/web/first-profile", headers=headers, json=profile)
        child.raise_for_status()
        child_id = child.json()["child_id"]
        namesake = other.post("/api/web/first-profile", headers=headers, json=profile)
        namesake.raise_for_status()
        assert namesake.json()["child_id"] != child_id
        selection = {"child_id": child_id}
        library = "/api/web/books"
        prepare = "/api/web/prepare"
        open_invoice = "/api/web/open-test-invoice"
        confirm = "/api/web/confirm-test-payment"
        download = "/api/web/download-book"

        def purchase(n, *, source=None):
            data = {**selection, "tariff": "story",
                    "story_mode": "continue" if source is not None else "new",
                    "client_request_id": str(n)*32,
                    "questionnaire": {"purpose": "bedtime", "style": "adventure",
                                      "image_style": "watercolor"}}
            if source is not None:
                data["source_story_id"] = source
            prepared = owner.post(prepare, headers=headers, json=data)
            prepared.raise_for_status()
            body = {"order_id": prepared.json()["order_id"]}
            assert owner.post(prepare, headers=headers, json=data).json()["order_id"] == body["order_id"]
            assert other.post(open_invoice, headers=headers, json=body).status_code == 404
            assert owner.post(open_invoice, headers=headers, json=body).status_code == 409
            proof = {**body, "checkout_digest": prepared.json()["checkout_digest"]}
            reserved_key = None
            if source is not None:
                from backend.app.services.web_test_invoice import CREATION_KEY
                # A prepared continuation must not open a new invoice when the
                # exact selected book changes; nor replay a creation POST then.
                with Session(engine) as db:
                    book = db.get(Story, source)
                    original_text = book.story_text
                def reject_changed_source():
                    with Session(engine) as db:
                        db.get(Story, source).story_text = original_text + " changed"
                        db.commit()
                        before = deepcopy(db.get(Order, body["order_id"]).meta)
                    with monkeypatch.context() as patch:
                        patch.setattr(transport.TestShopTransport, "post_test_payment", forbidden)
                        refused = owner.post(open_invoice, headers=headers, json=proof)
                    assert refused.status_code == 409, refused.text
                    with Session(engine) as db:
                        order = db.get(Order, body["order_id"])
                        assert order.meta == before
                        assert order.status == "created" and order.provider_payment_id is None
                        db.get(Story, source).story_text = original_text
                        db.commit()
                reject_changed_source()
                with Session(engine) as db:
                    assert CREATION_KEY not in db.get(Order, body["order_id"]).meta
                lost = []
                def lose_response(self, *, account_id, idempotency_key, request):
                    lost.append(idempotency_key)
                    raise ValueError("Synthetic lost creation response")
                with monkeypatch.context() as patch:
                    patch.setattr(transport.TestShopTransport, "post_test_payment", lose_response)
                    assert owner.post(open_invoice, headers=headers, json=proof).status_code == 409
                with Session(engine) as db:
                    reserved_key = db.get(Order, body["order_id"]).meta[CREATION_KEY]["idempotency_key"]
                assert lost == [reserved_key]
                reject_changed_source()
            if source is None:
                opened = owner.post(open_invoice, headers=headers, json=proof)
            else:
                # The provider creates an invoice while the selected book changes.
                # Preserve the binding for reconciliation but never expose its redirect.
                captured = []
                def change_during_post(self, *, account_id, idempotency_key, request):
                    reply = post(self, account_id=account_id,
                                 idempotency_key=idempotency_key, request=request)
                    captured.append(deepcopy(reply))
                    with Session(engine) as db:
                        db.get(Story, source).story_text = original_text + " during POST"
                        db.commit()
                    return reply
                with monkeypatch.context() as patch:
                    patch.setattr(transport.TestShopTransport, "post_test_payment", change_during_post)
                    refused = owner.post(open_invoice, headers=headers, json=proof)
                assert refused.status_code == 409, refused.text
                assert "payment_url" not in refused.json()
                assert len(captured) == 1
                with Session(engine) as db:
                    order = db.get(Order, body["order_id"])
                    assert order.status == "created"
                    assert order.provider_payment_id == captured[0]["id"]
                    assert order.meta[CREATION_KEY]["idempotency_key"] == reserved_key
                    assert "yookassa_test_receipt_v1" not in order.meta
                    db.get(Story, source).story_text = original_text
                    db.commit()
                def read_bound(self, *, account_id, payment_id):
                    assert account_id == "12345" and payment_id == captured[0]["id"]
                    return deepcopy(captured[0])
                with monkeypatch.context() as patch:
                    patch.setattr(transport.TestShopTransport, "post_test_payment", forbidden)
                    patch.setattr(transport.TestShopTransport, "get_test_payment", read_bound)
                    opened = owner.post(open_invoice, headers=headers, json=proof)
            opened.raise_for_status()
            assert opened.json()["status"] == "payment_required"
            assert len(posts) == n
            if reserved_key is not None:
                assert posts[-1][0] == reserved_key
            with Session(engine) as db:
                order = db.get(Order, body["order_id"])
                assert order.provider_payment_id == posts[-1][1] and order.status == "created"
                args = dict(order_id=order.id, owner_id=order.user_id, account_id="12345",
                            payment_id=order.provider_payment_id,
                            quote_digest=order.meta["prepared_input_v1"])
            if source is not None:
                # A bound pending payment can be resumed only while the exact
                # source remains current. Terminal evidence must still be readable.
                with Session(engine) as db:
                    before = deepcopy(db.get(Order, body["order_id"]).meta)
                    request = deepcopy(before[CREATION_KEY]["request"])
                reads = []
                def pending(self, *, account_id, payment_id):
                    reads.append(payment_id)
                    assert payment_id == args["payment_id"]
                    return dict(id=payment_id, test=True, amount=request["amount"],
                                recipient={"account_id": account_id}, metadata=request["metadata"],
                                status="pending", paid=False,
                                confirmation={"type": "redirect",
                                              "confirmation_url": "https://yoomoney.ru/test"})
                def succeeded(self, *, account_id, payment_id):
                    return {**pending(self, account_id=account_id, payment_id=payment_id),
                            "status": "succeeded", "paid": True}
                with monkeypatch.context() as patch:
                    patch.setattr(transport.TestShopTransport, "post_test_payment", forbidden)
                    patch.setattr(transport.TestShopTransport, "get_test_payment", pending)
                    resumed = owner.post(open_invoice, headers=headers, json=proof)
                    assert resumed.status_code == 200 and resumed.json()["status"] == "payment_required"
                    with Session(engine) as db:
                        db.get(Story, source).story_text = original_text + " changed"
                        db.commit()
                    blocked = owner.post(open_invoice, headers=headers, json=proof)
                    assert blocked.status_code == 409, blocked.text
                    assert "payment_url" not in blocked.json()
                    patch.setattr(transport.TestShopTransport, "get_test_payment", succeeded)
                    terminal = owner.post(open_invoice, headers=headers, json=proof)
                    assert terminal.status_code == 200, terminal.text
                    assert terminal.json() == {**body, "status": "verification_required"}
                    assert reads == [args["payment_id"]] * 3
                    with Session(engine) as db:
                        order = db.get(Order, body["order_id"])
                        assert order.meta == before and order.status == "created"
                        assert order.provider_payment_id == args["payment_id"]
                    # A succeeded provider readback is durable even if production
                    # must wait for the exact selected source to be reconciled.
                    counts = (len(generations), len(image_calls), len(posts))
                    paid_reads = _mock_invoice_readback(patch, args)
                    assert other.post(confirm, headers=headers, json=body).status_code == 404
                    receipt = None
                    for _ in range(2):
                        paid_conflict = owner.post(confirm, headers=headers, json=body)
                        assert paid_conflict.status_code == 503, paid_conflict.text
                        assert paid_conflict.headers["cache-control"] == "no-store"
                        assert owner.post(download, headers=headers, json=body).status_code == 404
                        assert other.post(download, headers=headers, json=body).status_code == 404
                        with Session(engine) as db:
                            order = db.get(Order, body["order_id"])
                            assert order.status == "paid"
                            assert order.provider_payment_id == args["payment_id"]
                            current = deepcopy(order.meta["yookassa_test_receipt_v1"])
                            assert current == before["yookassa_test_invoice_v1"]
                            if receipt is not None:
                                assert current == receipt
                            receipt = current
                            assert order.meta["rub_production_v1"] == "unstarted"
                            assert order.meta[CREATION_KEY] == before[CREATION_KEY]
                            assert db.scalar(select(Story.id).where(Story.order_id == order.id)) is None
                        assert (len(generations), len(image_calls), len(posts)) == counts
                    assert paid_reads == [("GET", "/v3/payments/" + args["payment_id"])] * 2
                    with Session(engine) as db:
                        db.get(Story, source).story_text = original_text
                        db.commit()
            assert owner.post(download, headers=headers, json=body).status_code == 404
            with monkeypatch.context() as patch:
                _mock_invoice_readback(patch, args)
                assert other.post(confirm, headers=headers, json=body).status_code == 404
                paid = owner.post(confirm, headers=headers, json=body)
                assert paid.status_code == 200, paid.text
                assert paid.json() == {**body, "status": "paid"}
                assert owner.post(confirm, headers=headers, json=body).json() == paid.json()
            assert len(generations) == n and len(image_calls) == n
            pdf = owner.post(download, headers=headers, json=body)
            pdf.raise_for_status()
            assert pdf.headers["cache-control"] == "private, no-store"
            assert owner.post(download, headers=headers, json=body).content == pdf.content
            assert other.post(download, headers=headers, json=body).status_code == 404
            reader = PdfReader(BytesIO(pdf.content))
            assert len(reader.pages) == 9
            assert sum(len(page.images) for page in reader.pages) >= 5
            notice = "Продолжение — в следующей сказке."
            texts = [page.extract_text() or "" for page in reader.pages]
            assert notice in texts[-1] and sum(t.count(notice) for t in texts) == 1
            with Session(engine) as db:
                order = db.get(Order, body["order_id"])
                book = db.scalar(select(Story).where(Story.order_id == order.id))
                assert order.status == "paid" and order.child_id == book.child_id == child_id
                assert book.status == "ready" and book.episode_number == (2 if source else 1)
                assert book_release.require_complete_pdf(book.pdf_url) == hashlib.sha256(pdf.content).hexdigest()
                return {"story_id": book.id, "order_id": order.id,
                        "episode_number": book.episode_number,
                        "series": deepcopy(order.meta["series_v1"]),
                        "previous_story": {"title": book.title, "story_text": book.story_text,
                                           "next_hook": book.next_hook},
                        "recap": deepcopy(book.recap), "memory": deepcopy(book.memory),
                        "digest": hashlib.sha256(pdf.content).hexdigest()}

        earlier = purchase(1)
        later = purchase(2)
        assert earlier["story_id"] < later["story_id"]
        assert earlier["series"]["root_order_id"] != later["series"]["root_order_id"]
        assert earlier["previous_story"]["next_hook"] != later["previous_story"]["next_hook"]
        continued = purchase(3, source=earlier["story_id"])
        assert continued["series"]["parent_story_id"] == earlier["story_id"]
        assert continued["series"]["root_order_id"] == earlier["series"]["root_order_id"]
        assert generations[2]["previous_story"] == earlier["previous_story"]
        assert generations[2]["previous_memory"] == earlier["memory"]
        assert generations[2]["previous_recap"] == earlier["recap"]
        fresh = purchase(4)
        assert fresh["series"]["parent_story_id"] is None
        assert fresh["series"]["root_order_id"] == fresh["order_id"]
        for index in (0, 1, 3):
            assert generations[index]["previous_story"] is None
            assert not generations[index]["previous_memory"] and not generations[index]["previous_recap"]
            assert not generations[index]["series_notes"]
        assert len({b["digest"] for b in (earlier, later, continued, fresh)}) == 4
        books = owner.post(library, headers=headers, json=selection).json()["books"]
        assert [b["story_id"] for b in books] == [b["story_id"] for b in (earlier, later, continued, fresh)]
        assert [b["episode_number"] for b in books] == [1, 1, 2, 1]
        assert other.post(library, headers=headers, json=selection).json()["books"] == []
        with Session(engine) as db:
            assert db.scalar(select(func.count()).select_from(Order)) == 4
            assert db.scalar(select(func.count()).select_from(Story)) == 4
        assert len({key for key, _ in posts}) == 4
        assert image_calls == [5, 5, 5, 5]


@pytest.mark.parametrize("case", [
    "disabled", "default", "valid", "no_origin", "external", "creation_off",
    "readback_off", "not_callable", "no_issuer", "same_key", "insecure", "path",
])
def test_configured_router_synthetic_executor_gate(monkeypatch, case):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from backend.app.routers import web_parent_session as module

    factory = Mock()
    monkeypatch.setattr(module, "make_parent_router", factory)
    cfg = SimpleNamespace(
        web_checkout_origin="https://closed.example.invalid",
        web_session_issuer_token="a" * 32,
        backend_internal_token="b" * 32,
        web_yookassa_test_creation_enabled=True,
        web_yookassa_test_readback_enabled=True,
    )
    executor = Mock()
    if case == "disabled":
        cfg.web_checkout_origin = ""
        assert module.make_configured_parent_router(cfg) is None
        factory.assert_not_called()
    elif case == "default":
        module.make_configured_parent_router(cfg)
        factory.assert_called_once_with(cfg.web_checkout_origin)
    elif case == "valid":
        module.make_configured_parent_router(cfg, test_generate=executor)
        factory.assert_called_once_with(cfg.web_checkout_origin, test_generate=executor)
    else:
        if case == "no_origin":
            cfg.web_checkout_origin = ""
        elif case == "external":
            cfg.web_checkout_origin = "https://closed.example.com"
        elif case == "creation_off":
            cfg.web_yookassa_test_creation_enabled = False
        elif case == "readback_off":
            cfg.web_yookassa_test_readback_enabled = False
        elif case == "not_callable":
            executor = "not a callable"
        elif case == "no_issuer":
            cfg.web_session_issuer_token = ""
        elif case == "same_key":
            cfg.web_session_issuer_token = cfg.backend_internal_token
        elif case == "insecure":
            cfg.web_checkout_origin = "http://closed.example.invalid"
        elif case == "path":
            cfg.web_checkout_origin = "https://closed.example.invalid/path"
        with pytest.raises(ValueError):
            module.make_configured_parent_router(cfg, test_generate=executor)
        factory.assert_not_called()
        sessions = Mock()
        with pytest.raises(ValueError):
            module.recover_isolated_web_order(cfg, sessions, order_id=1,
                                              owner_id=1, test_generate=executor)
        sessions.assert_not_called()
    if case in ("disabled", "default"):
        sessions = Mock()
        with pytest.raises(ValueError):
            module.recover_isolated_web_order(cfg, sessions, order_id=1,
                                              owner_id=1, test_generate=None)
        sessions.assert_not_called()
    if callable(executor):
        executor.assert_not_called()


@pytest.mark.parametrize("fixture", ["checkout_engine", "checkout_postgres"])
def test_logout_generation_does_not_revoke_new_parent(request, monkeypatch, fixture):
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
    headers = {"Origin": origin}
    issuer = {"X-Legend-Web-Issuer-Key": cfg.web_session_issuer_token}
    login = "/api/internal/web/parent-session"
    logout = "/api/web/logout"
    status = "/api/web/session-status"
    with TestClient(app, base_url=origin) as client:
        client.post(login, headers=issuer, json={"parent_subject": "1" * 32}).raise_for_status()
        old = bind_form(client, headers)
        client.post(login, headers=issuer, json={"parent_subject": "2" * 32}).raise_for_status()
        new = client.post(status, headers=headers, json={}).headers[FORM_GENERATION_HEADER]
        assert old != new
        token = client.cookies.get(COOKIE)
        stale = client.post(logout, headers=headers)
        assert stale.status_code == 409 and "set-cookie" not in stale.headers
        assert client.cookies.get(COOKIE) == token
        assert client.post(status, headers=headers, json={}).status_code == 200
        bind_form(client, headers)
        response = client.post(logout, headers=headers)
        assert response.status_code == 200 and "set-cookie" not in response.headers
        assert client.cookies.get(COOKIE) == token
        assert client.post(status, headers=headers, json={}).status_code == 401
        assert client.post(logout, headers=headers).status_code == 200
