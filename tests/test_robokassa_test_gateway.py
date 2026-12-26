"""Local protocol tests. No provider account, card, real NPD receipt or refund."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal
import hashlib
import json
from threading import Barrier
from urllib.parse import unquote

import pytest
from sqlalchemy import create_engine

from backend.app.money import Money
from backend.app.services.robokassa_test_gateway import RobokassaSandbox, invoices


QUOTE = dict(order_id=87, amount=Money('RUB', 35009), quote_digest='b' * 64)
REFUND_ID = '10000000-0000-4000-8000-000000000087'
CREATED = dict(success=True, message=None, requestId=REFUND_ID)


@pytest.fixture
def shop(tmp_path):
    engine = create_engine('sqlite:///' + (tmp_path / 'isolated.db').as_posix())
    invoices.create(engine)
    try:
        yield RobokassaSandbox(engine, 'story-demo', 'synthetic-first', 'synthetic-second')
    finally:
        engine.dispose()


def notice(form, password='synthetic-second', **overrides):
    fields = {k: form[k] for k in ('InvId', 'OutSum', 'Shp_ref')}
    fields.update(overrides)
    payload = f"{fields['OutSum']}:{fields['InvId']}:{password}:Shp_ref={fields['Shp_ref']}"
    fields['SignatureValue'] = hashlib.sha256(payload.encode()).hexdigest()
    return list(fields.items())


def test_post_fields_are_test_only_and_contain_one_anonymous_book(shop):
    form = shop.prepare(**QUOTE)
    assert form['IsTest'] == '1' and form['MerchantLogin'] == 'story-demo'
    assert form['OutSum'] == '350.09' and form['InvId'] == '87'
    assert form['Receipt'].startswith('%7B')
    receipt = json.loads(unquote(form['Receipt']), parse_float=Decimal)
    assert receipt == {'items': [{'name': 'Персональная электронная сказка в формате PDF',
                                  'quantity': 1, 'sum': Decimal('350.09'), 'tax': 'none'}]}
    signed = f"story-demo:350.09:87:{form['Receipt']}:synthetic-first:Shp_ref={form['Shp_ref']}"
    assert form['SignatureValue'] == hashlib.sha256(signed.encode()).hexdigest().upper()
    assert QUOTE['quote_digest'] not in str(form)
    assert 'synthetic-' not in repr(shop) + str(form)
    assert shop.npd_action(87) is None and form == shop.prepare(**QUOTE)


@pytest.mark.parametrize('changes', [
    dict(order_id=True), dict(order_id=2**63), dict(order_id=0),
    dict(quote_digest='wrong'), dict(amount=Money('XTR', 35009)), dict(amount=350.09),
    dict(amount=Money('RUB', 35000)), dict(quote_digest='a' * 64),
])
def test_invalid_or_changed_binding_cannot_reissue(shop, changes):
    original = shop.prepare(**QUOTE)
    with pytest.raises(ValueError):
        shop.prepare(**{**QUOTE, **changes})
    assert shop.prepare(**QUOTE) == original


def test_only_correct_signed_result_for_same_shop_and_quote_counts(shop):
    form = shop.prepare(**QUOTE)
    actual = notice(form)
    for invalid in [
        list(form.items()), notice(form, password='synthetic-first'),
        notice(form, InvId='88'), notice(form, OutSum='350.090001'),
        notice(form, OutSum='350.10'), notice(form, Shp_ref='d' * 64),
        actual + [('Shp_extra', '1')], actual + [('OutSum', '350.09')],
        actual + [('IsTest', '0')], actual + [('SignatureValue', 'bad')],
        actual + [('invid', '88')], notice(form, OutSum='99999999999999999.99'),
    ]:
        with pytest.raises(ValueError):
            shop.result_url(invalid)
    with pytest.raises(ValueError):
        replace(shop, merchant='different-shop').result_url(actual)
    assert shop.npd_action(87) is None
    with pytest.raises(ValueError):
        shop.bind_simulated_refund(87, CREATED)


def test_concurrent_notification_and_restart_only_confirm_once(shop):
    form = shop.prepare(**QUOTE)
    barrier = Barrier(2)

    def confirm(total):
        barrier.wait(timeout=10)
        return shop.result_url(notice(form, OutSum=total))

    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(confirm, ('350.09', '350.090000')))
    assert [event.acknowledgement for event in results] == ['OK87', 'OK87']
    assert sum(event.first_confirmation for event in results) == 1
    shop.engine.dispose()
    assert not shop.result_url(notice(form)).first_confirmation
    assert shop.npd_action(87) == 'verify_receipt_registration'
    with pytest.raises(ValueError):
        shop.prepare(**QUOTE)


def refund_state(request_id, label='finished', amount='350.090000'):
    assert request_id == REFUND_ID
    return f'{{"requestId":"{request_id}","label":"{label}","amount":{amount}}}'


def test_only_full_finished_refund_requires_receipt_cancellation_review(shop):
    fields = notice(shop.prepare(**QUOTE))
    shop.result_url(fields)
    with pytest.raises(ValueError):
        shop.bind_simulated_refund(87, dict(CREATED, success=False))
    shop.bind_simulated_refund(87, CREATED)
    shop.bind_simulated_refund(87, CREATED)
    assert shop.npd_action(87) == 'verify_receipt_registration'
    assert shop.reconcile_simulated_refund(
        87, read_state=lambda rid: refund_state(rid, 'processing')) == 'refund_pending'
    assert shop.reconcile_simulated_refund(87, read_state=refund_state) == 'refunded'
    assert not shop.result_url(fields).first_confirmation
    assert shop.reconcile_simulated_refund(87, read_state=None) == 'refunded'
    assert shop.npd_action(87) == 'verify_receipt_cancellation'


def test_request_identity_cannot_move_between_invoices_or_be_replaced(shop):
    for order_id in (87, 88):
        shop.result_url(notice(shop.prepare(**dict(QUOTE, order_id=order_id))))
    shop.bind_simulated_refund(87, CREATED)
    with pytest.raises(ValueError):
        shop.bind_simulated_refund(88, CREATED)
    with pytest.raises(ValueError):
        shop.bind_simulated_refund(87, dict(CREATED, requestId=REFUND_ID[:-1] + '8'))
    with pytest.raises(ValueError):
        shop.reconcile_simulated_refund(88, read_state=refund_state)
    assert shop.reconcile_simulated_refund(
        87, read_state=lambda rid: refund_state(rid, 'canceled')) == 'refund_canceled'
    assert shop.npd_action(87) == 'verify_receipt_registration'


@pytest.mark.parametrize('body', [
    '{}', refund_state(REFUND_ID, label='succeeded'),
    refund_state(REFUND_ID, amount='350.08'), refund_state(REFUND_ID, amount='true'),
    refund_state(REFUND_ID, amount='350.0900000000000001'),
    refund_state(REFUND_ID).replace(REFUND_ID, REFUND_ID[:-1] + '8'),
    refund_state(REFUND_ID).replace('{', '{"label":"processing",'),
    refund_state(REFUND_ID).replace('{', '{"message":"error",'),
])
def test_unknown_mismatched_or_partial_refund_stays_pending(shop, body):
    shop.result_url(notice(shop.prepare(**QUOTE)))
    shop.bind_simulated_refund(87, CREATED)
    with pytest.raises(ValueError):
        shop.reconcile_simulated_refund(87, read_state=lambda _: body)
    assert shop.npd_action(87) == 'verify_receipt_registration'
