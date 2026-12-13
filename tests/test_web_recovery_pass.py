"""Bounded recovery page on the real invoice and claim interfaces."""
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from backend.app.models import User, Order, Story
from backend.app.money import Money
from backend.app.services import story_service, yookassa_test_readback
from backend.app.services.web_recovery_pass import RecoveryPage, run_isolated_web_recovery_page
from backend.app.services.web_test_invoice import (
    InvalidTestPaymentEvidence, _prepared_quote, bind_test_invoice, mark_rub_production_started,
)
from test_telegram_checkout import checkout_engine, checkout_postgres
from test_web_test_invoice import prepared, OTHER_PAYMENT, _mock_invoice_readback, _confirm_reserved


@pytest.mark.parametrize('mode', ['one_page', 'two_pages', 'startup_cursor', 'executor_error', 'external_origin',
    'quote', 'binding', 'payment_id', 'account', 'invoice_shape', 'infra', 'plain_error',
    'zero_amount', 'negative_amount'])
def test_recovery_page(prepared, monkeypatch, mode):
    engine, (first, second) = prepared
    second = {**second, 'payment_id': OTHER_PAYMENT}
    assert first['order_id'] < second['order_id']
    with Session(engine) as db:
        for i, args in enumerate((first, second)):
            db.get(User, args['owner_id']).external_id = f'web:page-probe-{i}'
        db.commit()
    for args in (first, second):
        with Session(engine) as db:
            bind_test_invoice(db, **args)
        reads = _mock_invoice_readback(monkeypatch, args)
        _confirm_reserved(engine, args)
        assert len(reads) == 1

    def forbidden(*args, **kwargs):
        pytest.fail('Unexpected provider read during isolated recovery')

    monkeypatch.setattr(yookassa_test_readback, 'read_verified_test_payment', forbidden)
    with Session(engine) as db:
        bad = db.get(Order, first['order_id'])
        meta = dict(bad.meta)
        if mode in ('zero_amount', 'negative_amount'):
            bad.amount_rub = 0 if mode == 'zero_amount' else -1
        elif mode == 'quote':
            meta['questionnaire_v1'] = {'purpose': 'fear'}
        elif mode == 'binding':
            meta['yookassa_test_invoice_v1'] = {**meta['yookassa_test_invoice_v1'], 'amount_minor': 1}
        elif mode == 'payment_id':
            meta['yookassa_test_invoice_v1'] = {**meta['yookassa_test_invoice_v1'], 'payment_id': 'invalid'}
        elif mode == 'account':
            meta['yookassa_test_invoice_v1'] = {**meta['yookassa_test_invoice_v1'], 'account_id': 'invalid'}
        elif mode == 'invoice_shape':
            meta['yookassa_test_invoice_v1'] = 'corrupt'
        else:
            meta['yookassa_test_receipt_v1'] = {'corrupt': True}
        bad.meta = meta
        db.commit()
    if mode in ('infra', 'plain_error'):
        def fail_evidence(db, order):
            if mode == 'infra':
                raise RuntimeError('Synthetic storage interruption')
            raise ValueError('Verified RUB test receipt required')
        monkeypatch.setattr(story_service, 'require_verified_test_invoice', fail_evidence)
    cfg = SimpleNamespace(web_checkout_origin='https://closed.example.invalid',
        web_session_issuer_token='1'*32, backend_internal_token='2'*32,
        web_yookassa_test_creation_enabled=True, web_yookassa_test_readback_enabled=True)
    calls = []

    def claim_only(db, payload):
        assert not db.in_transaction()
        order = db.get(Order, payload['order_id'])
        assert order.user_id == second['owner_id']
        assert order.child_id == payload['child_id']
        calls.append(order.id)
        if mode == 'executor_error':
            # Identical message from an executor must not be mistaken for
            # rejected evidence before handoff.
            raise InvalidTestPaymentEvidence('Verified RUB test receipt required')
        mark_rub_production_started(db, order)
        db.commit()

    sessions = sessionmaker(bind=engine)

    def run(after, limit):
        return run_isolated_web_recovery_page(cfg, sessions, after_order_id=after,
            limit=limit, test_generate=claim_only)

    a, b = first['order_id'], second['order_id']
    if mode == 'external_origin':
        cfg.web_checkout_origin = 'https://example.com'
        with pytest.raises(ValueError, match='isolated test checkout'):
            run(0, 2)
        assert calls == []
    elif mode in ('infra', 'plain_error'):
        with pytest.raises(RuntimeError if mode == 'infra' else ValueError):
            run(0, 2)
        assert calls == []
    elif mode == 'executor_error':
        with pytest.raises(ValueError, match='Verified RUB test receipt required'):
            run(0, 2)
        assert calls == [b]
    else:
        if mode == 'startup_cursor':
            from fastapi import FastAPI
            from fastapi.testclient import TestClient
            from backend.app.services.web_recovery_pass import make_isolated_web_recovery_lifespan
            app = FastAPI(lifespan=make_isolated_web_recovery_lifespan(
                cfg, sessions, limit=1, scan_limit=2, test_generate=claim_only))
            with TestClient(app):
                assert app.state.isolated_web_recovery_page == RecoveryPage(b, 2, 1, 0, 1)
            with TestClient(app):
                assert app.state.isolated_web_recovery_page == RecoveryPage(a, 1, 0, 0, 1)
        elif mode == 'two_pages':
            assert run(0, 1) == RecoveryPage(a, 1, 0, 0, 1)
            assert run(a, 1) == RecoveryPage(b, 1, 1, 0, 0)
        else:
            assert run(0, 2) == RecoveryPage(b, 2, 1, 0, 1)
        assert run(b, 2) == RecoveryPage(b, 0, 0, 0, 0)
        assert run(0, 2) == RecoveryPage(a, 1, 0, 0, 1)
        assert calls == [b]
    with Session(engine) as db:
        bad = db.get(Order, a)
        good = db.get(Order, b)
        assert bad.meta['rub_production_v1'] == 'unstarted'
        assert bad.meta == meta
        assert bad.amount_rub == (0 if mode == 'zero_amount' else -1 if mode == 'negative_amount' else 350)
        assert good.meta['rub_production_v1'] == (
            'unstarted' if mode in ('external_origin', 'executor_error', 'infra', 'plain_error') else 'started')
        assert bad.status == good.status == 'paid'
        assert db.scalar(select(func.count()).select_from(Story)) == 0


