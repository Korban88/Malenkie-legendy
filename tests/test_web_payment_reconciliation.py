"""Abandoned browser checkouts with synthetic HTTPS responses and real DB locks."""
import asyncio
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from threading import Event

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from backend.app import db as db_module
from backend.app.config import Settings, get_settings
from backend.app.models import Order, Story, User
from backend.app.services import web_payment_reconciliation as reconciliation
from backend.app.services.web_payment_reconciliation import WebPaymentReconciler
from backend.app.services.web_test_invoice import (
    CANCELLATION_KEY, bind_test_invoice, mark_rub_production_started,
)
from backend.app.services.yookassa_test_readback import VerifiedFullTestRefund
from test_telegram_checkout import checkout_engine, checkout_postgres
from test_web_test_invoice import OTHER_PAYMENT, _confirm_reserved, _mock_invoice_readback, prepared


FULL_REFUND = {'refunded_amount': {'value': '350.00', 'currency': 'RUB'}}


@pytest.fixture
def invoices(prepared, monkeypatch):
    engine, (first, second) = prepared
    cfg = get_settings()
    for attr, value in {
        'web_checkout_origin': 'https://closed.example.invalid',
        'web_session_issuer_token': 'a' * 32,
        'backend_internal_token': 'b' * 32,
        'web_yookassa_test_reconciliation_enabled': True,
        'web_yookassa_test_readback_enabled': True,
        'web_yookassa_test_creation_enabled': False,
        'web_yookassa_test_account_id': first['account_id'],
        'web_yookassa_test_secret': 'test_synthetic',
        'web_approved_books_dir': '',
        'payment_identity_registry_required': False,
    }.items():
        monkeypatch.setattr(cfg, attr, value)
    sessions = sessionmaker(bind=engine, autoflush=False)
    with sessions() as db:
        for row in (first, second):
            db.get(User, row['owner_id']).external_id = f"web:{row['owner_id']:032x}"
        db.commit()
        bind_test_invoice(db, **first)
    monkeypatch.setattr(reconciliation, 'REQUEST_GAP_SECONDS', 0)
    return cfg, sessions, first, {**second, 'payment_id': OTHER_PAYMENT}


def test_disabled_by_default_and_refuses_wrong_settings(invoices, monkeypatch):
    cfg, sessions, first, _ = invoices
    assert Settings.model_fields['web_yookassa_test_reconciliation_enabled'].default is False
    calls = _mock_invoice_readback(monkeypatch, first)
    for key, value in (
        ('web_yookassa_test_reconciliation_enabled', False),
        ('web_yookassa_test_readback_enabled', False),
        ('web_checkout_origin', ''),
        ('web_yookassa_test_account_id', ''),
        ('web_yookassa_test_secret', 'not-a-test-key'),
    ):
        with pytest.raises(ValueError):
            WebPaymentReconciler(cfg.model_copy(update={key: value}), sessions)
    assert calls == []


def test_restart_replay_and_refund_of_started_order(invoices, monkeypatch):
    cfg, sessions, first, _ = invoices
    calls = _mock_invoice_readback(monkeypatch, first)
    asyncio.run(WebPaymentReconciler(cfg, sessions).reconcile_page())
    with sessions() as db:
        order = db.get(Order, first['order_id'])
        assert order.status == 'paid'
        assert order.meta['rub_production_v1'] == 'unstarted'
        mark_rub_production_started(db, order)
        db.commit()
        before = order.meta
    worker = WebPaymentReconciler(cfg, sessions)
    asyncio.run(worker.reconcile_page())
    assert calls == [('GET', '/v3/payments/' + first['payment_id'])] * 2
    with sessions() as db:
        assert db.get(Order, first['order_id']).meta == before
        assert db.scalar(select(Story.id)) is None
    calls = _mock_invoice_readback(monkeypatch, first, change=FULL_REFUND)
    asyncio.run(worker.reconcile_page())
    asyncio.run(worker.reconcile_page())
    assert len(calls) == 1
    with sessions() as db:
        order = db.get(Order, first['order_id'])
        assert order.status == 'refunded'
        assert order.meta['yookassa_test_full_refund_v1'] == before['yookassa_test_receipt_v1']


