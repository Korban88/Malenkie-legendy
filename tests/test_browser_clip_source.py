"""Closed parent checkout records a bounded campaign code on the order only."""
import secrets

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.app.models import Order
from backend.app.services.payment_service import CLIP_SOURCE_CODES
from test_telegram_checkout import checkout_engine
from test_web_parent_invite import STATUS, _app, _browser, _issue, _sign_in

PREPARE = '/api/web/prepare'


def _request(client):
    profile = client.post('/api/web/first-profile', json={
        'name': 'Synthetic', 'age': 7, 'gender': 'neutral',
    })
    profile.raise_for_status()
    return {
        'child_id': profile.json()['child_id'], 'tariff': 'story', 'story_mode': 'new',
        'client_request_id': secrets.token_hex(16),
        'questionnaire': {'purpose': 'friendship', 'style': 'magic', 'image_style': 'watercolor'},
    }


@pytest.mark.parametrize('code', sorted(CLIP_SOURCE_CODES))
def test_prepared_order_keeps_one_source_across_retries(checkout_engine, code):
    with _browser(_app(checkout_engine)) as client:
        page = client.get('/?utm_content=' + code)
        assert page.status_code == 200
        assert page.headers['referrer-policy'] == 'no-referrer'
        assert client.post(STATUS, json={}).status_code == 401
        _sign_in(client, _issue(checkout_engine))
        body = _request(client)
        tagged = {**body, 'source_code': code}
        order = client.post(PREPARE, json=tagged)
        order.raise_for_status()
        assert code not in order.text
        assert client.post(PREPARE, json=tagged).json() == order.json()
        changed = next(other for other in CLIP_SOURCE_CODES if other != code)
        assert client.post(PREPARE, json={**body, 'source_code': changed}).status_code == 409
        assert client.post(PREPARE, json=body).status_code == 409
        readback = client.post(STATUS, json={'order_id': order.json()['order_id']})
        assert readback.json()['checkout_digest'] == order.json()['checkout_digest']
        assert code not in readback.text
    with Session(checkout_engine) as db:
        saved = db.scalars(select(Order)).one()
        assert saved.meta['attribution_v1'] == {'source_code': code}
        assert 'source_code' not in saved.meta['questionnaire_v1']


def test_prepare_rejects_freeform_or_nested_tracking(checkout_engine):
    with _browser(_app(checkout_engine)) as client:
        _sign_in(client, _issue(checkout_engine))
        body = _request(client)
        for value in ('clip_01a ', 'clip_04a', 'Synthetic', '', 1, ['clip_01a']):
            assert client.post(PREPARE, json={**body, 'source_code': value}).status_code == 422
        assert client.post(PREPARE, json={**body, 'utm_content': 'clip_01a'}).status_code == 422
        nested = {**body['questionnaire'], 'source_code': 'clip_01a'}
        assert client.post(PREPARE, json={**body, 'questionnaire': nested}).status_code == 422
    with Session(checkout_engine) as db:
        assert db.scalar(select(Order.id)) is None
