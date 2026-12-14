"""Private production desk for verified, closed test orders.

Run python -m backend.app.book_operator --help from the project root.
Only the backend worker may claim production or deliver to the parent.
"""
import argparse
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from PIL import Image
from sqlalchemy import select

from . import editorial_review, series_memory
from .book_release import EXPECTED_IMAGES, require_story_identity
from .models import Order, Story, User
from .services.story_lineage import resolved_parent, saved_series
from .services.web_fulfillment import APPROVED_EDITION, Manuscript, _read_file, approved_root, read_illustration
from .services.web_recovery_candidates import find_unstarted_web_candidates
from .services.web_test_invoice import require_verified_test_invoice
from .story_structure import require_four_chapters


class DeskError(ValueError):
    """Only fixed instructions, safe to show on an operator terminal."""


def _paid_order(db, settings, order_id):
    if type(order_id) is not int or not 0 < order_id <= 2147483647:
        raise DeskError('Проверьте номер заказа.')
    order = db.get(Order, order_id)
    if not order:
        raise DeskError('Заказ недоступен.')
    require_verified_test_invoice(db, order)
    if order.meta['yookassa_test_receipt_v1']['account_id'] != settings.web_yookassa_test_account_id:
        raise DeskError('Заказ принадлежит другому магазину.')
    return order


def _context(db, settings, order_id, *, replay=False):
    order = _paid_order(db, settings, order_id)
    published = approved_root(settings) / order.meta['prepared_input_v1']
    if not (replay and published.exists()) and (
            order.meta.get('rub_production_v1') != 'unstarted' or 'rub_production_attempt_v1' in order.meta
            or db.scalar(select(Story.id).filter_by(order_id=order_id).limit(1)) is not None):
        raise DeskError('Заказ уже обрабатывается.')
    user = db.get(User, order.user_id)
    series = saved_series(order)
    brief = order.meta['questionnaire_v1']
    if (not user.external_id.startswith('web:') or series is None or brief.get('version') != 1
            or brief.get('photo_enabled') is not False or series['mode'] != brief.get('story_mode')
            or series.get('parent_story_id') != brief.get('source_story_id')):
        raise DeskError('Нужна подтверждённая анкета закрытого заказа без фото.')
    data = {
        'quote_digest': order.meta['prepared_input_v1'], 'questionnaire': brief,
        'episode_number': series['episode_number'], 'previous': None,
        'previous_memory': {}, 'previous_recap': [], 'series_notes': '',
    }
    payload = {'external_user_id': user.external_id, 'channel': 'web'}
    parent = resolved_parent(db, payload, order.child_id, series)
    if parent:
        _paid_order(db, settings, parent.order_id)
        branch = series_memory.load_branch(db, payload, order.child_id, series['root_order_id'], parent)
        recall = series_memory.requested_history(
            db, payload, order.child_id, series['root_order_id'], parent,
            brief.get('parent_note'), brief['child_name'])
        data.update(
            previous={'title': parent.title or '', 'story_text': parent.story_text,
                      'next_hook': parent.next_hook or ''},
            previous_memory=parent.memory or {}, previous_recap=parent.recap or [],
            series_notes=series_memory.prompt_notes(branch, brief['purpose'], recall),
        )
    return data


def pending_orders(settings, session_factory):
    """Only numeric IDs. Never hold a DB lock while the caller is working."""
    root = approved_root(settings)
    cursor = 0
    while True:
        with session_factory() as db:
            page = find_unstarted_web_candidates(db, after_order_id=cursor, limit=50)
        if not page:
            return
        for order_id, _ in page:
            cursor = order_id
            try:
                with session_factory() as db:
                    order = _paid_order(db, settings, order_id)
                    target = root / order.meta['prepared_input_v1']
            except ValueError:
                continue
            if not target.exists():
                yield order_id


def private_workspace(settings, workspace):
    root = Path(workspace).resolve(strict=True)
    if not root.is_dir() or root.is_relative_to(Path(__file__).resolve().parents[2]):
        raise DeskError('Укажите отдельный приватный рабочий каталог вне репозитория.')
    for storage in (approved_root(settings), Path(settings.images_dir), Path(settings.stories_dir)):
        storage = storage.resolve()
        if root.is_relative_to(storage) or storage.is_relative_to(root):
            raise DeskError('Разделите рабочие материалы и каталоги выдачи.')
    return root


def _folder(settings, workspace, order_id):
    folder = private_workspace(settings, workspace) / str(order_id)
    if folder.is_symlink() or folder.resolve() != folder:
        raise DeskError('Рабочая папка заказа не должна быть ссылкой.')
    return folder


