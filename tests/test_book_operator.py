"""Private, offline transfer from a paid test order to the real PDF worker."""
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image
import pytest
from sqlalchemy import event, select

from backend.app import book_operator as desk
from backend.app.models import Order, Story, User
from backend.app.services.payment_service import create_order
from backend.app.services.web_fulfillment import APPROVED_EDITION, ApprovedBookWorker
from backend.app.services.web_test_invoice import bind_test_invoice, confirm_test_invoice
from e2e_pdf_smoke import CHAPTERS
from test_telegram_checkout import checkout_engine, checkout_postgres
from test_web_fulfillment import checkout, assert_untouched
from test_web_test_invoice import OTHER_PAYMENT, _mock_invoice_readback


def read(path):
    return json.loads(path.read_bytes())


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')


def draw(folder, context):
    book = {
        'quote_digest': context['quote_digest'],
        'title': 'Лена и фонарь', 'next_hook': 'Кто зажёг второй фонарь?',
        'story_text': '\n\n'.join(f'{title}\n\n{text}' for title, text in CHAPTERS),
        'memory': {'allies': ['Лис']}, 'recap': ['Друзья зажгли фонарь.'],
    }
    if context['previous']:
        book.update(
            title='Лена и переправа', next_hook='Куда ведут следы на другом берегу?',
            story_text=(
                'Глава 1. На берегу\n\nВторой фонарь зажёг бобр. Лена увидела его у самой воды.\n\n'
                'Глава 2. Беда\n\nУ мостика сломалась ступенька. Лис боялся прыгать через дыру.\n\n'
                'Глава 3. Доска\n\nЛена нашла широкую доску, а бобр помог прибить её к мостику.\n\n'
                'Глава 4. Вместе\n\nЛис шагнул на новую ступеньку. Друзья перешли ручей вместе.'
            ),
            memory={'allies': ['Лис', 'Бобр']}, recap=['Друзья починили мостик.'],
        )
    write(folder / 'draft.json', book)
    for i in range(1, 6):
        Image.new('RGB', (260, 320), (40 * i, 50, 30)).save(folder / f'{i:02}.png')


def accept(folder):
    # Synthetic editorial evidence only. The command itself fills no decisions.
    path = folder / 'review.json'
    review = read(path)
    assert not review['art_decision'] and not review['reviewer']
    review.update(reviewer='fixture', art_decision='pass', art_evidence='Five synthetic scenes')
    for check in review['checks'].values():
        check.update(decision='pass', location='Глава 3', evidence='Лена и Лис нашли фонарь.')
    write(path, review)


@pytest.fixture
def order(checkout, tmp_path):
    module, body, target = checkout
    workspace = tmp_path / 'desk'
    workspace.mkdir()
    args = module.settings, module.SessionLocal, body['order_id'], workspace
    folder, context = desk.prepare_order(*args)
    assert context['quote_digest'] == target.name
    assert context['episode_number'] == 1 and context['previous'] is None
    assert folder == workspace / str(body['order_id'])
    assert desk.prepare_order(*args) == (folder, context)
    draw(folder, context)
    return args, folder, target


