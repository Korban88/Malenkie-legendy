"""Operator-issued invitations must lead to the existing, isolated family checkout."""
from concurrent.futures import ThreadPoolExecutor
import json
import secrets
from threading import Barrier
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from backend.app.config import Settings
from backend.app.db import get_db
from backend.app.models import User
from backend.app.routers import web_parent_invite as invitations
from backend.app.routers.web_parent_session import (
    COOKIE, FORM_GENERATION_HEADER, ParentSession, make_configured_parent_router,
)
from test_telegram_checkout import checkout_engine, checkout_postgres

ORIGIN = 'https://closed.example.invalid'
REDEEM = '/api/web/parent/redeem-invite'
STATUS = '/api/web/session-status'


def _app(engine, enabled=True):
    settings = Settings(_env_file=None, web_checkout_origin=ORIGIN,
                        web_session_issuer_token=secrets.token_hex(32),
                        web_parent_invites_enabled=enabled)
    app = FastAPI()
    app.include_router(make_configured_parent_router(settings))

    def database():
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_db] = database
    return app


def _browser(app):
    return TestClient(app, base_url=ORIGIN, headers={'Origin': ORIGIN})


def _issue(engine, subject=None):
    with Session(engine) as db:
        return invitations.issue_invite(db, subject=subject)


def _sign_in(client, invitation):
    result = client.post(REDEEM, json={'code': invitation['code']})
    assert result.status_code == 200 and result.json() == {'ok': True}
    assert result.headers['cache-control'] == 'no-store'
    assert all(p in result.headers['set-cookie'] for p in (COOKIE, 'Secure', 'HttpOnly', 'SameSite=strict'))
    status = client.post(STATUS, json={})
    assert status.json() == {'status': 'authenticated'}
    client.headers[FORM_GENERATION_HEADER] = status.headers[FORM_GENERATION_HEADER]


@pytest.mark.parametrize('fixture', ['checkout_engine', 'checkout_postgres'])
def test_invitation_binds_existing_checkout_and_reissue_preserves_family(request, fixture):
    engine = request.getfixturevalue(fixture)
    app = _app(engine)
    invitation = _issue(engine)
    subject = invitation['parent_subject']
    with Session(engine) as db:
        saved = db.get(invitations.ParentInvite, subject)
        assert saved.digest != invitation['code'] and len(saved.digest) == 64
        assert saved.redeemed_at is None
    with _browser(app) as client:
        status = client.post(STATUS, json={})
        assert status.status_code == 401 and status.headers['x-legend-invite-enabled'] == '1'
        _sign_in(client, invitation)
        profile = {'name': 'Synthetic', 'age': 7, 'gender': 'neutral'}
        child = client.post('/api/web/first-profile', json=profile).json()['child_id']
        order = client.post('/api/web/prepare', json={
            'child_id': child, 'tariff': 'story', 'story_mode': 'new',
            'client_request_id': secrets.token_hex(16),
            'questionnaire': {'purpose': 'confidence', 'style': 'adventure', 'image_style': 'watercolor'},
        })
        assert order.status_code == 200 and order.json()['status'] == 'created'
        order_id = order.json()['order_id']
        assert client.post('/api/web/logout', json={}).status_code == 200
        assert client.post(STATUS, json={}).status_code == 401
    with _browser(app) as other:
        _sign_in(other, _issue(engine))
        assert other.post('/api/web/profiles', json={}).json()['profiles'] == []
        assert other.post(STATUS, json={'order_id': order_id}).status_code == 404
    old = _issue(engine, subject)
    with _browser(app) as returning:
        renewed = _issue(engine, subject)
        assert returning.post(REDEEM, json={'code': old['code']}).status_code == 401
        _sign_in(returning, renewed)
        assert returning.post('/api/web/profiles', json={}).json()['profiles'] == [
            {**profile, 'child_id': child}]
        assert returning.post(STATUS, json={'order_id': order_id}).json()['order_id'] == order_id