def _write_json(path, data):
    encoded = json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False).encode('utf-8')
    write_new_file(path, encoded)


def write_new_file(path: Path, encoded: bytes):
    with TemporaryDirectory(dir=path.parent) as temp:
        staged = Path(temp) / path.name
        with staged.open('xb') as output:
            output.write(encoded)
            output.flush()
            os.fsync(output.fileno())
        # Expose only complete bytes. A simultaneous editor or operator wins
        # without ever having their existing review replaced.
        if os.name == 'nt':
            staged.rename(path)  # Windows rename rejects existing targets.
        else:
            os.link(staged, path)  # POSIX rename would replace the review.


def prepare_order(settings, session_factory, order_id: int, workspace: Path) -> tuple[Path, dict]:
    """Create a private work folder. Reuse it only for this exact brief."""
    root = approved_root(settings)
    with session_factory() as db:
        context = _context(db, settings, order_id)
    if (root / context['quote_digest']).exists():
        raise DeskError('Книга уже передана на сборку.')
    folder = _folder(settings, workspace, order_id)
    if not folder.exists():
        with TemporaryDirectory(dir=folder.parent) as temp:
            candidate = Path(temp) / 'work'
            candidate.mkdir(mode=0o700)
            _write_json(candidate / 'brief.json', context)
            try:
                candidate.rename(folder)
            except OSError:
                if not folder.exists():
                    raise
    _match_brief(folder, context)
    return folder, context


def _match_brief(folder, context):
    saved = json.loads(_read_file(folder / 'brief.json', 2 * 1024 * 1024))
    if editorial_review.digest(saved) != editorial_review.digest(context):
        raise DeskError('Рабочая папка относится к другой анкете или книге.')


def _edition(folder, context):
    draft = json.loads(_read_file(folder / 'draft.json', 512 * 1024))
    if not isinstance(draft, dict) or draft.get('quote_digest') != context['quote_digest']:
        raise DeskError('Рукопись относится к другому заказу.')
    art = {}
    fingerprints = set()
    for slot in range(1, EXPECTED_IMAGES + 1):
        name = f'{slot:02}.png'
        content = read_illustration(folder / name)
        with Image.open(BytesIO(content)) as image, image.convert('RGBA') as pixels:
            fingerprints.add((pixels.size, sha256(pixels.tobytes()).digest()))
        art[name] = content
    if len(fingerprints) != EXPECTED_IMAGES:
        raise DeskError('Проверьте рисунки. Обложка и четыре сцены должны различаться.')
    hashes = [sha256(content).hexdigest() for content in art.values()]
    if draft.get('image_sha256', hashes) != hashes:
        raise DeskError('Рисунки отличаются от указанных в рукописи.')
    book = Manuscript.model_validate({'version': 1, **draft, 'image_sha256': hashes}).model_dump()
    require_four_chapters(book['story_text'])
    require_story_identity(book['story_text'], context['questionnaire'], context['previous'])
    encoded = json.dumps(book, ensure_ascii=False, allow_nan=False, sort_keys=True).encode('utf-8')
    if len(encoded) > 512 * 1024:
        raise DeskError('Слишком большой файл книги.')
    return book, {**art, 'book.json': encoded}


def _check_review(folder, book, brief, previous):
    review = json.loads(_read_file(folder / 'review.json', 1024 * 1024))
    if not editorial_review.reviewed(book, review, brief, previous):
        raise DeskError('Редактор вернул текст на доработку.')
    if review.get('edition_sha256') != editorial_review.digest(book):
        raise DeskError('После проверки изменились материалы книги. Нужна новая карточка.')
    if (review.get('art_decision') != 'pass' or not isinstance(review.get('art_evidence'), str)
            or not review['art_evidence'].strip()):
        raise DeskError('Требуются решение и комментарий по пяти рисункам.')
    return review['edition_sha256']


def _same_package(target, files):
    if (target.is_symlink() or target.resolve() != target or not target.is_dir()
            or {p.name for p in target.iterdir()} != files.keys()
            or any(_read_file(target / name, len(data)) != data for name, data in files.items())):
        raise DeskError('По этому заказу уже есть другие файлы. Проверьте их отдельно.')


def _lock_for_publish(db, settings, order_id, context):
    # _paid_order locks the verified receipt with FOR UPDATE on PostgreSQL.
    # SQLite ignores that clause, so start a reserved writer transaction.
    if db.get_bind().dialect.name == 'sqlite':
        db.connection().exec_driver_sql('BEGIN IMMEDIATE')
    if _context(db, settings, order_id, replay=True) != context:
        raise DeskError('Контекст заказа изменился.')
    return db.get(Order, order_id)


