"""Exercise exact paid story selection using fictional households and local doubles."""

from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.app.book_release import PersonalizedTextUnavailable
from backend.app.models import Child, Order, Story
from backend.app.schemas import StoryGenerateRequest
from backend.app.services import story_lineage, story_service, telegram_library
from backend.app.services.telegram_checkout import (
    accept_telegram_receipt, check_telegram_invoice, create_telegram_invoice,
)
from backend.app.telegram_checkout_schemas import TelegramInvoiceCreate
from test_telegram_checkout import checkout_engine, checkout_postgres


@pytest.fixture
def manuscripts(monkeypatch):
    calls = []

    def write(inputs):
        calls.append(deepcopy(inputs))
        number = str(len(calls))
        return {'title': 'Book ' + number, 'story_text': 'A complete ending ' + number,
                'next_hook': 'Whose key is number ' + number + '?', 'recap': ['Action ' + number],
                'memory': {'friend': 'Owl ' + number, 'char_desc': 'Red scarf ' + number}}

    monkeypatch.setattr(story_service, 'generate_story_payload', write)
    monkeypatch.setattr(story_service, 'generate_images', lambda **kw: (['local'] * 5, None))
    monkeypatch.setattr(story_service, 'require_complete_images', lambda urls: None)
    monkeypatch.setattr(story_service, 'generate_pdf', lambda **kw: '/files/pdfs/synthetic.pdf')
    for module in (story_service, story_lineage, telegram_library):
        monkeypatch.setattr(module, 'require_complete_pdf', lambda url: '1' * 64)
    return calls


FIRST = {'external_user_id': 'fictional-a', 'story_mode': 'new', 'child_name': 'Nina', 'age': 7,
         'gender': 'girl', 'style': 'adventure', 'image_style': 'ink', 'purpose': 'friendship',
         'parent_note': 'A fictional stage performance', 'favorite_animal': 'owl',
         'favorite_color': 'amber', 'hobby': 'singing', 'favorite_place': 'theatre'}


def pay(db, request):
    invoice = create_telegram_invoice(db, request)
    check = {'external_user_id': request['external_user_id'], 'currency': 'XTR',
             'total_amount': invoice['total_amount'], 'invoice_payload': invoice['invoice_payload']}
    assert check_telegram_invoice(db, check)['ok']
    receipt = {**check, 'telegram_payment_charge_id': 'fake-' + str(invoice['order_id'])}
    return accept_telegram_receipt(db, receipt), receipt


def publish(db, request):
    receipt, _ = pay(db, request)
    book = story_service.generate_story(db, receipt['generation_payload'])
    return book, db.get(Order, book.order_id).meta['series_v1']


def test_new_and_exact_continuation_survive_branching_and_replay(checkout_engine, manuscripts):
    with Session(checkout_engine) as db:
        first, root = publish(db, FIRST)
        assert (root['mode'], root['parent_story_id'], root['root_order_id']) == ('new', None, first.order_id)
        selected = {'external_user_id': FIRST['external_user_id'], 'story_mode': 'continue',
                    'source_story_id': first.id, 'client_request_id': 'c' * 32}
        receipt, paid_event = pay(db, selected)
        other, other_root = publish(db, {**FIRST, 'child_id': first.child_id, 'favorite_animal': 'fox'})
        assert first.child_id == other.child_id and first.episode_number == other.episode_number == 1
        assert root['root_order_id'] != other_root['root_order_id']
        assert [(c['story_mode'], c['previous_story'], c['previous_memory'], c['previous_recap'])
                for c in manuscripts] == [('new', None, {}, []), ('new', None, {}, [])]
        with pytest.raises(ValueError, match='cannot change'):
            create_telegram_invoice(db, {**selected, 'source_story_id': other.id})
        assert create_telegram_invoice(db, selected)['order_id'] == receipt['order_id']
        with pytest.raises(ValueError, match='cannot change'):
            story_service.generate_story(db, {**receipt['generation_payload'], 'source_story_id': other.id})
        sequel = story_service.generate_story(db, receipt['generation_payload'])
        canon = {'title': first.title, 'story_text': first.story_text, 'next_hook': first.next_hook}
        assert manuscripts[-1]['previous_story'] == canon
        assert manuscripts[-1]['previous_recap'] == first.recap and manuscripts[-1]['previous_memory'] == first.memory
        assert manuscripts[-1]['favorite_animal'] == 'owl' and manuscripts[-1]['purpose'] == 'friendship'
        assert manuscripts[-1]['require_personalized_text'] is True
        assert sequel.episode_number == 2
        bound = db.get(Order, sequel.order_id).meta['series_v1']
        assert (bound['parent_story_id'], bound['root_order_id']) == (first.id, root['root_order_id'])
        branch, branch_ref = publish(db, {**selected, 'client_request_id': 'd' * 32, 'purpose': 'calm'})
        assert branch.id != sequel.id and branch.episode_number == 2 and bound == branch_ref
        assert manuscripts[-1]['purpose'] == 'calm' and manuscripts[-1]['previous_story'] == canon
        third, third_ref = publish(db, {**selected, 'client_request_id': 'e' * 32, 'source_story_id': sequel.id})
        assert third.episode_number == 3 and third_ref['parent_story_id'] == sequel.id
        assert manuscripts[-1]['previous_story']['next_hook'] == sequel.next_hook != branch.next_hook
        expected = sequel.id
        count = len(manuscripts)
    with Session(checkout_engine) as db:
        replay = accept_telegram_receipt(db, paid_event)
        assert replay['ready_story_id'] == expected and replay['replayed']
        assert story_service.generate_story(db, replay['generation_payload']).id == expected
        assert len(manuscripts) == count


