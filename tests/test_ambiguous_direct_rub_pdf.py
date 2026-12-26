"""Direct RUB PDF recovery must not select one of several saved stories."""
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.app.models import Order, Story
from backend.app.services import story_service, yookassa_test_readback
from backend.app.services.payment_service import create_order
from backend.app.services.web_test_invoice import bind_test_invoice, mark_rub_production_started
from test_telegram_checkout import checkout_engine, checkout_postgres
from test_web_test_invoice import prepared, _mock_invoice_readback, _confirm_reserved


@pytest.mark.parametrize('other_status', ['ready', 'failed', 'pdf_pending'])
@pytest.mark.parametrize('wrong_child', [False, True])
@pytest.mark.parametrize('stage', ['existing', 'production_checkpoint'])
def test_direct_rub_recovery_rejects_multiple_saved_stories(
    prepared, monkeypatch, other_status, wrong_child, stage,
):
    engine, (first, second) = prepared
    with Session(engine) as db:
        child_id = db.get(Order, first['order_id']).child_id
        other_child_id = db.get(Order, second['order_id']).child_id
        order = create_order(db, 'synthetic-invoice-parent-1', 'web', child_id,
            'story', 350, 'link', story_mode='new', client_request_id='a'*32,
            questionnaire={'style': 'auto', 'image_style': 'watercolor', 'purpose': 'bedtime'})
        args = {**first, 'order_id': order.id, 'quote_digest': order.meta['prepared_input_v1']}
    with Session(engine) as db:
        bind_test_invoice(db, **args)
    reads = _mock_invoice_readback(monkeypatch, args)
    _confirm_reserved(engine, args)
    assert len(reads) == 1

    def forbidden(*args, **kwargs):
        pytest.fail('Ambiguous saved stories must not reach a provider or PDF assembly')

    monkeypatch.setattr(yookassa_test_readback, 'read_verified_test_payment', forbidden)
    monkeypatch.setattr(story_service, 'generate_story_payload', forbidden)
    monkeypatch.setattr(story_service, 'generate_images', forbidden)
    monkeypatch.setattr(story_service, '_finish_paid_pdf', forbidden)
    def insert_conflict(db):
        db.add_all([
            Story(child_id=child_id, order_id=args['order_id'], episode_number=1, status='pdf_pending'),
            Story(child_id=other_child_id if wrong_child else child_id,
                  order_id=args['order_id'], episode_number=2, status=other_status),
        ])
        db.flush()

    if stage == 'existing':
        with Session(engine) as db:
            mark_rub_production_started(db, db.get(Order, args['order_id']))
            insert_conflict(db)
            db.commit()
    else:
        original = story_service._checkpoint_paid_order
        checkpoints = []
        def checkpoint(db, *a, **kw):
            checkpoints.append(True)
            # Inject the already-saved conflict at the next durable boundary.
            # This tests the recheck, not real concurrent writers.
            if len(checkpoints) == 2:
                insert_conflict(db)
            return original(db, *a, **kw)
        monkeypatch.setattr(story_service, '_checkpoint_paid_order', checkpoint)

    payload = {'external_user_id': 'synthetic-invoice-parent-1', 'channel': 'web',
               'order_id': args['order_id'], 'child_id': child_id,
               'resume_pdf_only': stage == 'existing'}
    with Session(engine) as db, pytest.raises(ValueError, match='Ambiguous saved stories'):
        story_service.generate_story(db, payload)
    with Session(engine) as db:
        order = db.get(Order, args['order_id'])
        assert order.status == 'paid'
        assert order.meta['rub_production_v1'] == 'started'
        stories = db.scalars(select(Story).where(Story.order_id == order.id)
                             .order_by(Story.episode_number)).all()
        assert [(s.child_id, s.status) for s in stories] == [
            (child_id, 'pdf_pending'),
            (other_child_id if wrong_child else child_id, other_status),
        ]