def test_check_publish_replay_render_and_select_continuation(order, monkeypatch, capsys):
    args, folder, target = order
    cfg, factory, order_id, workspace = args
    assert desk.main(['pending']) == 0
    assert capsys.readouterr().out.split() == [str(order_id)]
    cli = [str(order_id), str(workspace)]
    assert desk.main(['prepare', *cli]) == 0
    assert desk.main(['review', *cli]) == 0
    assert desk.main(['review', *cli]) == 2
    assert desk.main(['publish', *cli]) == 2
    accept(folder)
    original = (folder / 'review.json').read_bytes()
    assert desk.main(['review', *cli]) == 2
    assert (folder / 'review.json').read_bytes() == original
    assert desk.main(['check', *cli]) == 0
    assert not target.exists() and not Path(cfg.images_dir).exists()
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(lambda _: desk.main(['publish', *cli]), range(2))) == [0, 0]
    output = capsys.readouterr()
    for private in ('Лена', target.name, str(folder), 'test_synthetic'):
        assert private not in output.out + output.err
    assert set(p.name for p in target.iterdir()) == {'book.json', *(f'{i:02}.png' for i in range(1, 6))}
    assert list(desk.pending_orders(cfg, factory)) == []
    worker = ApprovedBookWorker(cfg, factory)
    worker.tick()
    assert desk.main(['publish', *cli]) == 0
    worker.tick()
    with factory() as db:
        first = db.scalars(select(Story)).one()
        assert first.status == 'ready' and first.order_id == order_id
        owner = db.get(Order, order_id).user_id
        external = db.get(User, owner).external_id
    with factory() as db:
        second = create_order(
            db, external, 'web', first.child_id, 'story', 350, 'link',
            story_mode='continue', source_story_id=first.id, client_request_id='c' * 32,
            questionnaire=dict(purpose='confidence', style='adventure', image_style='watercolor'),
        )
        payment = dict(order_id=second.id, owner_id=owner, quote_digest=second.meta['prepared_input_v1'],
                       account_id=cfg.web_yookassa_test_account_id, payment_id=OTHER_PAYMENT)
    next_args = cfg, factory, second.id, workspace
    with pytest.raises(ValueError):
        desk.prepare_order(*next_args)
    with factory() as db:
        bind_test_invoice(db, **payment)
    _mock_invoice_readback(monkeypatch, payment)
    with factory() as db:
        confirm_test_invoice(db, order_id=second.id, owner_id=owner,
                             account_id=payment['account_id'], secret=cfg.web_yookassa_test_secret)
    next_folder, context = desk.prepare_order(*next_args)
    assert context['episode_number'] == 2 and context['previous']['next_hook'] == first.next_hook
    assert context['previous']['story_text'] == first.story_text
    assert context['previous_memory']['allies'] == ['Лис']
    assert 'Лис' in context['series_notes']
    draw(next_folder, context)
    desk.process_order(*next_args, action='review')
    assert 'previous_sha256' in read(next_folder / 'review.json')['editorial_brief']
    accept(next_folder)
    with factory() as db:
        db.get(Story, first.id).next_hook = 'Изменённый финал'
        db.commit()
    with pytest.raises(ValueError):
        desk.process_order(*next_args, action='publish')
    assert not (target.parent / context['quote_digest']).exists()
    with factory() as db:
        db.get(Story, first.id).next_hook = first.next_hook
        db.commit()
    desk.process_order(*next_args, action='publish')
    worker.tick()
    with factory() as db:
        sequel = db.scalars(select(Story).where(Story.order_id == second.id)).one()
        assert sequel.status == 'ready' and sequel.episode_number == 2
        assert sequel.child_id == first.child_id and sequel.pdf_url != first.pdf_url


@pytest.mark.parametrize('change', ['brief', 'digest', 'duplicate', 'invalid_png', 'chapters',
                                    'wrong_shop', 'disabled', 'refund', 'art', 'revise', 'memory'])
def test_wrong_order_or_changed_materials_never_reach_worker(order, checkout, change, monkeypatch):
    args, folder, target = order
    cfg, factory, order_id, workspace = args
    if change in ('art', 'revise', 'memory', 'refund', 'wrong_shop', 'disabled'):
        desk.process_order(*args, action='review')
        accept(folder)
    if change == 'brief':
        write(folder / 'brief.json', {})
    elif change == 'digest':
        write(folder / 'draft.json', {**read(folder / 'draft.json'), 'quote_digest': 'a' * 64})
    elif change == 'duplicate':
        with Image.open(folder / '01.png') as image:
            image.save(folder / '02.png', compress_level=0)
    elif change == 'invalid_png':
        (folder / '05.png').write_bytes(b'invalid')
    elif change == 'chapters':
        write(folder / 'draft.json', {**read(folder / 'draft.json'), 'story_text': 'Глава 1\nОдна.'})
    elif change == 'wrong_shop':
        monkeypatch.setattr(cfg, 'web_yookassa_test_account_id', '99999')
    elif change == 'disabled':
        monkeypatch.setattr(cfg, 'web_yookassa_test_readback_enabled', False)
    elif change == 'refund':
        with factory() as db:
            db.get(Order, order_id).status = 'refunded'
            db.commit()
    elif change == 'art':
        Image.new('RGB', (260, 320), 'red').save(folder / '02.png')
    elif change == 'revise':
        write(folder / 'review.json', {**read(folder / 'review.json'), 'art_decision': 'revise'})
    elif change == 'memory':
        write(folder / 'draft.json', {**read(folder / 'draft.json'), 'memory': {'allies': ['Кот']}})
    action = 'publish' if (folder / 'review.json').exists() else 'review'
    with pytest.raises((ValueError, OSError)):
        desk.process_order(*args, action=action)
    assert not target.exists()
    assert_untouched(checkout[0], order_id)


def test_direct_draft_for_different_hero_cannot_enter_review(order):
    args, folder, target = order
    draft = folder / 'draft.json'
    draft.write_text(draft.read_text(encoding='utf-8').replace('Лена', 'Соня'), encoding='utf-8')
    with pytest.raises(ValueError):
        desk.process_order(*args, action='review')
    assert not (folder / 'review.json').exists() and not target.exists()