def test_books_belong_to_one_family_and_one_child(checkout_engine, manuscripts):
    with Session(checkout_engine) as db:
        one, _ = publish(db, {**FIRST, 'photo_enabled': True, 'photo_consent': True,
                              'photo_file_id': 'fictional-photo-reference'})
        twin, _ = publish(db, FIRST)
        foreign, _ = publish(db, {**FIRST, 'external_user_id': 'fictional-b'})
        assert len({one.child_id, twin.child_id, foreign.child_id}) == 3
        chooser = {'external_user_id': FIRST['external_user_id'], 'story_mode': 'continue', 'source_story_id': one.id}
        for wrong in ({'child_id': twin.child_id}, {'child_id': foreign.child_id}, {'source_story_id': foreign.id},
                      {'source_story_id': foreign.id, 'child_id': one.child_id}, {'child_name': 'Other'}):
            with pytest.raises(ValueError):
                create_telegram_invoice(db, {**chooser, **wrong})
        with pytest.raises(ValueError, match='Select a child'):
            create_telegram_invoice(db, {k: v for k, v in FIRST.items() if k != 'story_mode'})
        assert telegram_library.find_profile(db, FIRST['external_user_id'], foreign.id) is None
        page = telegram_library.list_books(db, FIRST['external_user_id'], None, include_profile=True)
        assert {(row['story_id'], row['child_id']) for row in page['books']} == {
            (one.id, one.child_id), (twin.id, twin.child_id)}
        profile = telegram_library.find_profile(db, FIRST['external_user_id'], one.id)
        assert (profile['title'], profile['episode_number'], profile['can_continue']) == (one.title, 1, True)
        assert all(not key.startswith('photo') for key in profile)
        receipt, _ = pay(db, chooser)
        assert not receipt['generation_payload']['photo_enabled'] and receipt['photo_file_id'] is None
        assert db.scalar(select(func.count()).select_from(Child)) == 3


def test_legacy_without_series_uses_exact_existing_book_and_missing_text_blocks_only_sequel(checkout_engine, manuscripts):
    with Session(checkout_engine) as db:
        book, _ = publish(db, FIRST)
        old = db.get(Order, book.order_id)
        old.meta = {k: v for k, v in old.meta.items() if k not in ('series_v1', 'questionnaire_v1')}
        book.episode_number = 5
        book.next_hook, book.memory, book.recap = None, {}, []
        db.commit()
        legacy_client = {'external_user_id': FIRST['external_user_id'], 'child_id': book.child_id}
        before = telegram_library.find_profile(db, FIRST['external_user_id'], book.id)
        assert before['purpose'] is None and before['image_style'] is None
        selected = {**legacy_client, 'story_mode': 'continue', 'source_story_id': book.id}
        for missing in ({}, {'purpose': 'friendship'}, {'image_style': 'ink'}):
            with pytest.raises(ValueError, match='Choose a purpose'):
                create_telegram_invoice(db, {**selected, **missing})
        confirmed = create_telegram_invoice(db, {**selected, 'purpose': 'friendship', 'image_style': 'ink'})
        original_inputs = db.get(Order, confirmed['order_id']).meta['questionnaire_v1']
        assert original_inputs['purpose'] == 'friendship' and original_inputs['image_style'] == 'ink'
        continuation, lineage = publish(db, legacy_client)
        assert continuation.episode_number == 6 and lineage['root_order_id'] == old.id
        assert manuscripts[-1]['previous_story']['story_text'] == book.story_text
        assert manuscripts[-1]['previous_story']['next_hook'] == ''
        independent, _ = publish(db, {**legacy_client, 'story_mode': 'new'})
        with pytest.raises(ValueError, match='Choose a specific book'):
            create_telegram_invoice(db, legacy_client)
        book.story_text = None
        db.commit()
        original = telegram_library.find_profile(db, FIRST['external_user_id'], book.id)
        assert original['can_continue'] is False and original['parent_note'] is None
        assert telegram_library.find_book(db, FIRST['external_user_id'], book.id)
        with pytest.raises(ValueError, match='Source book'):
            create_telegram_invoice(db, {**legacy_client, 'story_mode': 'continue', 'source_story_id': book.id})
        assert independent.episode_number == 1


