"""Real browser + product router + isolated PostgreSQL, synthetic payments only.
Run explicitly from the protected CI job. No provider traffic or real identities.
"""
from contextlib import contextmanager
from pathlib import Path
import hashlib
import os
import secrets
import shutil
import socket
import subprocess
import threading
import time

import pytest
import uvicorn


def chromium_executable():
    for name in ('google-chrome', 'chromium', 'chromium-browser', 'chrome', 'msedge'):
        executable = shutil.which(name)
        if executable:
            return executable
    if os.name == 'nt':
        for root in ('ProgramFiles', 'ProgramFiles(x86)', 'LOCALAPPDATA'):
            if not os.environ.get(root):
                continue
            for path in ('Google/Chrome/Application/chrome.exe', 'Microsoft/Edge/Application/msedge.exe'):
                browser = Path(os.environ[root]) / path
                if browser.is_file():
                    return str(browser)
    raise AssertionError('A local Chrome, Chromium or Edge installation is required')


@contextmanager
def serve_https(app_factory, tmp_path, *, hostname=None, control=None, lifespan='off'):
    cert, key = tmp_path / 'cert.pem', tmp_path / 'key.pem'
    subprocess.run([
        'openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
        '-keyout', str(key), '-out', str(cert), '-subj', '/CN=localhost',
        '-addext', f'subjectAltName=DNS:{hostname or "localhost"},IP:127.0.0.1',
    ], check=True, capture_output=True, timeout=15)
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(('127.0.0.1', 0))
        sock.listen(16)
        origin = f'https://{hostname or "127.0.0.1"}:{sock.getsockname()[1]}'
        server = uvicorn.Server(uvicorn.Config(
            app_factory(origin), host='127.0.0.1', port=0,
            ssl_certfile=str(cert), ssl_keyfile=str(key), lifespan=lifespan,
            access_log=False, log_level='warning', proxy_headers=False,
            timeout_graceful_shutdown=3,
        ))
        worker = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
        worker.start()

        def stop():
            server.should_exit = True
            worker.join(timeout=10)
            assert not worker.is_alive(), 'Loopback server did not stop'
            sock.close()

        if control is not None:
            control['stop'] = stop
        try:
            deadline = time.monotonic() + 10
            while not server.started and worker.is_alive() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert server.started, 'Loopback HTTPS server did not start'
            yield origin, cert
        finally:
            stop()


def test_real_browser_prepares_owned_order_and_rejects_stale_tab(request, monkeypatch, tmp_path):
    import pytest
    from fastapi import FastAPI
    from playwright.sync_api import sync_playwright, expect
    from sqlalchemy import func, select
    from sqlalchemy.orm import Session
    from backend.app.config import get_settings
    from backend.app.db import get_db
    from backend.app.models import Child, Order, User
    from backend.app.routers.web_parent_invite import issue_invite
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
        app.include_router(make_parent_router(origin, enable_invites=True))
        def dependency():
            with Session(engine) as db:
                yield db
        app.dependency_overrides[get_db] = dependency
        return app

    executable = chromium_executable()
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

            def session_cookie():
                cookie, = [c for c in context.cookies(origin) if c['name'] == COOKIE]
                assert cookie['secure'] and cookie['httpOnly'] and cookie['sameSite'] == 'Strict'
                assert cookie['path'] == '/'
                return cookie['value']

            # Only the operator sees the issuance API. The parent starts with an
            # empty browser and enters the one-time invitation on the actual page.
            with Session(engine) as db:
                invitation = issue_invite(db)
            expect(old.locator('#invite')).to_be_visible()
            old.locator('#invite-code').fill(invitation['code'])
            with old.expect_response(lambda r: r.url == origin + '/api/web/parent/redeem-invite') as redeemed:
                old.locator('#invite-submit').click()
            assert redeemed.value.ok
            expect(old.locator('#entry')).to_be_visible()
            expect(old.locator('#invite')).to_be_hidden()
            expect(old.locator('#invite-code')).to_have_value('')
            assert invitation['code'] not in old.url
            a_token = session_cookie()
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
                assert owner.external_id == 'web:' + invitation['parent_subject']
                assert child.user_id == owner.id
                assert order.status == 'created' and order.provider_payment_id is None
                assert order.meta['questionnaire_v1']['favorite_color'] == 'зелёный'
                assert db.scalar(select(func.count()).select_from(Order)) == 1

            # A second login replaces the shared cookie while an old, previously
            # authenticated blank tab still exists. Do not mock fetch or storage.
            result = context.request.post(origin + '/api/internal/web/parent-session',
                headers={'X-Legend-Web-Issuer-Key': cfg.web_session_issuer_token},
                data={'parent_subject': '2' * 32})
            assert result.ok
            b_token = session_cookie()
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
from test_telegram_checkout import checkout_engine, checkout_postgres  # noqa: E402,F401


# Shared in-process test-shop HTTP boundary. No provider traffic is possible.
import base64
from copy import deepcopy
from queue import Queue
import http.client
import json
import ssl
from uuid import UUID

ACCOUNT = '12345'
SECRET = 'test_synthetic_fixture'
CHECKOUT_HOST = 'closed.example.invalid'


def pinned_chromium(pw, cert):
    """Trust only the generated certificate's key and map the test hostname to loopback."""
    pem = subprocess.check_output(['openssl', 'x509', '-in', str(cert), '-pubkey', '-noout'])
    der = subprocess.check_output(['openssl', 'pkey', '-pubin', '-outform', 'DER'], input=pem)
    pin = base64.b64encode(hashlib.sha256(der).digest()).decode('ascii')
    return pw.chromium.launch(executable_path=chromium_executable(), headless=True, args=[
        '--no-sandbox', '--no-proxy-server',
        f'--host-resolver-rules=MAP {CHECKOUT_HOST} 127.0.0.1',
        '--ignore-certificate-errors-spki-list=' + pin,
    ])


def mobile_page(browser, origin):
    context = browser.new_context(viewport={'width': 390, 'height': 844},
        is_mobile=True, has_touch=True, accept_downloads=True, service_workers='block')
    context.route('**/*', lambda route: route.continue_()
                  if route.request.url.startswith(origin + '/') else route.abort())
    page = context.new_page()
    page.set_default_timeout(10000)
    page.set_default_navigation_timeout(15000)
    return page