def test_pending_does_not_starve_next_page_and_cancellation_is_terminal(invoices, monkeypatch):
    cfg, sessions, first, second = invoices
    with sessions() as db:
        bind_test_invoice(db, **second)
    monkeypatch.setattr(reconciliation, 'PAGE_PER_STATUS', 1)
    worker = WebPaymentReconciler(cfg, sessions)
    calls = _mock_invoice_readback(monkeypatch, first, change={'status': 'pending', 'paid': False})
    asyncio.run(worker.reconcile_page())
    assert calls == [('GET', '/v3/payments/' + first['payment_id'])]
    calls = _mock_invoice_readback(monkeypatch, second, change={
        'status': 'canceled', 'paid': False, 'refundable': False,
    })
    asyncio.run(worker.reconcile_page())
    assert calls == [('GET', '/v3/payments/' + second['payment_id'])]
    with sessions() as db:
        assert db.get(Order, first['order_id']).status == 'created'
        assert CANCELLATION_KEY in db.get(Order, second['order_id']).meta
    calls = _mock_invoice_readback(monkeypatch, first)
    asyncio.run(worker.reconcile_page())
    asyncio.run(worker.reconcile_page())
    assert calls == [('GET', '/v3/payments/' + first['payment_id'])] * 2


def test_skip_other_shop_and_ignore_stale_success_after_concurrent_refund(invoices, monkeypatch):
    cfg, sessions, first, second = invoices
    with sessions() as db:
        bind_test_invoice(db, **{**second, 'account_id': '45678'})
        engine = db.get_bind()

    def browser_refund():
        with monkeypatch.context() as patch:
            _mock_invoice_readback(patch, first, change=FULL_REFUND)
            with pytest.raises(VerifiedFullTestRefund):
                _confirm_reserved(engine, first)

    calls = _mock_invoice_readback(monkeypatch, first, callback=browser_refund)
    asyncio.run(WebPaymentReconciler(cfg, sessions).reconcile_page())
    assert calls == [('GET', '/v3/payments/' + first['payment_id'])]
    with sessions() as db:
        order = db.get(Order, first['order_id'])
        assert order.status == 'refunded' and 'yookassa_test_receipt_v1' not in order.meta
        assert db.get(Order, second['order_id']).status == 'created'


def test_lifespan_settles_without_browser_and_interrupts_slow_readback(invoices, monkeypatch):
    cfg, sessions, first, _ = invoices
    with sessions() as db:
        monkeypatch.setattr(db_module, 'engine', db.get_bind())
    monkeypatch.setattr(db_module, 'SessionLocal', sessions)
    spec = spec_from_file_location('backend.app._isolated_payment_main',
                                    Path(db_module.__file__).with_name('main.py'))
    main = module_from_spec(spec)
    spec.loader.exec_module(main)
    started, release = Event(), Event()

    def slow_read():
        started.set()
        release.wait(timeout=5)

    async def check_shutdown():
        calls = _mock_invoice_readback(monkeypatch, first, callback=slow_read)
        cfg.web_yookassa_test_reconciliation_enabled = False
        async with main.lifespan(main.app):
            await asyncio.sleep(0)
        assert not calls
        cfg.web_yookassa_test_reconciliation_enabled = True
        try:
            async with main.lifespan(main.app):
                assert await asyncio.to_thread(started.wait, 2)
        finally:
            release.set()

    asyncio.run(asyncio.wait_for(check_shutdown(), timeout=4))
    with sessions() as db:
        assert db.get(Order, first['order_id']).status == 'created'

    async def check_restart():
        async with main.lifespan(main.app):
            while True:
                with sessions() as db:
                    if db.get(Order, first['order_id']).status == 'paid':
                        break
                await asyncio.sleep(0.01)

    calls = _mock_invoice_readback(monkeypatch, first)
    asyncio.run(asyncio.wait_for(check_restart(), timeout=4))
    assert calls == [('GET', '/v3/payments/' + first['payment_id'])]