def test_paid_source_digest_and_text_failure_hold_receipt_for_reconciliation(checkout_engine, manuscripts, monkeypatch):
    with Session(checkout_engine) as db:
        first, _ = publish(db, FIRST)
        continuation = {'external_user_id': FIRST['external_user_id'], 'story_mode': 'continue',
                        'source_story_id': first.id}
        receipt, event = pay(db, continuation)
        original = first.next_hook
        first.next_hook = 'Some other question'
        db.commit()
        with pytest.raises(ValueError, match='source for this order has changed'):
            story_service.generate_story(db, receipt['generation_payload'])
        assert len(manuscripts) == 1
        first.next_hook = original
        db.commit()
        def unavailable(inputs):
            raise PersonalizedTextUnavailable('Retry the saved manuscript')
        with monkeypatch.context() as transient:
            transient.setattr(story_service, 'generate_story_payload', unavailable)
            transient.setattr(story_service, 'generate_images', lambda **kw: pytest.fail('images started'))
            with pytest.raises(PersonalizedTextUnavailable):
                story_service.generate_story(db, receipt['generation_payload'])
        assert db.scalar(select(Story.id).where(Story.order_id == receipt['order_id'])) is None
        recovered = accept_telegram_receipt(db, event)
        assert recovered['replayed'] is True
        assert recovered['generation_payload']['source_story_id'] == first.id
        with pytest.raises(ValueError, match='requires reconciliation'):
            story_service.generate_story(db, recovered['generation_payload'])
        paid = db.get(Order, receipt['order_id'])
        assert paid.status == 'paid'
        assert paid.meta['telegram_production_v1'] == 'started'
        assert paid.meta['series_v1']['parent_story_id'] == first.id
        assert paid.meta['questionnaire_v1']['source_story_id'] == first.id
        assert db.scalar(select(Story.id).where(Story.order_id == receipt['order_id'])) is None
        assert len(manuscripts) == 1


def test_paid_snapshot_with_empty_series_recovers_explicit_source_without_latest_lookup(checkout_engine, manuscripts):
    with Session(checkout_engine) as db:
        first, _ = publish(db, FIRST)
        request = {'external_user_id': FIRST['external_user_id'], 'story_mode': 'continue',
                   'source_story_id': first.id}
        receipt, event = pay(db, request)
        publish(db, {**FIRST, 'child_id': first.child_id})
        paid = db.get(Order, receipt['order_id'])
        paid.meta = {**paid.meta, 'series_v1': {'mode': None, 'parent_story_id': None}}
        db.commit()
        replay = accept_telegram_receipt(db, event)
        book = story_service.generate_story(db, replay['generation_payload'])
        assert book.episode_number == 2 and manuscripts[-1]['previous_story']['title'] == first.title
        assert paid.meta['series_v1']['parent_story_id'] == first.id


def test_direct_explicit_charge_replay_keeps_same_profile_and_parent(checkout_engine, manuscripts):
    with Session(checkout_engine) as db:
        body = {**FIRST, 'telegram_payment_charge_id': 'direct-root'}
        root = story_service.generate_story(db, body)
        assert story_service.generate_story(db, body).id == root.id
        another_root = story_service.generate_story(db, {**body, 'child_id': root.child_id,
                                                        'telegram_payment_charge_id': 'direct-other'})
        sequel = {'external_user_id': FIRST['external_user_id'], 'story_mode': 'continue',
                  'source_story_id': root.id, 'telegram_payment_charge_id': 'direct-sequel'}
        finished = story_service.generate_story(db, sequel)
        assert story_service.generate_story(db, sequel).id == finished.id
        with pytest.raises(ValueError, match='selection cannot change'):
            story_service.generate_story(db, {**sequel, 'source_story_id': another_root.id})
        assert manuscripts[-1]['previous_story']['title'] == root.title
        assert len(manuscripts) == 3 and db.scalar(select(func.count()).select_from(Child)) == 1