def test_publication_pins_canonical_edition_until_worker_claim(order, checkout):
    args, folder, target = order
    cfg, factory, order_id, _ = args
    desk.process_order(*args, action='review')
    accept(folder)
    desk.process_order(*args, action='check')
    with factory() as db:
        assert APPROVED_EDITION not in db.get(Order, order_id).meta
    desk.process_order(*args, action='publish')
    with factory() as db:
        assert db.get(Order, order_id).meta[APPROVED_EDITION] == read(folder / 'review.json')['edition_sha256']

    manifest = target / 'book.json'
    accepted = read(manifest)
    worker = ApprovedBookWorker(cfg, factory)
    for field in ('story_text', 'title', 'next_hook'):
        write(manifest, {**accepted, field: accepted[field] + ' Другой текст.'})
        worker.tick()
        assert_untouched(checkout[0], order_id)

    # The artist's formatting and JSON key order are not part of the words.
    write(manifest, dict(reversed(accepted.items())))
    worker.tick()
    with factory() as db:
        story = db.scalars(select(Story)).one()
        assert story.status == 'ready' and story.story_text == accepted['story_text']


def test_interrupted_publication_can_resume_only_the_pinned_edition(order, monkeypatch):
    args, folder, target = order
    _, factory, order_id, _ = args
    desk.process_order(*args, action='review')
    accept(folder)
    original = read(folder / 'review.json')
    with monkeypatch.context() as patch:
        def interrupted(source, dest):
            assert dest == target and (source / 'book.json').is_file()
            with factory() as db:
                assert db.get(Order, order_id).meta[APPROVED_EDITION] == original['edition_sha256']
            raise OSError('simulated rename failure')

        patch.setattr(Path, 'rename', interrupted)
        with pytest.raises(OSError):
            desk.process_order(*args, action='publish')
    assert not target.exists()
    draft = read(folder / 'draft.json')
    write(folder / 'draft.json', {**draft, 'title': 'Лена и другая история'})
    (folder / 'review.json').rename(folder / 'first-review.json')
    desk.process_order(*args, action='review')
    accept(folder)
    with pytest.raises(ValueError):
        desk.process_order(*args, action='publish')
    assert not target.exists()
    write(folder / 'draft.json', draft)
    write(folder / 'review.json', original)
    desk.process_order(*args, action='publish')
    assert read(target / 'book.json')['title'] == draft['title']


def test_refund_between_edition_commit_and_rename_stops_publication(order):
    args, folder, target = order
    _, factory, order_id, _ = args
    desk.process_order(*args, action='review')
    accept(folder)

    def refund(_session):
        with factory() as db:
            db.get(Order, order_id).status = 'refunded'
            db.commit()

    event.listen(factory, 'after_commit', refund, once=True)
    with pytest.raises(ValueError):
        desk.process_order(*args, action='publish')
    assert not target.exists()
    with factory() as db:
        assert db.get(Order, order_id).status == 'refunded'


def test_interrupted_publish_and_conflicting_existing_folder(order, monkeypatch):
    args, folder, target = order
    desk.process_order(*args, action='review')
    accept(folder)
    with monkeypatch.context() as patch:
        def interrupted(fd):
            assert not target.exists()
            raise OSError('disk full')

        patch.setattr(desk.os, 'fsync', interrupted)
        with pytest.raises(OSError):
            desk.process_order(*args, action='publish')
    assert list(target.parent.iterdir()) == []
    target.mkdir()
    (target / '01.png').write_bytes(b'keep')
    with pytest.raises(ValueError):
        desk.process_order(*args, action='publish')
    assert (target / '01.png').read_bytes() == b'keep'
    assert not (target / 'book.json').exists()


def test_brief_and_review_are_never_visible_mid_write(checkout, tmp_path, monkeypatch):
    module, body, target = checkout
    workspace = tmp_path / 'private'
    workspace.mkdir()
    args = module.settings, module.SessionLocal, body['order_id'], workspace
    folder = workspace / str(body['order_id'])

    def interrupted(fd):
        assert not (folder / 'review.json').exists()
        raise OSError('simulated disk failure')

    with monkeypatch.context() as patch:
        patch.setattr(desk.os, 'fsync', interrupted)
        with pytest.raises(OSError):
            desk.prepare_order(*args)
    assert list(workspace.iterdir()) == []
    folder, context = desk.prepare_order(*args)
    draw(folder, context)
    before = set(folder.iterdir())
    with monkeypatch.context() as patch:
        patch.setattr(desk.os, 'fsync', interrupted)
        with pytest.raises(OSError):
            desk.process_order(*args, action='review')
    assert set(folder.iterdir()) == before
    desk.process_order(*args, action='review')
    assert read(folder / 'review.json')['reviewer'] == ''
    assert not target.exists()