class SyntheticShop:
    """One shared fixture for POST and GET adapters, retaining lost responses."""
    def __init__(self):
        self.shop = {'account_id': ACCOUNT, 'test': True, 'status': 'enabled'}
        self.by_key = {}
        self.payments = {}
        self.calls = []
        self.lose_next_post = False
        self.closed = 0

    def connect(self, host, *, timeout, context):
        assert host == 'api.yookassa.ru' and timeout == 10
        assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
        shop = self

        class Connection:
            def request(self, method, path, body=None, headers=None):
                assert headers['Authorization'] == 'Basic ' + base64.b64encode(
                    f'{ACCOUNT}:{SECRET}'.encode()).decode()
                assert headers['Accept'] == 'application/json'
                shop.calls.append((method, path, headers.get('Idempotence-Key')))
                self.status, self.data = shop.reply(method, path, body, headers)
                if method == 'POST' and shop.lose_next_post:
                    shop.lose_next_post = False
                    raise OSError('synthetic response lost after provider persisted payment')

            def getresponse(self):
                return self

            def read(self, limit):
                return json.dumps(self.data).encode()[:limit]

            def close(self):
                shop.closed += 1

        return Connection()

    def reply(self, method, path, body, headers):
        if method == 'GET' and path == '/v3/me':
            return 200, deepcopy(self.shop)
        if method == 'POST' and path == '/v3/payments':
            key = headers['Idempotence-Key']
            request = json.loads(body)
            if key in self.by_key:
                previous, pid = self.by_key[key]
                if previous != request:
                    return 400, {'error': 'synthetic idempotency conflict'}
                return 200, deepcopy(self.payments[pid])
            pid = str(UUID(int=len(self.payments) + 1))
            self.by_key[key] = (deepcopy(request), pid)
            self.payments[pid] = dict(id=pid, test=True, paid=False, status='pending',
                amount=request['amount'], recipient={'account_id': ACCOUNT},
                metadata=request['metadata'], refundable=False,
                refunded_amount={'value': '0.00', 'currency': 'RUB'},
                confirmation={'type': 'redirect', 'confirmation_url': 'https://yoomoney.ru/test'})
            return 200, deepcopy(self.payments[pid])
        if method == 'GET' and path.startswith('/v3/payments/'):
            value = self.payments.get(path.rsplit('/', 1)[-1])
            return (200, deepcopy(value)) if value else (404, {})
        raise AssertionError('Unexpected synthetic provider operation')


class ObserveCheckoutFailure:
    """Record actual ASGI error bytes without consuming the browser response."""
    def __init__(self, app, *, records):
        self.app, self.records = app, records

    async def __call__(self, scope, receive, send):
        if (scope['type'] != 'http' or scope['method'] != 'POST'
                or scope['path'] != '/api/web/confirm-test-payment'):
            return await self.app(scope, receive, send)
        status = None
        chunks = []

        async def observe(message):
            nonlocal status
            if message['type'] == 'http.response.start':
                status = message['status']
            await send(message)
            if status == 503 and message['type'] == 'http.response.body':
                chunks.append(message.get('body', b''))
                if not message.get('more_body', False):
                    self.records.put_nowait((status, b''.join(chunks)))

        await self.app(scope, receive, observe)



def recover_in_fresh_process(engine, cfg, order_id, owner_id):
    """Start a clean interpreter; only durable DB and media paths cross the boundary."""
    import sys
    from sqlalchemy import text
    with engine.connect() as conn:
        schema = conn.scalar(text('SELECT current_schema()'))
    payload = {
        'schema': schema, 'order_id': order_id, 'owner_id': owner_id,
        'settings': {key: getattr(cfg, key) for key in (
            'backend_internal_token', 'web_session_issuer_token',
            'public_base_url', 'web_checkout_origin', 'images_dir', 'stories_dir',
        )},
    }
    child = subprocess.run(
        [sys.executable, '-c',
         'import sys; sys.path.insert(0, sys.argv[1]); '
         'from browser_https_checkout import fresh_recovery_worker; fresh_recovery_worker()',
         str(Path(__file__).resolve().parent)],
        input=json.dumps(payload), text=True, capture_output=True, timeout=30,
        cwd=Path(__file__).resolve().parents[1],
    )
    assert child.returncode == 0, (child.returncode, child.stdout, child.stderr)
    reports = [line.removeprefix('RECOVERY_RESULT ') for line in child.stdout.splitlines()
               if line.startswith('RECOVERY_RESULT ')]
    assert len(reports) == 1
    result = json.loads(reports[0])
    assert result['pid'] != os.getpid()
    print('FRESH_RECOVERY ' + json.dumps(result), flush=True)
    return result


def fresh_recovery_worker():
    """Only invoked by the isolated test above, never by product startup."""
    import re
    import sys
    import uuid
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url
    from sqlalchemy.orm import Session
    from backend.app.config import get_settings
    from backend.app import book_release
    from backend.app.routers.web_parent_session import recover_isolated_web_order
    from backend.app.services import pdf_service, story_service
    from e2e_pdf_smoke import CHAPTERS, _synthetic_image

    payload = json.load(sys.stdin)
    url = make_url(os.environ['LEGENDKIDS_TEST_POSTGRES_DSN'])
    schema = payload['schema']
    assert (url.drivername == 'postgresql+psycopg'
            and url.host in ('localhost', '127.0.0.1')
            and url.username == 'legendkids_test' and url.database == 'legendkids_test'
            and not url.query and re.fullmatch(r'lk_checkout_[0-9a-f]{32}', schema))
    engine = create_engine(url, connect_args={
        'options': f'-csearch_path={schema} -cstatement_timeout=15000',
    })
    cfg = get_settings()
    generations, images, dispatches = [], [], []
    def forbidden(*args, **kwargs):
        raise AssertionError('No provider HTTP during fresh recovery')
    def synthetic_text(payload):
        generations.append(1)
        return {'title': 'Синтетическая книга', 'story_text': '\n\n'.join(
            heading + '\n\n' + paragraph for heading, paragraph in CHAPTERS),
            'image_prompts': ['test'] * 5, 'recap': ['Событие'],
            'memory': {'landmark': 'Метка'}, 'next_hook': 'Кто оставил фонарь?'}
    def synthetic_images(**kwargs):
        images.append(kwargs['count'])
        assert kwargs['count'] == 5
        urls = []
        for slot in range(5):
            name = uuid.uuid4().hex + '.png'
            _synthetic_image(Path(cfg.images_dir) / name, slot)
            urls.append(cfg.public_base_url + '/files/images/' + name)
        return urls, None
    def generate(db, data):
        dispatches.append(data['order_id'])
        return story_service.generate_story(db, data)
    try:
        with engine.connect() as conn:
            assert conn.scalar(text('SELECT current_schema()')) == schema
        with pytest.MonkeyPatch.context() as mp:
            for key, value in payload['settings'].items():
                assert key in ('backend_internal_token', 'web_session_issuer_token',
                               'public_base_url', 'web_checkout_origin', 'images_dir', 'stories_dir')
                mp.setattr(cfg, key, value)
            for key, value in {
                'web_yookassa_test_creation_enabled': True,
                'web_yookassa_test_readback_enabled': True,
                'web_yookassa_test_account_id': ACCOUNT,
                'web_yookassa_test_secret': SECRET,
                'payment_identity_registry_required': True,
                'openrouter_api_key': '', 'openai_api_key': '',
                'together_api_key': '', 'stability_api_key': '',
            }.items():
                mp.setattr(cfg, key, value)
            mp.setattr(http.client, 'HTTPSConnection', forbidden)
            mp.setattr(pdf_service, 'settings', cfg)
            mp.setattr(book_release, 'get_settings', lambda: cfg)
            mp.setattr(story_service, 'generate_story_payload', synthetic_text)
            mp.setattr(story_service, 'generate_images', synthetic_images)
            mp.setattr(story_service, 'generate_pdf', pdf_service.generate_pdf)
            recovered = recover_isolated_web_order(
                cfg, lambda: Session(engine), order_id=payload['order_id'],
                owner_id=payload['owner_id'], test_generate=generate)
        print('RECOVERY_RESULT ' + json.dumps({
            'pid': os.getpid(), 'recovered': recovered, 'generations': len(generations),
            'images': images, 'dispatches': dispatches,
        }), flush=True)
    finally:
        engine.dispose()



