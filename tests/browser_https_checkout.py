"""Real browser + product router + isolated PostgreSQL, prepayment only.
Run explicitly from the protected CI job. No provider traffic or real identities.
"""
from contextlib import contextmanager
from pathlib import Path
import os
import secrets
import shutil
import socket
import subprocess
import threading
import time

import uvicorn


@contextmanager
def serve_https(app_factory, tmp_path):
    cert, key = tmp_path / 'cert.pem', tmp_path / 'key.pem'
    subprocess.run([
        'openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
        '-keyout', str(key), '-out', str(cert), '-subj', '/CN=localhost',
        '-addext', 'subjectAltName=DNS:localhost,IP:127.0.0.1',
    ], check=True, capture_output=True, timeout=15)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        sock.listen(16)
        origin = f'https://127.0.0.1:{sock.getsockname()[1]}'
        server = uvicorn.Server(uvicorn.Config(
            app_factory(origin), host='127.0.0.1', port=0,
            ssl_certfile=str(cert), ssl_keyfile=str(key), lifespan='off',
            access_log=False, log_level='warning', proxy_headers=False,
        ))
        worker = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
        worker.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and worker.is_alive() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert server.started, 'Loopback HTTPS server did not start'
            yield origin, cert
        finally:
            server.should_exit = True
            worker.join(timeout=10)
            assert not worker.is_alive(), 'Loopback server did not stop'