def test_legacy_checkouts_cannot_create_an_implicit_fork(checkout_engine, manuscripts):
    with Session(checkout_engine) as db:
        root, _ = publish(db, FIRST)
        old = {'external_user_id': FIRST['external_user_id'], 'child_id': root.child_id}
        def issue():
            invoice = create_telegram_invoice(db, old)
            return {'external_user_id': old['external_user_id'], 'currency': 'XTR',
                    'total_amount': invoice['total_amount'], 'invoice_payload': invoice['invoice_payload']}
        first, next_one = issue(), issue()
        check_telegram_invoice(db, first)
        with pytest.raises(ValueError, match='legacy checkout is pending'):
            check_telegram_invoice(db, next_one)
        direct_charge = {**old, 'telegram_payment_charge_id': 'legacy-arrived-without-precheck'}
        with pytest.raises(ValueError, match='legacy checkout is pending'):
            story_service.generate_story(db, direct_charge)
        kept = db.scalar(select(Order).where(Order.provider_payment_id == direct_charge['telegram_payment_charge_id']))
        assert kept.status == 'paid' and kept.meta['questionnaire_v1']['version'] == 1
        receipt = accept_telegram_receipt(db, {**first, 'telegram_payment_charge_id': 'legacy-first'})
        sequel = story_service.generate_story(db, receipt['generation_payload'])
        assert sequel.episode_number == 2
        final = story_service.generate_story(db, direct_charge)
        assert final.episode_number == 3 and manuscripts[-1]['previous_story']['title'] == sequel.title
        assert check_telegram_invoice(db, next_one)['ok']


def test_concurrent_postgres_replays_and_different_sources_remain_separate(checkout_postgres, manuscripts):
    with Session(checkout_postgres) as db:
        first, _ = publish(db, FIRST)
        another, _ = publish(db, {**FIRST, 'child_id': first.child_id})
        inputs = {'external_user_id': FIRST['external_user_id'], 'story_mode': 'continue'}
        one, _ = pay(db, {**inputs, 'source_story_id': first.id})
        two, _ = pay(db, {**inputs, 'source_story_id': another.id})
        expected = {one['order_id']: first.id, two['order_id']: another.id}
    barrier = Barrier(3)

    def result_for(db, receipt):
        book = story_service.generate_story(db, receipt['generation_payload'])
        return book.id, book.order_id, db.get(Order, book.order_id).meta['series_v1']['parent_story_id']

    def generate(receipt):
        with Session(checkout_postgres) as db:
            barrier.wait(timeout=10)
            try:
                return result_for(db, receipt)
            except ValueError as exc:
                # A duplicate can arrive in the commit-to-lock gap after the
                # first attempt marker. It must not call providers. It may
                # temporarily be held until the original request stages assets.
                assert receipt['order_id'] == one['order_id']
                assert 'requires reconciliation' in str(exc)
                return None

    with ThreadPoolExecutor(max_workers=3) as workers:
        same, replayed, different = workers.map(generate, [one, one, two])
    assert same is not None or replayed is not None
    assert different is not None
    with Session(checkout_postgres) as db:
        settled = result_for(db, one)
        assert all(result is None or result == settled for result in (same, replayed))
        assert result_for(db, two) == different
    assert settled[0] != different[0]
    assert {order_id: source for _, order_id, source in (settled, different)} == expected
    assert len(manuscripts) == 4


@pytest.mark.parametrize('bad', [
    {'story_mode': 'continue'}, {'story_mode': 'new', 'source_story_id': 1},
    {'source_story_id': 1}, {'story_mode': 'continue', 'source_story_id': True},
    {'story_mode': 'continue', 'source_story_id': -1}, {'story_mode': 'unknown'},
])
def test_invalid_source_rejected_by_both_contracts(bad):
    data = {'external_user_id': 'synthetic', 'child_id': 1, **bad}
    for model in (TelegramInvoiceCreate, StoryGenerateRequest):
        with pytest.raises(ValidationError):
            model.model_validate(data)