@contextmanager
def restarted_http_process(engine, cfg, cert, tmp_path, *, startup_recovery=False):
    """Serve the existing test database and media in a new interpreter."""
    import sys
    from urllib.parse import urlsplit
    from sqlalchemy import text
    with engine.connect() as conn:
        schema = conn.scalar(text('SELECT current_schema()'))
    origin = urlsplit(cfg.web_checkout_origin)
    assert origin.scheme == 'https' and origin.hostname == 'closed.example.invalid'
    payload = {
        'schema': schema, 'port': origin.port, 'cert': str(cert),
        'key': str(tmp_path / 'key.pem'), 'startup_recovery': startup_recovery,
        'settings': {key: getattr(cfg, key) for key in (
            'backend_internal_token', 'web_session_issuer_token',
            'public_base_url', 'web_checkout_origin', 'images_dir', 'stories_dir',
        )},
    }
    with (tmp_path / 'restarted-http.log').open('w+') as log:
        # A Windows venv launcher owns a different PID from its worker. Launch
        # the interpreter directly as multiprocessing does, preserving the venv.
        executable = sys.executable
        env = None
        if os.name == 'nt' and sys.prefix != sys.base_prefix:
            executable = sys._base_executable
            env = dict(os.environ, __PYVENV_LAUNCHER__=sys.executable)
        proc = subprocess.Popen(
            [executable, '-c',
             'import sys; sys.path.insert(0, sys.argv[1]); '
             'from browser_https_checkout import fresh_http_worker; fresh_http_worker()',
             str(Path(__file__).resolve().parent)],
            stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT, text=True, env=env,
            cwd=Path(__file__).resolve().parents[1],
        )
        try:
            proc.stdin.write(json.dumps(payload))
            proc.stdin.close()
            tls = ssl.create_default_context(cafile=str(cert))
            deadline = time.monotonic() + 15
            while True:
                assert proc.poll() is None, 'Fresh HTTP process exited before readiness'
                try:
                    with socket.create_connection(('127.0.0.1', origin.port), timeout=0.5) as raw:
                        with tls.wrap_socket(raw, server_hostname=origin.hostname):
                            pass
                    break
                except (ConnectionRefusedError, TimeoutError):
                    assert time.monotonic() < deadline, 'Fresh HTTPS readiness timeout'
                    time.sleep(0.05)
            assert proc.pid != os.getpid()
            yield proc.pid
            assert proc.poll() is None
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
            log.seek(0)
            print('RESTARTED_HTTP_LOG ' + log.read()[-3000:], flush=True)


