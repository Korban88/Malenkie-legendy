"""Read-only recovery discovery against isolated product ORM schemas."""
import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.app.models import User, Child, Order, Story
from backend.app.services.web_recovery_candidates import find_unstarted_web_candidates as find
from test_telegram_checkout import checkout_engine, checkout_postgres


@pytest.mark.parametrize('fixture', ['checkout_engine', 'checkout_postgres'])
def test_unstarted_web_recovery_discovery(request, fixture):
    engine = request.getfixturevalue(fixture)
    meta = {'rub_production_v1': 'unstarted',
            'yookassa_test_invoice_v1': {'test': 1},
            'yookassa_test_receipt_v1': {'test': 1}}
    with Session(engine) as db:
        db.add_all([User(id=1, channel='web', external_id='web:a'),
                    User(id=2, channel='web', external_id='web:b'),
                    User(id=3, channel='telegram', external_id='web:c'),
                    User(id=4, channel='web', external_id='not-web')])
        db.flush()
        db.add_all([Child(id=i, user_id=i, name='Synthetic', age=6) for i in range(1, 5)])
        db.flush()

        def add(i, **overrides):
            db.add(Order(**{**dict(id=i, user_id=1, child_id=1, provider='link',
                tariff='story', status='paid', amount_rub=35000,
                provider_payment_id=str(i), meta=meta), **overrides}))

        add(1)
        add(2, meta={**meta, 'rub_production_v1': 'started'})
        add(3, status='created')
        add(4, provider='telegram_stars')
        add(5, child_id=2)
        add(6, user_id=3, child_id=3)
        add(7, user_id=4, child_id=4)
        add(8, tariff='other')
        add(9, provider_payment_id='')
        add(10, provider_payment_id=None)
        add(11, meta={**meta, 'yookassa_test_full_refund_v1': {'test': 1}})
        add(12, meta={'rub_production_v1': 'unstarted'})
        add(13)
        add(14, user_id=2, child_id=2)
        add(15, meta={**meta, 'yookassa_test_receipt_v1': {'corrupt': 1}})
        db.flush()
        db.add(Story(order_id=13, child_id=1, episode_number=1))
        db.commit()

    with Session(engine) as db:
        assert find(db, after_order_id=0, limit=1) == [(1, 1)]
        assert not db.in_transaction()
        assert find(db, after_order_id=1, limit=1) == [(14, 2)]
        # Discovery is not receipt validation; the existing dispatcher
        # must reject malformed evidence before invoking any generator.
        assert find(db, after_order_id=14, limit=1) == [(15, 1)]
        assert find(db, after_order_id=15, limit=1) == []
        assert find(db, after_order_id=0, limit=100) == [(1, 1), (14, 2), (15, 1)]
        assert not db.in_transaction()
    with Session(engine) as db:
        assert db.get(Order, 1).meta == meta
        assert db.get(Order, 1).status == 'paid'
        assert db.scalar(select(func.count()).select_from(Order)) == 15
        assert db.scalar(select(func.count()).select_from(Story)) == 1
        with pytest.raises(ValueError, match='fresh session'):
            find(db, after_order_id=0, limit=1)
        assert db.in_transaction()


@pytest.mark.parametrize('after,limit', [(True,1), (-1,1), (0,True), (0,0), (0,101), (0,1.5)])
def test_bad_recovery_page(checkout_engine, after, limit):
    with Session(checkout_engine) as db:
        with pytest.raises(ValueError, match='Invalid recovery page'):
            find(db, after_order_id=after, limit=limit)
        assert not db.in_transaction()


# Use the actual durable invoice confirmation and atomic claim. The executor
# only commits the claim: it cannot contact any text, image or payment provider.
from test_web_test_invoice import prepared


