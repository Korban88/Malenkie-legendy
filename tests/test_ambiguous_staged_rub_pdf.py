"""Ambiguous RUB orders must not reach background PDF assembly."""
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from backend.app.models import Order, Story
from backend.app.services import story_service, yookassa_test_readback
from backend.app.services.web_test_invoice import bind_test_invoice, mark_rub_production_started
from test_telegram_checkout import checkout_engine, checkout_postgres
from test_web_test_invoice import prepared, OTHER_PAYMENT, _mock_invoice_readback, _confirm_reserved


@pytest.mark.parametrize('other_status', ['ready', 'failed', 'pdf_pending'])
@pytest.mark.parametrize('wrong_child', [False, True])
def test_ambiguous_staged_rub_order_does_not_block_valid_order(prepared, monkeypatch, other_status, wrong_child):
    engine, (first, second) = prepared
    second = {**second, 'payment_id': OTHER_PAYMENT}
    for args in (first, second):
        with Session(engine) as db:
            bind_test_invoice(db, **args)
        reads = _mock_invoice_readback(monkeypatch, args)
        _confirm_reserved(engine, args)
        assert len(reads) == 1
        with Session(engine) as db:
            mark_rub_production_started(db, db.get(Order, args['order_id']))
            db.commit()

    def forbidden(*args, **kwargs):
        pytest.fail('No provider call during staged PDF recovery')

    monkeypatch.setattr(yookassa_test_readback, 'read_verified_test_payment', forbidden)
    monkeypatch.setattr(story_service, 'generate_story_payload', forbidden)
    monkeypatch.setattr(story_service, 'generate_images', forbidden)
    with Session(engine) as db:
        bad, good = (db.get(Order, args['order_id']) for args in (first, second))
        t = datetime(2026, 1, 1)
        stories = [
            Story(child_id=bad.child_id, order_id=bad.id, episode_number=1,
                  status='pdf_pending', updated_at=t),
            Story(child_id=good.child_id if wrong_child else bad.child_id, order_id=bad.id,
                  episode_number=2, status=other_status, updated_at=t + timedelta(seconds=1)),
            Story(child_id=good.child_id, order_id=good.id, episode_number=1,
                  status='pdf_pending', updated_at=t + timedelta(seconds=2)),
        ]
        db.add_all(stories)
        db.flush()
        ids = [row.id for row in stories]
        before = dict(bad.meta)
        db.commit()

    calls = []

    def finish(db, story, questionnaire, *, background=False):
        assert background
        calls.append(story.id)
        story.status = 'ready'
        db.commit()

    monkeypatch.setattr(story_service, '_finish_paid_pdf', finish)
    sessions = sessionmaker(bind=engine)
    assert story_service.recover_next_paid_pdf(sessions, allow_web=True) is True
    assert story_service.recover_next_paid_pdf(sessions, allow_web=True) is False
    assert calls == [ids[2]]
    with Session(engine) as db:
        assert [db.get(Story, i).status for i in ids] == ['pdf_pending', other_status, 'ready']
        assert db.get(Order, first['order_id']).meta == before
        assert db.get(Order, first['order_id']).status == 'paid'