def fresh_http_worker():
    """Isolated HTTP restart with optional synthetic startup; never the default app."""
    import re
    import sys
    from fastapi import FastAPI, Request
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url
    from sqlalchemy.orm import Session
    from backend.app.config import get_settings
    from backend.app import book_release
    from backend.app.db import get_db
    from backend.app.routers.web_parent_session import make_configured_parent_router
    from backend.app.services import pdf_service, story_service
    from backend.app.services.web_recovery_pass import make_isolated_web_recovery_lifespan
    from e2e_pdf_smoke import CHAPTERS, _synthetic_image
    import uuid

    payload = json.load(sys.stdin)
    url = make_url(os.environ['LEGENDKIDS_TEST_POSTGRES_DSN'])
    schema = payload['schema']
    assert (url.drivername == 'postgresql+psycopg'
            and url.host in ('localhost', '127.0.0.1')
            and url.username == 'legendkids_test' and url.database == 'legendkids_test'
            and not url.query and re.fullmatch(r'lk_checkout_[0-9a-f]{32}', schema))
    engine = create_engine(url, connect_args={
        'options': f'-csearch_path={schema} -cstatement_timeout=15000',
    })
    cfg = get_settings()
    generations, images = [], []
    def forbidden(*args, **kwargs):
        raise AssertionError('No provider HTTP or unapproved generation during fresh HTTP restart')

    def synthetic_text(payload):
        generations.append(1)
        return {'title': 'Синтетическая книга', 'story_text': '\n\n'.join(
            heading + '\n\n' + paragraph for heading, paragraph in CHAPTERS),
            'image_prompts': ['test'] * 5, 'recap': ['Событие'],
            'memory': {'landmark': 'Метка'}, 'next_hook': 'Кто оставил фонарь?'}

    def synthetic_images(**kwargs):
        assert kwargs['count'] == 5
        images.append(kwargs['count'])
        urls = []
        for slot in range(5):
            name = uuid.uuid4().hex + '.png'
            _synthetic_image(Path(cfg.images_dir) / name, slot)
            urls.append(cfg.public_base_url + '/files/images/' + name)
        return urls, None
    try:
        with engine.connect() as conn:
            assert conn.scalar(text('SELECT current_schema()')) == schema
        with pytest.MonkeyPatch.context() as mp:
            for key, value in payload['settings'].items():
                assert key in ('backend_internal_token', 'web_session_issuer_token',
                               'public_base_url', 'web_checkout_origin', 'images_dir', 'stories_dir')
                mp.setattr(cfg, key, value)
            for key, value in {
                'web_yookassa_test_creation_enabled': True,
                'web_yookassa_test_readback_enabled': True,
                'web_yookassa_test_account_id': ACCOUNT,
                'web_yookassa_test_secret': SECRET,
                'payment_identity_registry_required': True,
                'openrouter_api_key': '', 'openai_api_key': '',
                'together_api_key': '', 'stability_api_key': '',
            }.items():
                mp.setattr(cfg, key, value)
            mp.setattr(http.client, 'HTTPSConnection', forbidden)
            mp.setattr(book_release, 'get_settings', lambda: cfg)
            startup = payload['startup_recovery']
            if startup:
                mp.setattr(pdf_service, 'settings', cfg)
                mp.setattr(story_service, 'generate_story_payload', synthetic_text)
                mp.setattr(story_service, 'generate_images', synthetic_images)
                mp.setattr(story_service, 'generate_pdf', pdf_service.generate_pdf)
                app = FastAPI(lifespan=make_isolated_web_recovery_lifespan(
                    cfg, lambda: Session(engine), limit=1, scan_limit=2,
                    test_generate=story_service.generate_story))
            else:
                app = FastAPI()
            # HTTP requests may read books, but cannot initiate generation.
            app.include_router(make_configured_parent_router(cfg, test_generate=forbidden))

            def dependency():
                with Session(engine) as db:
                    yield db
            app.dependency_overrides[get_db] = dependency

            @app.middleware('http')
            async def process_evidence(request: Request, call_next):
                response = await call_next(request)
                response.headers['X-Test-Process'] = str(os.getpid())
                if startup:
                    report = app.state.isolated_web_recovery_page
                    response.headers['X-Test-Startup-Handoffs'] = str(report.handed_off)
                    response.headers['X-Test-Startup-Generations'] = str(len(generations))
                    response.headers['X-Test-Startup-Images'] = str(sum(images))
                return response

            uvicorn.run(app, host='127.0.0.1', port=payload['port'],
                        ssl_certfile=payload['cert'], ssl_keyfile=payload['key'],
                        lifespan='on' if startup else 'off', access_log=False, log_level='warning',
                        proxy_headers=False)
    finally:
        engine.dispose()


@pytest.mark.parametrize('interrupt_dispatch', [False, True, 'fresh-process', 'restart-http', 'startup-http'],
                         ids=['normal', 'recover-paid', 'recover-fresh-process', 'restart-http', 'startup-http'])