def test_operator_must_enable_invitations(checkout_engine):
    with _browser(_app(checkout_engine, enabled=False)) as client:
        assert client.post(REDEEM, json={}).status_code == 404
        assert 'x-legend-invite-enabled' not in client.post(STATUS, json={}).headers


def test_reject_invalid_origin_payload_and_expiry_without_echoing_code(checkout_engine):
    invite = _issue(checkout_engine)
    body = {'code': invite['code']}
    with TestClient(_app(checkout_engine), base_url=ORIGIN) as client:
        for headers in ({}, {'Origin': ORIGIN + '.other'}, [('Origin', ORIGIN), ('Origin', ORIGIN)]):
            rejected = client.post(REDEEM, json=body, headers=headers)
            assert rejected.status_code == 403
            assert rejected.headers['cache-control'] == 'no-store'
        client.headers['Origin'] = ORIGIN
        assert client.post(REDEEM, content=json.dumps(body)).status_code == 415
        for malformed in (None, {}, {'code': 'x' * 1024}, {'code': 1},
                          {**body, 'subject': invite['parent_subject']}, {'code': secrets.token_urlsafe(32)}):
            rejected = client.post(REDEEM, content=json.dumps(malformed),
                                   headers={'Content-Type': 'application/json'})
            assert rejected.status_code == 401
            assert invite['code'] not in rejected.text and 'set-cookie' not in rejected.headers
        with Session(checkout_engine) as db:
            db.execute(update(invitations.ParentInvite).values(expires_at=int(time.time())))
            db.commit()
        expired = client.post(REDEEM, json=body)
        assert expired.status_code == 401 and expired.headers['cache-control'] == 'no-store'
        assert 'set-cookie' not in expired.headers


@pytest.mark.parametrize('fixture', ['checkout_engine', 'checkout_postgres'])
def test_only_one_concurrent_redeemer_gets_a_session(request, fixture):
    engine = request.getfixturevalue(fixture)
    app = _app(engine)
    code = _issue(engine)['code']
    barrier = Barrier(2)

    def redeem():
        with _browser(app) as client:
            barrier.wait(timeout=5)
            result = client.post(REDEEM, json={'code': code})
            return result.status_code, COOKIE in client.cookies

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = [workers.submit(redeem) for _ in range(2)]
        assert sorted(f.result() for f in results) == [(200, True), (401, False)]
    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(ParentSession)) == 1


def test_session_commit_failure_leaves_code_usable(checkout_engine, monkeypatch):
    invite = _issue(checkout_engine)

    def fail_commit(db):
        raise SQLAlchemyError('temporary database failure')

    with _browser(_app(checkout_engine)) as client:
        with monkeypatch.context() as patch:
            patch.setattr(Session, 'commit', fail_commit)
            declined = client.post(REDEEM, json={'code': invite['code']})
            assert declined.status_code == 503 and 'set-cookie' not in declined.headers
        _sign_in(client, invite)


def test_operator_reissues_only_known_web_families(checkout_engine, monkeypatch, capsys):
    subject = secrets.token_hex(16)
    with pytest.raises(ValueError, match='Unknown parent'):
        _issue(checkout_engine, subject)
    with Session(checkout_engine) as db:
        db.add(User(channel='web', external_id='web:' + subject))
        db.commit()
    settings = Settings(_env_file=None, web_checkout_origin=ORIGIN, web_parent_invites_enabled=True)
    monkeypatch.setattr(invitations, 'get_settings', lambda: settings)
    monkeypatch.setattr(invitations, 'SessionLocal', sessionmaker(checkout_engine))
    monkeypatch.setattr('sys.argv', ['operator', '--subject', subject, '--ttl-minutes', '15'])
    invitations.main()
    issued = json.loads(capsys.readouterr().out)
    assert issued['parent_subject'] == subject
    assert 0 < issued['expires_at'] - int(time.time()) <= 900
    with _browser(_app(checkout_engine)) as client:
        _sign_in(client, issued)