def process_order(settings, session_factory, order_id: int, workspace: Path, *, action: str):
    """Review, check or hand off a complete edition without running providers."""
    if action not in ('review', 'check', 'publish'):
        raise DeskError('Неизвестное действие.')
    root = approved_root(settings)
    with session_factory() as db:
        context = _context(db, settings, order_id, replay=action != 'review')
        order_meta = db.get(Order, order_id).meta
    folder = _folder(settings, workspace, order_id)
    _match_brief(folder, context)
    book, files = _edition(folder, context)
    brief, previous = context['questionnaire'], context['previous']
    if action == 'review':
        review = editorial_review.review_form(book, brief, previous)
        review.update(edition_sha256=editorial_review.digest(book), art_decision='', art_evidence='')
        _write_json(folder / 'review.json', review)
        return
    accepted = _check_review(folder, book, brief, previous)
    if order_meta.get(APPROVED_EDITION, accepted) != accepted:
        raise DeskError('К заказу привязана другая редакция книги.')
    target = root / context['quote_digest']
    if target.exists():
        _same_package(target, files)
        return
    if action == 'check':
        return

    # Write the exact checked bytes in a sibling directory. Recheck the
    # receipt and chosen source under lock before the single visible rename.
    with TemporaryDirectory(dir=root) as temp:
        staged = Path(temp) / 'edition'
        staged.mkdir(mode=0o700)
        for name, data in files.items():
            with (staged / name).open('xb') as output:
                output.write(data)
                output.flush()
                os.fsync(output.fileno())
        with session_factory() as db:
            order = _lock_for_publish(db, settings, order_id, context)
            if APPROVED_EDITION not in order.meta:
                if target.exists():
                    _same_package(target, files)
                    return
                # Commit before the worker can see the package. After a crash
                # here only a retry of this same reviewed edition may resume.
                order.meta = {**order.meta, APPROVED_EDITION: accepted}
                db.commit()
                order = _lock_for_publish(db, settings, order_id, context)
            if order.meta.get(APPROVED_EDITION) != accepted:
                raise DeskError('К заказу привязана другая редакция книги.')
            if not target.exists():
                try:
                    staged.rename(target)
                except OSError:
                    if not target.exists():
                        raise
            _same_package(target, files)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Локальная сборка книг для закрытых тестовых заказов.',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""pending — номера ожидающих заказов.
prepare — подготовить папку с номером заказа и brief.json.
Положите туда draft.json (quote_digest из brief.json, title, story_text,
next_hook, recap и memory), 01.png (обложка) и 02.png–05.png (главы).
review — создать review.json. Редактор заполняет reviewer, decision,
location и evidence каждой проверки, art_decision и art_evidence для рисунков.
Решения — pass или revise. Перед повторным чтением сохраните старую
карточку под другим именем.
check — проверить готовность. publish — передать принятую книгу на сборку PDF.""")
    parser.add_argument('action', choices=('pending', 'prepare', 'review', 'check', 'publish'))
    parser.add_argument('order_id', type=int, nargs='?')
    parser.add_argument('workspace', type=Path, nargs='?', help='Приватный каталог вне репозитория')
    args = parser.parse_args(argv)
    if args.action != 'pending' and (args.order_id is None or args.workspace is None):
        parser.error('Укажите номер заказа и приватный каталог.')
    try:
        from .config import get_settings
        from .db import SessionLocal

        settings = get_settings()
        if args.action == 'pending':
            for order_id in pending_orders(settings, SessionLocal):
                print(order_id)
        elif args.action == 'prepare':
            prepare_order(settings, SessionLocal, args.order_id, args.workspace)
            print('Анкета заказа подготовлена.')
        else:
            process_order(settings, SessionLocal, args.order_id, args.workspace, action=args.action)
            print({'review': 'Карточка подготовлена.', 'check': 'Книга проверена.',
                   'publish': 'Книга передана на сборку.'}[args.action])
        return 0
    except DeskError as exc:
        print(exc, file=sys.stderr)
    except FileExistsError:
        print('Файл уже существует. Сохраните старую версию отдельно.', file=sys.stderr)
    except FileNotFoundError:
        print('Проверьте каталог и комплект исходных файлов.', file=sys.stderr)
    except Exception as exc:
        # Pydantic and database errors can embed private manuscripts or records.
        print(f'Проверьте заказ и материалы книги ({type(exc).__name__}).', file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main())