@pytest.mark.parametrize('change', ['none', 'refund', 'started', 'corrupt'])
def test_discovery_rechecks_receipt_and_claim(prepared, monkeypatch, change):
    from types import SimpleNamespace
    from sqlalchemy.orm import sessionmaker
    from backend.app.routers.web_parent_session import recover_isolated_web_order
    from backend.app.services import yookassa_test_readback
    from backend.app.services.web_test_invoice import (
        bind_test_invoice, mark_rub_production_started,
    )
    from test_web_test_invoice import (
        OTHER_PAYMENT, _mock_invoice_readback, _confirm_reserved,
    )

    engine, (first, second) = prepared
    second = {**second, 'payment_id': OTHER_PAYMENT}
    assert first['order_id'] < second['order_id']
    with Session(engine) as db:
        for i, args in enumerate((first, second)):
            db.get(User, args['owner_id']).external_id = f'web:recovery-probe-{i}'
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
    sessions = sessionmaker(bind=engine)
    cfg = SimpleNamespace(web_checkout_origin='https://closed.example.invalid',
        web_session_issuer_token='1'*32, backend_internal_token='2'*32,
        web_yookassa_test_creation_enabled=True, web_yookassa_test_readback_enabled=True)
    calls = []

    def claim_only(db, payload):
        assert not db.in_transaction()
        order = db.get(Order, payload['order_id'])
        assert order.child_id == payload['child_id']
        assert order.user_id == second['owner_id']
        mark_rub_production_started(db, order)
        db.commit()
        calls.append(payload['order_id'])

    def dispatch(pair):
        return recover_isolated_web_order(cfg, sessions, order_id=pair[0],
            owner_id=pair[1], test_generate=claim_only)

    with Session(engine) as db:
        bad = db.get(Order, first['order_id'])
        bad.meta = {**bad.meta, 'yookassa_test_receipt_v1': {'corrupt': True}}
        db.commit()
    with sessions() as db:
        page = find(db, after_order_id=0, limit=1)
    assert page == [(first['order_id'], first['owner_id'])]
    with pytest.raises(ValueError, match='Verified RUB test receipt required'):
        dispatch(page[0])
    assert calls == []

    # Advance past rejected evidence, rather than starving the next candidate.
    with sessions() as db:
        next_page = find(db, after_order_id=page[0][0], limit=1)
    assert next_page == [(second['order_id'], second['owner_id'])]
    with Session(engine) as db:
        order = db.get(Order, second['order_id'])
        receipt_before = dict(order.meta['yookassa_test_receipt_v1'])
        if change == 'refund':
            order.status = 'refunded'
        elif change == 'started':
            order.meta = {**order.meta, 'rub_production_v1': 'started'}
        elif change == 'corrupt':
            order.meta = {**order.meta, 'yookassa_test_receipt_v1': {'corrupt': True}}
        db.commit()
    if change == 'corrupt':
        with pytest.raises(ValueError, match='Verified RUB test receipt required'):
            dispatch(next_page[0])
    else:
        assert dispatch(next_page[0]) is (change == 'none')
    if change == 'none':
        assert not dispatch(next_page[0])
    assert calls == ([second['order_id']] if change == 'none' else [])
    with Session(engine) as db:
        bad = db.get(Order, first['order_id'])
        order = db.get(Order, second['order_id'])
        assert bad.meta['rub_production_v1'] == 'unstarted'
        assert bad.meta['yookassa_test_receipt_v1'] == {'corrupt': True}
        assert order.status == ('refunded' if change == 'refund' else 'paid')
        assert order.meta['rub_production_v1'] == (
            'started' if change in ('started', 'none') else 'unstarted')
        assert order.meta['yookassa_test_receipt_v1'] == (
            {'corrupt': True} if change == 'corrupt' else receipt_before)
        assert db.scalar(select(func.count()).select_from(Story)) == 0


from backend.app.services.web_recovery_candidates import find_unstaged_started_web_orders as reconcile


@pytest.mark.parametrize('fixture', ['checkout_engine', 'checkout_postgres'])
def test_unstaged_started_web_reconciliation(request, fixture):
    engine = request.getfixturevalue(fixture)
    started = {'rub_production_v1': 'started'}
    with Session(engine) as db:
        db.add_all([User(id=1, channel='web', external_id='web:a'),
                    User(id=2, channel='web', external_id='web:b'),
                    User(id=3, channel='telegram', external_id='web:c'),
                    User(id=4, channel='web', external_id='not-web')])
        db.flush()
        db.add_all([Child(id=i, user_id=i, name='Synthetic', age=6) for i in range(1, 5)])
        db.flush()

        def add(i, **overrides):
            db.add(Order(**{**dict(id=i, user_id=1, child_id=1, provider='link',
                tariff='story', status='paid', amount_rub=35000,
                provider_payment_id=str(i), meta=started), **overrides}))

        # Incomplete and contradictory evidence must remain visible for
        # investigation; neither is authorization to regenerate or refund.
        add(1, provider_payment_id=None)
        add(2, meta={**started, 'yookassa_test_full_refund_v1': {'test': 1}})
        add(3, status='refunded')
        add(4, meta={'rub_production_v1': 'unstarted'})
        add(5)
        add(6, child_id=2)
        add(7, user_id=3, child_id=3)
        add(8, user_id=4, child_id=4)
        add(9, provider='telegram_stars')
        add(10, tariff='other')
        add(11, user_id=2, child_id=2)
        add(12, status='created')
        add(13, meta={})
        db.flush()
        db.add(Story(order_id=5, child_id=1, episode_number=1))
        db.commit()

    def snapshot(db):
        return [(o.id, o.status, o.meta, o.provider_payment_id)
                for o in db.scalars(select(Order).order_by(Order.id))]

    with Session(engine) as db:
        before = snapshot(db)
    with Session(engine) as db:
        assert reconcile(db, after_order_id=0, limit=1) == [1]
        assert not db.in_transaction()
        assert reconcile(db, after_order_id=1, limit=1) == [2]
        assert reconcile(db, after_order_id=2, limit=100) == [11]
        assert reconcile(db, after_order_id=11, limit=100) == []
        assert reconcile(db, after_order_id=0, limit=100) == [1, 2, 11]
        assert not db.in_transaction()
    with Session(engine) as db:
        assert snapshot(db) == before
        assert db.scalar(select(func.count()).select_from(Story)) == 1
        with pytest.raises(ValueError, match='fresh session'):
            reconcile(db, after_order_id=0, limit=1)
        assert db.in_transaction()


