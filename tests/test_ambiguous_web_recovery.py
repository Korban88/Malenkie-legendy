import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.app.models import User, Child, Order, Story
from backend.app.services.web_recovery_candidates import find_ambiguous_started_web_orders as find
from test_telegram_checkout import checkout_engine, checkout_postgres


@pytest.mark.parametrize('fixture', ['checkout_engine', 'checkout_postgres'])
def test_ambiguous_started_web_reconciliation(request, fixture):
    engine = request.getfixturevalue(fixture)
    started = {'rub_production_v1': 'started'}
    with Session(engine) as db:
        db.add_all([User(id=1, channel='web', external_id='web:a'),
                    User(id=2, channel='web', external_id='web:b'),
                    User(id=3, channel='telegram', external_id='web:c')])
        db.flush()
        db.add_all([Child(id=i, user_id=i, name='Synthetic', age=6) for i in range(1, 4)])
        db.flush()

        def add(i, stories=(), **overrides):
            values = {**dict(id=i, user_id=1, child_id=1, provider='link', tariff='story',
                status='paid', amount_rub=35000, provider_payment_id=str(i), meta=started), **overrides}
            db.add(Order(**values))
            db.flush()
            for episode, (child, status) in enumerate(stories, 1):
                db.add(Story(order_id=i, child_id=child, episode_number=episode, status=status))

        add(1, [(1, 'ready'), (1, 'failed')])
        add(2, [(2, 'failed')])
        add(3, [(1, 'generating')])
        add(4, [(1, 'queued')])
        add(5, [(2, 'ready')], child_id=2)
        add(6, [(1, 'failed'), (1, 'failed')])
        add(7, [(1, 'failed')])
        add(8, [(1, 'ready')])
        add(9)
        add(10, [(1, 'pdf_pending')])
        add(11, [(1, 'pdf_retry')])
        add(12, [(1, 'generating')], status='refunded')
        add(13, [(1, 'generating')], meta={'rub_production_v1': 'unstarted'})
        add(14, [(3, 'generating')], user_id=3, child_id=3)
        add(15, [(1, 'generating')], provider='telegram_stars')
        add(16, [(1, 'generating')], tariff='other')
        add(17, [(2, 'ready'), (2, 'generating')], user_id=2, child_id=2)
        add(18, child_id=2)
        db.commit()

    def snapshot(db):
        return (list(db.execute(select(Order.id, Order.status, Order.meta).order_by(Order.id))),
                list(db.execute(select(Story.id, Story.child_id, Story.status).order_by(Story.id))))

    with Session(engine) as db:
        before = snapshot(db)
    for _ in range(2):
        with Session(engine) as db:
            assert find(db, after_order_id=0, limit=3) == [1, 2, 3]
            assert not db.in_transaction()
            assert find(db, after_order_id=3, limit=3) == [4, 5, 6]
            assert find(db, after_order_id=6, limit=3) == [17, 18]
            assert find(db, after_order_id=18, limit=3) == []
            assert find(db, after_order_id=0, limit=100) == [1, 2, 3, 4, 5, 6, 17, 18]
            assert not db.in_transaction()
    with Session(engine) as db:
        assert snapshot(db) == before
        with pytest.raises(ValueError, match='fresh session'):
            find(db, after_order_id=0, limit=1)
        assert db.in_transaction()


@pytest.mark.parametrize('after,limit', [(True,1), (-1,1), (0,True), (0,0), (0,101), (0,1.5)])
def test_bad_ambiguous_reconciliation_page(checkout_engine, after, limit):
    with Session(checkout_engine) as db:
        with pytest.raises(ValueError, match='Invalid reconciliation page'):
            find(db, after_order_id=after, limit=limit)
        assert not db.in_transaction()