def test_real_browser_prepares_owned_order_and_rejects_stale_tab(request, monkeypatch, tmp_path):
    import pytest
    from fastapi import FastAPI
    from playwright.sync_api import sync_playwright, expect
    from sqlalchemy import func, select
    from sqlalchemy.orm import Session
    from backend.app.config import get_settings
    from backend.app.db import get_db
    from backend.app.models import Child, Order, User
    from backend.app.routers.web_parent_session import COOKIE, ParentSession, make_parent_router
    from backend.app.services.yookassa_test_transport import TestShopTransport

    assert os.environ.get('LEGENDKIDS_TEST_POSTGRES_DSN'), 'Dedicated CI PostgreSQL is required'
    engine = request.getfixturevalue('checkout_postgres')
    cfg = get_settings()
    monkeypatch.setattr(cfg, 'backend_internal_token', secrets.token_hex(32))
    monkeypatch.setattr(cfg, 'web_session_issuer_token', secrets.token_hex(32))
    monkeypatch.setattr(cfg, 'web_yookassa_test_creation_enabled', False)
    monkeypatch.setattr(cfg, 'web_yookassa_test_readback_enabled', False)
    def forbidden(*args, **kwargs):
        pytest.fail('Unexpected payment provider call')
    monkeypatch.setattr(TestShopTransport, 'post_test_payment', forbidden)
    monkeypatch.setattr(TestShopTransport, 'get_test_payment', forbidden)

    def app_factory(origin):
        app = FastAPI()
        app.include_router(make_parent_router(origin))
        def dependency():
            with Session(engine) as db:
                yield db
        app.dependency_overrides[get_db] = dependency
        return app

    executable = shutil.which('google-chrome') or shutil.which('chromium') or shutil.which('chromium-browser')
    assert executable, 'CI Chromium executable is required'
    with serve_https(app_factory, tmp_path) as (origin, _cert), sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=executable, headless=True, args=['--no-sandbox'])
        try:
            # The only certificate exception is the ephemeral loopback test certificate.
            context = browser.new_context(ignore_https_errors=True, viewport={'width': 390, 'height': 844},
                                          is_mobile=True, has_touch=True, service_workers='block')
            context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(origin + '/') else route.abort())
            old = context.new_page()
            with old.expect_response(lambda r: r.url == origin + '/api/web/session-status') as unauthorized:
                assert old.goto(origin + '/').ok
            assert unauthorized.value.status == 401
            expect(old.locator('#entry')).to_be_hidden()
            expect(old.locator('#logout')).to_be_disabled()
            with Session(engine) as db:
                assert db.scalar(select(func.count()).select_from(Child)) == 0
                assert db.scalar(select(func.count()).select_from(Order)) == 0

            def issue(subject):
                result = context.request.post(origin + '/api/internal/web/parent-session',
                    headers={'X-Legend-Web-Issuer-Key': cfg.web_session_issuer_token},
                    data={'parent_subject': subject})
                assert result.ok
                cookie, = [c for c in context.cookies(origin) if c['name'] == COOKIE]
                assert cookie['secure'] and cookie['httpOnly'] and cookie['sameSite'] == 'Strict'
                assert cookie['path'] == '/'
                return cookie['value']

            a_token = issue('1' * 32)
            old.reload()
            expect(old.locator('#entry')).to_be_visible()
            expect(old.locator('#logout')).to_be_enabled()
            assert old.evaluate('isSecureContext && !!crypto.subtle && typeof crypto.randomUUID === "function"')
            assert COOKIE not in old.evaluate('document.cookie')

            order_page = context.new_page()
            order_page.goto(origin + '/')
            expect(order_page.locator('#entry')).to_be_visible()
            order_page.locator('#name').fill('Синтетический герой')
            order_page.locator('#age').fill('6')
            order_page.locator('#purpose').select_option('bedtime')
            order_page.locator('#color').fill('зелёный')
            with order_page.expect_response(lambda r: r.url == origin + '/api/web/prepare') as prepared:
                order_page.locator('#prepare').click()
            assert prepared.value.ok
            quote = prepared.value.json()
            order_id = quote['order_id']
            assert quote['money']['minor_units'] == 35000
            expect(order_page.locator('#recovery')).to_be_visible()
            expect(order_page.locator('#recovery-summary')).to_contain_text('Синтетический герой')
            order_page.locator('#accept-recovery').click()
            expect(order_page.locator('#order')).to_be_visible()
            order_page.reload()
            expect(order_page.locator('#recovery')).to_be_visible()
            order_page.locator('#accept-recovery').click()
            expect(order_page.locator('#order')).to_be_visible()

            with Session(engine) as db:
                order = db.get(Order, order_id)
                owner = db.get(User, order.user_id)
                child = db.get(Child, order.child_id)
                assert owner.external_id == 'web:' + '1' * 32 and child.user_id == owner.id
                assert order.status == 'created' and order.provider_payment_id is None
                assert order.meta['questionnaire_v1']['favorite_color'] == 'зелёный'
                assert db.scalar(select(func.count()).select_from(Order)) == 1

            # A second login replaces the shared cookie while an old, previously
            # authenticated blank tab still exists. Do not mock fetch or storage.
            b_token = issue('2' * 32)
            assert b_token != a_token
            fresh = context.new_page()
            fresh.goto(origin + '/')
            expect(fresh.locator('#entry')).to_be_visible()
            old.bring_to_front()
            old.wait_for_function("document.visibilityState === 'visible'")
            # Deterministic refresh trigger if headless focus delivery differs.
            old.evaluate("window.dispatchEvent(new Event('focus'))")
            expect(old.locator('#status')).to_contain_text('Сессия изменилась')
            expect(old.locator('#entry')).to_be_hidden()
            expect(old.locator('#logout')).to_be_disabled()
            old.locator('#logout').evaluate('(button) => button.click()')
            fresh.bring_to_front()
            def post_status(route, payload):
                return fresh.evaluate('''async ([route, body]) => {
                    const r = await fetch('/api/web/' + route, {method: 'POST',
                        headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
                    return r.status;
                }''', [route, payload])
            assert post_status('session-status', {}) == 200
            assert post_status('session-status', {'order_id': order_id}) == 404
            assert post_status('download-book', {'order_id': order_id}) == 404
            with Session(engine) as db:
                assert db.scalar(select(func.count()).select_from(Order)) == 1
                assert db.scalar(select(func.count()).select_from(Child)) == 1
                assert db.scalar(select(func.count()).select_from(ParentSession).where(ParentSession.revoked_at.is_(None))) == 2
        finally:
            browser.close()


# Imported last so the HTTPS helper can also be exercised independently of product imports.
from test_telegram_checkout import checkout_postgres  # noqa: E402,F401