@pytest.mark.parametrize('bad_value', [float('nan'), '\ud800', object()], ids=['nan', 'surrogate', 'non_json'])
def test_noncanonical_loaded_quote_rejected(bad_value):
    # PostgreSQL JSONB rejects some invalid JSON before storage. Exercise the
    # actual canonicalizer on an invalid loaded value without changing a DB.
    quote = 'a'*64
    row = SimpleNamespace(id=1, user_id=2, child_id=3, amount_rub=350,
        tariff='story', provider='link', meta={
            'money_v1': Money.from_rubles(350).to_metadata(),
            'web_checkout_v1': {}, 'questionnaire_v1': {'purpose': bad_value},
            'prepared_input_v1': quote,
        })
    db = SimpleNamespace(scalar=lambda query: row)
    with pytest.raises(InvalidTestPaymentEvidence, match='Prepared checkout integrity mismatch'):
        _prepared_quote(db, order_id=1, owner_id=2, account_id='12345', quote_digest=quote, lock=True)


def test_opt_in_startup_recovery(prepared, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.app.services.web_recovery_pass import make_isolated_web_recovery_lifespan

    engine, (first, second) = prepared
    with Session(engine) as db:
        db.get(User, first['owner_id']).external_id = 'web:startup-probe'
        db.commit()
    with Session(engine) as db:
        bind_test_invoice(db, **first)
    reads = _mock_invoice_readback(monkeypatch, first)
    _confirm_reserved(engine, first)
    assert len(reads) == 1

    def forbidden(*args, **kwargs):
        pytest.fail('Unexpected provider read during isolated startup')

    monkeypatch.setattr(yookassa_test_readback, 'read_verified_test_payment', forbidden)
    cfg = SimpleNamespace(web_checkout_origin='https://closed.example.invalid',
        web_session_issuer_token='1'*32, backend_internal_token='2'*32,
        web_yookassa_test_creation_enabled=True, web_yookassa_test_readback_enabled=True)
    calls = []

    def claim_only(db, payload):
        assert not db.in_transaction()
        order = db.get(Order, payload['order_id'])
        assert order.user_id == first['owner_id']
        assert order.child_id == payload['child_id']
        calls.append(order.id)
        mark_rub_production_started(db, order)
        db.commit()

    sessions = sessionmaker(bind=engine)
    with pytest.raises(ValueError, match='Invalid recovery page'):
        make_isolated_web_recovery_lifespan(cfg, sessions, limit=0, test_generate=claim_only)
    cfg.web_checkout_origin = 'https://example.com'
    with pytest.raises(ValueError, match='isolated test checkout'):
        make_isolated_web_recovery_lifespan(cfg, sessions, limit=2, test_generate=claim_only)
    cfg.web_checkout_origin = 'https://closed.example.invalid'

    def make_app():
        return FastAPI(lifespan=make_isolated_web_recovery_lifespan(
            cfg, sessions, limit=2, test_generate=claim_only))

    app = make_app()
    assert calls == []
    with TestClient(app):
        assert app.state.isolated_web_recovery_page == RecoveryPage(first['order_id'], 1, 1, 0, 0)
        assert calls == [first['order_id']]
    restarted = make_app()
    with TestClient(restarted):
        assert restarted.state.isolated_web_recovery_page == RecoveryPage(0, 0, 0, 0, 0)
    assert calls == [first['order_id']]
    with Session(engine) as db:
        order = db.get(Order, first['order_id'])
        assert order.status == 'paid'
        assert order.meta['rub_production_v1'] == 'started'