@pytest.mark.parametrize('after,limit', [(True,1), (-1,1), (0,True), (0,0), (0,101), (0,1.5)])
def test_bad_reconciliation_page(checkout_engine, after, limit):
    with Session(checkout_engine) as db:
        with pytest.raises(ValueError, match='Invalid reconciliation page'):
            reconcile(db, after_order_id=after, limit=limit)
        assert not db.in_transaction()


from backend.app.services.web_recovery_candidates import find_failed_started_web_orders as failed


@pytest.mark.parametrize('fixture', ['checkout_engine', 'checkout_postgres'])
def test_failed_started_web_reconciliation(request, fixture):
    engine = request.getfixturevalue(fixture)
    started = {'rub_production_v1': 'started'}
    with Session(engine) as db:
        db.add_all([User(id=1, channel='web', external_id='web:a'),
                    User(id=2, channel='web', external_id='web:b'),
                    User(id=3, channel='telegram', external_id='web:c')])
        db.flush()
        db.add_all([Child(id=i, user_id=i, name='Synthetic', age=6) for i in range(1, 4)])
        db.flush()

        def add(i, story='failed', story_child=None, **overrides):
            values = {**dict(id=i, user_id=1, child_id=1, provider='link',
                tariff='story', status='paid', amount_rub=35000,
                provider_payment_id=str(i), meta=started), **overrides}
            db.add(Order(**values))
            db.flush()
            if story is not None:
                db.add(Story(order_id=i, child_id=values['child_id'] if story_child is None
                    else story_child, episode_number=1, status=story))

        add(1, provider_payment_id=None)
        add(2, meta={**started, 'yookassa_test_full_refund_v1': {'corrupt': True}})
        add(3, story=None)
        add(4, story='ready')
        add(5, story='pdf_pending')
        add(6, story='generating')
        add(7, status='refunded')
        add(8, meta={'rub_production_v1': 'unstarted'})
        add(9, child_id=2)
        add(10, story_child=2)
        add(11, user_id=3, child_id=3)
        add(12, user_id=2, child_id=2,
            meta={**started, 'rub_production_attempt_v1': {'attempt_id': 'synthetic'}})
        add(13, provider='telegram_stars')
        add(14, tariff='other')
        db.commit()

    def snapshot(db):
        orders = list(db.execute(select(Order.id, Order.status, Order.meta,
            Order.provider_payment_id).order_by(Order.id)))
        stories = list(db.execute(select(Story.id, Story.order_id, Story.child_id,
            Story.status).order_by(Story.id)))
        return orders, stories

    with Session(engine) as db:
        before = snapshot(db)
    for _ in range(2):
        with Session(engine) as db:
            assert failed(db, after_order_id=0, limit=1) == [1]
            assert not db.in_transaction()
            assert failed(db, after_order_id=1, limit=1) == [2]
            assert failed(db, after_order_id=2, limit=100) == [12]
            assert failed(db, after_order_id=12, limit=100) == []
            assert failed(db, after_order_id=0, limit=100) == [1, 2, 12]
            assert reconcile(db, after_order_id=0, limit=100) == [3]
    with Session(engine) as db:
        assert snapshot(db) == before
        with pytest.raises(ValueError, match='fresh session'):
            failed(db, after_order_id=0, limit=1)
        assert db.in_transaction()


@pytest.mark.parametrize('after,limit', [(True,1), (-1,1), (0,True), (0,0), (0,101), (0,1.5)])
def test_bad_failed_reconciliation_page(checkout_engine, after, limit):
    with Session(checkout_engine) as db:
        with pytest.raises(ValueError, match='Invalid reconciliation page'):
            failed(db, after_order_id=after, limit=limit)
        assert not db.in_transaction()