def test_real_browser_rub_payment_and_private_pdf(request, monkeypatch, tmp_path, interrupt_dispatch):
    """Actual Chromium, configured product router, PostgreSQL and PDF renderer.

    Synthetic identity issuance and provider HTTP responses only; no external
    navigation or real provider credentials. Keep payment and generation logic.
    """
    from io import BytesIO
    import uuid
    from fastapi import FastAPI
    from playwright.sync_api import sync_playwright, expect
    from pypdf import PdfReader
    from sqlalchemy import func, select
    from sqlalchemy.orm import Session
    from backend.app import book_release
    from backend.app.config import get_settings
    from backend.app.db import get_db
    from backend.app.models import Order, Story
    from backend.app.routers.web_parent_session import (
        COOKIE, make_configured_parent_router, recover_isolated_web_order,
    )
    from backend.app.services import pdf_service, story_service
    from e2e_pdf_smoke import CHAPTERS, _synthetic_image
    from test_payment_registry_writers import activate, rows

    def stage(name):
        print(f'BROWSER_CHECKOUT[{interrupt_dispatch=}] {name}', flush=True)

    stage('fixture begin')
    assert os.environ.get('LEGENDKIDS_TEST_POSTGRES_DSN'), 'Dedicated CI PostgreSQL is required'
    engine = request.getfixturevalue('checkout_postgres')
    # Explicit migration and activation are mandatory for cancellation rotation.
    activate(engine, monkeypatch)
    stage('fixture and registry ready')
    cfg = get_settings()
    images_dir, stories_dir = tmp_path / 'images', tmp_path / 'books'
    images_dir.mkdir()
    stories_dir.mkdir()
    shop = SyntheticShop()
    monkeypatch.setattr(http.client, 'HTTPSConnection', shop.connect)
    generations, image_calls = [], []
    dispatch_attempts = []
    fresh_process = interrupt_dispatch in ('fresh-process', 'restart-http')
    restart_http = interrupt_dispatch == 'restart-http'
    server_control = {}
    fresh_reports = []
    failure_responses = Queue()

    def isolated_generate(db, payload):
        dispatch_attempts.append(payload['order_id'])
        if interrupt_dispatch and len(dispatch_attempts) == 1:
            # Fault after the durable payment commit but before production claim.
            raise RuntimeError('synthetic pre-generation interruption')
        return story_service.generate_story(db, payload)

    def synthetic_text(payload):
        generations.append(deepcopy(payload))
        return {'title': 'Синтетическая книга', 'story_text': '\n\n'.join(
            heading + '\n\n' + paragraph for heading, paragraph in CHAPTERS),
            'image_prompts': ['test'] * 5, 'recap': ['Событие'],
            'memory': {'landmark': 'Метка'}, 'next_hook': 'Кто оставил фонарь?'}

    def synthetic_images(**kwargs):
        image_calls.append(kwargs['count'])
        assert kwargs['count'] == 5
        urls = []
        for slot in range(5):
            name = uuid.uuid4().hex + '.png'
            _synthetic_image(images_dir / name, slot)
            urls.append(cfg.public_base_url + '/files/images/' + name)
        return urls, None

    def app_factory(origin):
        for key, value in {
            'backend_internal_token': secrets.token_hex(32),
            'web_session_issuer_token': secrets.token_hex(32),
            'web_yookassa_test_creation_enabled': True,
            'web_yookassa_test_readback_enabled': True,
            'web_yookassa_test_account_id': ACCOUNT,
            'web_yookassa_test_secret': SECRET,
            'public_base_url': origin,
            'web_checkout_origin': origin,
            'images_dir': str(images_dir),
            'stories_dir': str(stories_dir),
        }.items():
            monkeypatch.setattr(cfg, key, value)
        monkeypatch.setattr(pdf_service, 'settings', cfg)
        monkeypatch.setattr(book_release, 'get_settings', lambda: cfg)
        monkeypatch.setattr(story_service, 'generate_story_payload', synthetic_text)
        monkeypatch.setattr(story_service, 'generate_images', synthetic_images)
        monkeypatch.setattr(story_service, 'generate_pdf', pdf_service.generate_pdf)
        app = FastAPI()
        app.include_router(make_configured_parent_router(cfg, test_generate=isolated_generate))
        app.add_middleware(ObserveCheckoutFailure, records=failure_responses)

        def dependency():
            with Session(engine) as db:
                yield db
        app.dependency_overrides[get_db] = dependency
        return app

    stage('starting HTTPS and Playwright')
    with serve_https(app_factory, tmp_path, hostname=CHECKOUT_HOST, control=server_control) as (origin, cert), sync_playwright() as pw:
        stage('HTTPS and Playwright ready')
        browser = pinned_chromium(pw, cert)
        try:
            stage('Chromium ready')
            def login(subject):
                page = mobile_page(browser, origin)
                context = page.context
                with page.expect_response(lambda r: r.url == origin + '/api/web/session-status') as rejected:
                    assert page.goto(origin + '/').ok
                assert rejected.value.status == 401
                expect(page.locator('#entry')).to_be_hidden()
                # Only this synthetic test has the internal issuer key. Use
                # same-origin browser fetch so Chromium itself processes Set-Cookie.
                status = page.evaluate('''async ([key, subject]) => {
                    const r = await fetch('/api/internal/web/parent-session', {
                        method: 'POST', headers: {'Content-Type': 'application/json',
                        'X-Legend-Web-Issuer-Key': key}, body: JSON.stringify({parent_subject: subject}),
                        signal: AbortSignal.timeout(10000)});
                    return r.status;
                }''', [cfg.web_session_issuer_token, subject])
                assert status == 200
                cookie, = [c for c in context.cookies(origin) if c['name'] == COOKIE]
                assert cookie['secure'] and cookie['httpOnly'] and cookie['sameSite'] == 'Strict'
                assert COOKIE not in page.evaluate('document.cookie')
                page.reload()
                expect(page.locator('#entry')).to_be_visible()
                return context, page

            def click_response(page, button, endpoint):
                with page.expect_response(lambda r: r.url == origin + '/api/web/' + endpoint,
                                          timeout=20000) as response:
                    stage('click ' + endpoint)
                    page.locator('#' + button).click(timeout=10000)
                return response.value

            def direct_status(page, endpoint, order_id):
                return page.evaluate('''async ([endpoint, order_id]) => {
                    const r = await fetch('/api/web/' + endpoint, {method: 'POST',
                        headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify({order_id}), signal: AbortSignal.timeout(10000)}); return r.status;
                }''', [endpoint, order_id])

            stage('owner login')
            owner, page = login('1' * 32)
            stage('owner authenticated')
            page.locator('#name').fill('Синтетический герой')
            page.locator('#age').fill('6')
            page.locator('#purpose').select_option('bedtime')
            page.locator('#color').fill('зелёный')
            prepared = click_response(page, 'prepare', 'prepare')
            assert prepared.ok
            quote = prepared.json()
            order_id = quote['order_id']
            assert quote['money']['minor_units'] == 35000
            expect(page.locator('#recovery')).to_be_visible()
            page.locator('#accept-recovery').click()
            expect(page.locator('#order')).to_be_visible()
            assert direct_status(page, 'download-book', order_id) == 404

            stage('unpaid download denied')
            opened = click_response(page, 'open', 'open-test-invoice')
            assert opened.ok and opened.json()['status'] == 'payment_required'
            expect(page.locator('#pay')).to_be_visible()
            assert len(shop.payments) == 1
            first = next(iter(shop.payments))
            assert shop.payments[first]['amount'] == {'value': '350.00', 'currency': 'RUB'}
            assert shop.payments[first]['metadata']['order_id'] == str(order_id)
            # Provider-side synthetic cancellation, not a browser-supplied receipt.
            shop.payments[first]['status'] = 'canceled'
            canceled = click_response(page, 'confirm', 'confirm-test-payment')
            assert canceled.ok and canceled.json()['status'] == 'canceled'
            expect(page.locator('#retry-payment')).to_be_visible()
            retried = click_response(page, 'retry-payment', 'retry-test-invoice')
            assert retried.ok, (retried.status, retried.text())
            assert retried.json()['status'] == 'payment_required'
            expect(page.locator('#pay')).to_be_visible()
            assert len(shop.payments) == 2
            second = next(pid for pid in shop.payments if pid != first)
            shop.payments[second].update(status='succeeded', paid=True, refundable=True)
            paid = click_response(page, 'confirm', 'confirm-test-payment')
            stage('confirmation response received')
            if interrupt_dispatch:
                assert paid.status == 503, paid.status
                stage('503 status verified')
                # Playwright Response.json() has no per-call timeout. Read the
                # actual ASGI error body without issuing another payment request.
                status, error_body = failure_responses.get(timeout=5)
                assert status == 503
                assert json.loads(error_body)['detail'] == 'Paid order production unavailable'
                stage('503 ASGI body verified')
                expect(page.locator('#status')).to_contain_text('Не удалось завершить действие', timeout=10000)
                expect(page.locator('#confirm')).to_be_enabled(timeout=10000)
                stage('503 displayed and controls released')
                assert generations == [] and image_calls == []
                with Session(engine) as db:
                    order = db.get(Order, order_id)
                    assert order.status == 'paid' and order.provider_payment_id == second
                    assert order.meta['rub_production_v1'] == 'unstarted'
                    assert db.scalar(select(func.count()).select_from(Story)) == 0
                    owner_id = order.user_id
                stage('durable paid snapshot verified')
                assert direct_status(page, 'download-book', order_id) == 404
                stage('interrupted download denied; recovery begins')
                if interrupt_dispatch == 'startup-http':
                    # No explicit recovery or second payment confirmation: the
                    # new HTTP process must recover before accepting connections.
                    other, stranger = login('2' * 32)
                    original_cookie = next(c for c in owner.cookies(origin) if c['name'] == COOKIE)
                    provider_calls = len(shop.calls)
                    server_control['stop']()
                    pdf = None
                    pids = []
                    for expected in (1, 0):
                        with restarted_http_process(engine, cfg, cert, tmp_path, startup_recovery=True) as pid:
                            pids.append(pid)
                            with page.expect_response(lambda r: r.url == origin + '/api/web/session-status',
                                                      timeout=15000) as response:
                                page.reload()
                            assert response.value.status == 200
                            headers = response.value.headers
                            assert headers['x-test-process'] == str(pid)
                            assert headers['x-test-startup-handoffs'] == str(expected)
                            assert headers['x-test-startup-generations'] == str(expected)
                            assert headers['x-test-startup-images'] == str(expected * 5)
                            assert next(c for c in owner.cookies(origin) if c['name'] == COOKIE) == original_cookie
                            # Actual same-origin Chromium request, not a second
                            # confirm or an internal filesystem read.
                            result = page.evaluate('''async (order_id) => {
                                const r = await fetch('/api/web/download-book', {method: 'POST',
                                    headers: {'Content-Type': 'application/json'},
                                    body: JSON.stringify({order_id}), signal: AbortSignal.timeout(15000)});
                                if (!r.ok) return {status: r.status};
                                const bytes = new Uint8Array(await r.arrayBuffer());
                                let raw = '';
                                for (let i = 0; i < bytes.length; i += 8192)
                                    raw += String.fromCharCode(...bytes.subarray(i, i + 8192));
                                return {status: r.status, pdf: btoa(raw)};
                            }''', order_id)
                            assert result['status'] == 200
                            delivered = base64.b64decode(result['pdf'], validate=True)
                            if pdf is None:
                                pdf = delivered
                            assert delivered == pdf
                            assert direct_status(stranger, 'download-book', order_id) == 404
                            assert direct_status(stranger, 'confirm-test-payment', order_id) == 404
                            with Session(engine) as db:
                                order = db.get(Order, order_id)
                                book = db.scalar(select(Story).where(Story.order_id == order_id))
                                assert order.status == 'paid' and order.provider_payment_id == second
                                assert book.status == 'ready'
                                assert book_release.require_complete_pdf(book.pdf_url) == hashlib.sha256(pdf).hexdigest()
                                assert db.scalar(select(func.count()).select_from(Order)) == 1
                                assert db.scalar(select(func.count()).select_from(Story)) == 1
                            print(f'HTTP_STARTUP pid={pid} handoffs={expected} pdf_sha256={hashlib.sha256(pdf).hexdigest()}', flush=True)
                    assert len(set(pids)) == 2
                    reader = PdfReader(BytesIO(pdf))
                    assert len(reader.pages) == 9
                    assert sum(len(p.images) for p in reader.pages) >= 5
                    notice = 'Продолжение — в следующей сказке.'
                    assert sum((p.extract_text() or '').count(notice) for p in reader.pages) == 1
                    assert dispatch_attempts == [order_id] and generations == [] and image_calls == []
                    assert len(shop.payments) == 2 and len(shop.calls) == provider_calls
                    assert shop.closed == len(shop.calls)
                    assert rows(engine) == {('link', first, order_id), ('link', second, order_id)}
                    other.close()
                    owner.close()
                    stage('automatic HTTP startup recovery verified')
                    return
                if fresh_process:
                    first_report = recover_in_fresh_process(engine, cfg, order_id, owner_id)
                    assert first_report['recovered'] is True
                    assert first_report['generations'] == 1 and first_report['images'] == [5]
                    assert first_report['dispatches'] == [order_id]
                    second_report = recover_in_fresh_process(engine, cfg, order_id, owner_id)
                    assert second_report['recovered'] is False
                    assert second_report['generations'] == 0 and second_report['images'] == []
                    assert second_report['dispatches'] == []
                    assert first_report['pid'] != second_report['pid']
                    fresh_reports.extend([first_report, second_report])
                    assert dispatch_attempts == [order_id]
                else:
                    assert recover_isolated_web_order(cfg, lambda: Session(engine),
                        order_id=order_id, owner_id=owner_id, test_generate=isolated_generate)
                    stage('first recovery returned')
                    assert not recover_isolated_web_order(cfg, lambda: Session(engine),
                        order_id=order_id, owner_id=owner_id, test_generate=isolated_generate)
                    assert dispatch_attempts == [order_id, order_id]
                stage('second recovery skipped; reloading saved order')
                page.reload()
                expect(page.locator('#order')).to_be_visible()
                expect(page.locator('#confirm')).to_be_enabled()
                stage('saved order restored')
                paid = click_response(page, 'confirm', 'confirm-test-payment')
            assert paid.ok, (paid.status, paid.text())
            assert paid.json() == {'order_id': order_id, 'status': 'paid'}
            expect(page.locator('#status')).to_contain_text('Оплата подтверждена')
            if fresh_process:
                assert generations == [] and image_calls == [] and len(fresh_reports) == 2
            else:
                assert len(generations) == 1 and image_calls == [5]
            stage('confirmed once; reload for delivery')

            page.reload()
            expect(page.locator('#order')).to_be_visible()
            expect(page.locator('#open')).to_be_hidden()
            expect(page.locator('#status')).to_contain_text('Оплата подтверждена')
            def download():
                with page.expect_download(timeout=20000) as event:
                    page.locator('#download').click()
                return Path(event.value.path()).read_bytes()

            stage('download begins')
            pdf = download()
            expect(page.locator('#status')).to_contain_text('PDF получен')
            assert download() == pdf
            reader = PdfReader(BytesIO(pdf))
            assert len(reader.pages) == 9
            assert sum(len(p.images) for p in reader.pages) >= 5
            notice = 'Продолжение — в следующей сказке.'
            assert sum((p.extract_text() or '').count(notice) for p in reader.pages) == 1
            digest = hashlib.sha256(pdf).hexdigest()
            with Session(engine) as db:
                order = db.get(Order, order_id)
                book = db.scalar(select(Story).where(Story.order_id == order_id))
                assert order.status == 'paid' and order.provider_payment_id == second
                assert book.status == 'ready' and book_release.require_complete_pdf(book.pdf_url) == digest
                assert db.scalar(select(func.count()).select_from(Order)) == 1
                assert db.scalar(select(func.count()).select_from(Story)) == 1

            stage('PDF validated; foreign login')
            other, stranger = login('2' * 32)
            assert direct_status(stranger, 'download-book', order_id) == 404
            assert direct_status(stranger, 'confirm-test-payment', order_id) == 404
            if restart_http:
                # The original server is stopped, not merely a new database session.
                # Preserve both browser contexts and the exact origin/certificate.
                stage('stopping original HTTP server')
                original_cookie = next(c for c in owner.cookies(origin) if c['name'] == COOKIE)
                server_control['stop']()
                with restarted_http_process(engine, cfg, cert, tmp_path) as pid:
                    stage('fresh HTTP process ready')
                    with page.expect_response(lambda r: r.url == origin + '/api/web/session-status',
                                              timeout=15000) as response:
                        page.reload()
                    assert response.value.status == 200
                    assert response.value.headers['x-test-process'] == str(pid)
                    assert next(c for c in owner.cookies(origin) if c['name'] == COOKIE) == original_cookie
                    expect(page.locator('#order')).to_be_visible()
                    assert download() == pdf
                    assert download() == pdf
                    assert direct_status(stranger, 'download-book', order_id) == 404
                    assert direct_status(stranger, 'confirm-test-payment', order_id) == 404
                    with Session(engine) as db:
                        assert db.get(Order, order_id).status == 'paid'
                        assert db.scalar(select(func.count()).select_from(Order)) == 1
                        assert db.scalar(select(func.count()).select_from(Story)) == 1
                    assert len(shop.payments) == 2 and shop.closed == len(shop.calls)
                    assert rows(engine) == {('link', first, order_id), ('link', second, order_id)}
                    print(f'HTTP_RESTART pid_before={os.getpid()} pid_after={pid} pdf_sha256={digest}', flush=True)
                    other.close()
                    owner.close()
                stage('restart checks passed')
                return
            other.close()
            # Full refund removes the previously delivered book from this order.
            shop.payments[second]['refunded_amount']['value'] = '350.00'
            refunded = click_response(page, 'confirm', 'confirm-test-payment')
            assert refunded.ok and refunded.json()['status'] == 'refunded'
            page.reload()
            expect(page.locator('#status')).to_contain_text('Оплата возвращена')
            expect(page.locator('#open')).to_be_hidden()
            expect(page.locator('#download')).to_be_hidden()
            assert direct_status(page, 'download-book', order_id) == 404
            with Session(engine) as db:
                assert db.get(Order, order_id).status == 'refunded'
            if fresh_process:
                assert generations == [] and image_calls == [] and len(fresh_reports) == 2
            else:
                assert len(generations) == 1 and image_calls == [5]
            assert dispatch_attempts == [order_id] * (2 if interrupt_dispatch and not fresh_process else 1)
            assert len(shop.payments) == 2 and shop.closed == len(shop.calls)
            assert rows(engine) == {('link', first, order_id), ('link', second, order_id)}
            owner.close()
            stage('all checks passed')
        finally:
            stage('closing browser')
            browser.close()
            stage('browser closed')


