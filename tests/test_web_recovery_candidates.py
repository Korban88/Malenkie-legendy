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