def test_mobile_family_library_and_approved_series(request, monkeypatch, tmp_path):
    """Exercise the actual app and its approved-book worker, without a generation seam."""
    from importlib.util import module_from_spec, spec_from_file_location
    from io import BytesIO
    from playwright.sync_api import expect, sync_playwright
    from pypdf import PdfReader
    from sqlalchemy import select
    from sqlalchemy.orm import sessionmaker
    from backend.app import book_release, db as db_module, series_memory
    from backend.app.config import get_settings
    from backend.app.models import Order, Story
    from backend.app.routers.web_parent_invite import issue_invite
    from backend.app.services import pdf_service, story_service, web_fulfillment
    from backend.app.services.story_lineage import saved_series
    from e2e_pdf_smoke import CHAPTERS
    from test_payment_registry_writers import activate, rows
    from test_web_fulfillment import publish

    # CI provides a dedicated loopback PostgreSQL. A standalone local run can
    # exercise the same checkout on the disposable SQLite fixture.
    fixture = 'checkout_postgres' if os.environ.get('LEGENDKIDS_TEST_POSTGRES_DSN') else 'checkout_engine'
    engine = request.getfixturevalue(fixture)
    activate(engine, monkeypatch)
    sessions = sessionmaker(bind=engine, autoflush=False)
    monkeypatch.setattr(db_module, 'engine', engine)
    monkeypatch.setattr(db_module, 'SessionLocal', sessions)
    cfg = get_settings()
    shop = SyntheticShop()
    monkeypatch.setattr(http.client, 'HTTPSConnection', shop.connect)
    approved = tmp_path / 'approved'
    approved.mkdir()
    monkeypatch.setattr(web_fulfillment, 'POLL_SECONDS', 0.2)

    def forbidden(*args, **kwargs):
        pytest.fail('An approved book must never call a generation provider')

    monkeypatch.setattr(story_service, 'generate_story_payload', forbidden)
    monkeypatch.setattr(story_service, 'generate_images', forbidden)
    monkeypatch.setattr(pdf_service, 'settings', cfg)
    monkeypatch.setattr(book_release, 'get_settings', lambda: cfg)

    def app_factory(origin):
        for key, value in {
            'backend_internal_token': secrets.token_hex(32),
            'web_session_issuer_token': secrets.token_hex(32),
            'web_parent_invites_enabled': True,
            'web_yookassa_test_creation_enabled': True,
            'web_yookassa_test_readback_enabled': True,
            'web_yookassa_test_account_id': ACCOUNT,
            'web_yookassa_test_secret': SECRET,
            'web_approved_books_dir': str(approved),
            'public_base_url': origin,
            'web_checkout_origin': origin,
            'images_dir': str(tmp_path / 'images'),
            'stories_dir': str(tmp_path / 'books'),
        }.items():
            monkeypatch.setattr(cfg, key, value)
        spec = spec_from_file_location('backend.app._isolated_series_main',
                                       Path(db_module.__file__).with_name('main.py'))
        module = module_from_spec(spec)
        spec.loader.exec_module(module)
        assert module.engine is engine and module.SessionLocal is sessions
        return module.app

    def action(page, button, route):
        with page.expect_response(origin + '/api/web/' + route) as reply:
            page.locator('#' + button).click()
        assert reply.value.ok, (route, reply.value.status)
        return reply.value.json()

    def enter(subject=None, *, path='/'):
        with sessions() as db:
            invite = issue_invite(db, subject=subject)
        page = mobile_page(browser, origin)
        assert page.goto(origin + path).ok
        page.locator('#invite-code').fill(invite['code'])
        action(page, 'invite-submit', 'parent/redeem-invite')
        expect(page.locator('#entry')).to_be_visible()
        return page, invite['parent_subject']

    def download(page, button):
        with page.expect_download(timeout=20000) as event:
            page.locator('#' + button).click()
        return Path(event.value.path()).read_bytes()

    def library(page):
        page.locator('#profile-choice').select_option(str(child_id))
        books = action(page, 'books-open', 'books')['books']
        assert {b['story_id']: b['episode_number'] for b in books} == episodes
        assert all(b['can_continue'] for b in books)
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')

    def release(quote, title, world):
        # Publish all five synthetic images and their final manifest atomically.
        digest = quote['checkout_digest']
        staged = tmp_path / digest
        manifest = publish(staged)
        manifest.update(title=title, memory={'world_name': world} if world else {},
                        next_hook=f'Куда ведёт тропинка из книги «{title}»?')
        (staged / 'book.json').write_text(json.dumps(manifest), encoding='utf-8')
        staged.rename(approved / digest)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            with sessions() as db:
                story = db.scalar(select(Story).where(Story.order_id == quote['order_id']))
                if story and story.status == 'ready':
                    assert story.child_id == child_id and story.title == title
                    assert story.story_text == manifest['story_text']
                    assert story.next_hook == manifest['next_hook']
                    return story
            time.sleep(0.1)
        pytest.fail('Approved-book worker did not deliver the paid order')

    def validate_pdf(pdf, story):
        assert hashlib.sha256(pdf).hexdigest() == book_release.require_complete_pdf(story.pdf_url)
        reader = PdfReader(BytesIO(pdf))
        assert len(reader.pages) == 9
        assert sum(len(p.images) for p in reader.pages) == 5
        text = ''.join(''.join(p.extract_text().split()) for p in reader.pages)
        assert ''.join(story.title.split()) in text
        end = 0
        for _, paragraph in CHAPTERS:
            block = ''.join(paragraph.split())
            end = text.index(block, end) + len(block)
        hook = ''.join(story.next_hook.split())
        notice = 'Продолжение—вследующейсказке.'
        assert text.count(notice) == 1
        assert text.index(hook, end) < text.index(notice)

    episodes, copies, order_ids = {}, {}, []
    with serve_https(app_factory, tmp_path, hostname=CHECKOUT_HOST, lifespan='on') as (origin, cert), \
            sync_playwright() as pw:
        browser = pinned_chromium(pw, cert)
        try:
            page, subject = enter(path='/?utm_content=clip_01a')
            page.locator('#name').fill('Лена')
            page.locator('#age').fill('7')
            page.locator('#gender').select_option('female')
            for title, episode, world in [('Находка', 1, 'Лес'), ('Огонёк', 2, 'Лес'), ('Звезда', 1, 'Поляна')]:
                source_id = next(iter(episodes)) if episode == 2 else None
                if episodes:
                    page.locator('#book-choice').select_option(str(source_id) if source_id else 'new')
                page.locator('#purpose').select_option('friendship')
                page.locator('#genre').select_option('adventure')
                page.locator('#art').select_option('watercolor')
                page.locator('#animal').fill('Лис')
                page.locator('#color').fill('зелёный')
                quote = action(page, 'prepare', 'prepare')
                if not episodes:
                    child_id = quote['checkout_choice']['child_id']
                assert quote['checkout_choice'] == {
                    'child_id': child_id, 'source_story_id': source_id,
                    'story_mode': 'continue' if source_id else 'new',
                }
                order_ids.append(quote['order_id'])
                page.locator('#accept-recovery').click()
                assert action(page, 'open', 'open-test-invoice')['status'] == 'payment_required'
                assert len(shop.payments) == len(order_ids)
                payment = next(reversed(shop.payments.values()))
                assert payment['metadata']['order_id'] == str(quote['order_id'])
                payment.update(status='succeeded', paid=True, refundable=True)
                assert action(page, 'confirm', 'confirm-test-payment')['status'] == 'paid'
                page.reload()
                expect(page.locator('#download')).to_be_visible()
                expect(page.locator('#open')).to_be_hidden()
                # The sequel must inherit its world and open threads from the
                # first book. Only a new series receives a world in the input.
                story = release(quote, title, None if source_id else world)
                root = order_ids[0] if source_id else quote['order_id']
                with sessions() as db:
                    order = db.get(Order, quote['order_id'])
                    if len(order_ids) == 1:
                        assert order.meta['attribution_v1'] == {'source_code': 'clip_01a'}
                    else:
                        assert 'attribution_v1' not in order.meta
                    lineage = saved_series(order)
                    assert lineage['root_order_id'] == root and lineage['parent_story_id'] == source_id
                assert story.episode_number == episode
                snapshot = story.memory[series_memory.SNAPSHOT_KEY]
                assert snapshot['root_order_id'] == root and snapshot['state']['world'] == world
                threads = snapshot['state']['open']
                assert len(threads) == episode and any(t['text'] == story.next_hook for t in threads)
                pdf = download(page, 'download')
                validate_pdf(pdf, story)
                episodes[story.id] = episode
                copies[story.id] = pdf
                page.locator('#return-library').click()
                library(page)

            page.context.close()
            other, _ = enter()
            assert action(other, 'profiles-open', 'profiles')['profiles'] == []
            foreign = other.evaluate("""async child_id => {
                const post = async (route, body, headers = {}) => fetch('/api/web/' + route, {
                    method: 'POST', headers: {'Content-Type': 'application/json', ...headers},
                    body: JSON.stringify(body)});
                const session = await post('session-status', {});
                const key = 'X-Legend-Session-Generation';
                const result = await post('books', {child_id}, {[key]: session.headers.get(key)});
                return result.json();
            }""", child_id)
            assert foreign == {'books': [], 'next_after_story_id': None}
            for order_id in order_ids:
                status = other.evaluate("""async order_id => (await fetch('/api/web/download-book', {
                    method: 'POST', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({order_id})})).status""", order_id)
                assert status == 404
            other.context.close()

            returning, _ = enter(subject)
            action(returning, 'profiles-open', 'profiles')
            library(returning)
            for story_id, original in copies.items():
                returning.locator('#download-choice').select_option(str(story_id))
                assert download(returning, 'download-library') == original
            # The most recent book belongs to another series. The explicit
            # selection of the oldest book must win without opening an invoice.
            original_id = next(iter(episodes))
            returning.locator('#book-choice').select_option(str(original_id))
            choice = action(returning, 'prepare', 'prepare')['checkout_choice']
            assert choice == {'child_id': child_id, 'source_story_id': original_id, 'story_mode': 'continue'}
            assert len(set(copies.values())) == len(shop.payments) == len(rows(engine)) == 3
            assert len(list(Path(cfg.stories_dir).glob('*.pdf'))) == 3
        finally:
            browser.close()
