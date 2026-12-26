"""Prepare one verified test order up to (never through) independent review.

The default is a private file handoff for the writer and illustrator.
--pilot is opt-in for an individually budgeted synthetic order. Neither a
checkout nor this command creates a spending authorization.
"""
import argparse
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from .book_operator import DeskError, _edition, _folder, prepare_order, process_order, write_new_file
from .book_release import EXPECTED_IMAGES, require_story_identity
from .editorial_review import CRITERIA, REVIEW_SCHEMA, digest, order_brief
from .services import image_service, text_service
from .services.web_fulfillment import _read_file, read_illustration


def _save(path: Path, data: bytes):
    """Publish only complete files. A retry must never replace an editor's work."""
    try:
        write_new_file(path, data)
    except FileExistsError:
        if _read_file(path, len(data)) != data:
            raise DeskError('В рабочей папке уже есть другая версия материала.') from None


def _save_json(path, value):
    _save(path, json.dumps(value, ensure_ascii=False, allow_nan=False,
                           sort_keys=True, indent=2).encode('utf-8'))


def _writer_input(context):
    brief = context['questionnaire']
    payload = {
        **brief,
        'episode_number': context['episode_number'],
        'previous_story': context['previous'],
        'previous_memory': context['previous_memory'],
        'previous_recap': context['previous_recap'],
        'series_notes': context['series_notes'],
        'require_personalized_text': True,
    }
    if brief['story_mode'] == 'new':
        payload.update(episode_number=1, previous_story=None, previous_memory={},
                       previous_recap=[], series_notes='')
    prompt = text_service._prompt(payload)
    prompt += ('\nВ начале первой сцены назови главного героя по имени в именительном падеже. '
               'В конце оставь только художественную зацепку. Подпись о продолжении добавит вёрстка.')
    return payload, {'request_sha256': digest(context), 'prompt': prompt}


def _prepare_materials(source, payload, context):
    if source.get('request_sha256') != digest(context):
        raise DeskError('Ответ автора относится к другой анкете или ветке серии.')
    previous = payload['previous_story']
    brief = order_brief(payload, previous)
    story = text_service._finish_manuscript(source['result'], payload, brief, paid=True)
    require_story_identity(story['story_text'], brief, previous)
    if len({' '.join(scene.casefold().split()) for scene in story['image_prompts']}) != EXPECTED_IMAGES:
        raise DeskError('Обложке и главам нужны пять разных сцен.')
    draft = {key: story[key] for key in ('title', 'story_text', 'next_hook', 'memory', 'recap')}
    draft['quote_digest'] = context['quote_digest']
    # Preserve appearance, not a legacy instruction to add last episode's
    # animal even to scenes where the writer did not include it.
    appearance = story['char_desc'].partition('Constant animal companion:')[0].strip()
    draft['memory']['char_desc'] = appearance
    scenes = []
    for index, scene in enumerate(story['image_prompts'], start=1):
        prompt = image_service._build_prompt(
            scene, char_desc=appearance, image_style=payload['image_style'],
            is_followup=index > 1)
        scenes.append({'file': f'{index:02}.png', 'prompt': prompt,
                       'reference': '01.png' if index > 1 else None})
    return draft, {'draft_sha256': digest(draft), 'scenes': scenes}


def produce(settings, session_factory, order_id: int, workspace: Path, *, pilot=None):
    """Revalidate the family, selected episode and receipt before each provider call."""
    folder, context = prepare_order(settings, session_factory, order_id, workspace)
    review = folder / 'review.json'
    if review.exists():
        card = json.loads(_read_file(review, 1024 * 1024))
        book, _ = _edition(folder, context)
        if card.get('edition_sha256') != digest(book):
            raise DeskError('Материалы изменились после создания карточки.')
        return 'review'
    payload, job = _writer_input(context)
    _save_json(folder / 'writer.json', job)
    source = folder / 'manuscript.json'
    if not source.exists():
        if pilot is None:
            return 'writer'
        result = pilot.write(job['prompt'], context['quote_digest'])
        _save_json(source, {'request_sha256': job['request_sha256'], 'result': result})

    draft, art = _prepare_materials(json.loads(_read_file(source, 512 * 1024)), payload, context)
    _save_json(folder / 'draft.json', draft)
    _save_json(folder / 'illustrations.json', art)
    for scene in art['scenes']:
        path = folder / scene['file']
        if path.exists():
            read_illustration(path)
            continue
        if pilot is None:
            return 'illustrator'
        prepare_order(settings, session_factory, order_id, workspace)
        reference = folder / scene['reference'] if scene['reference'] else None
        with TemporaryDirectory(dir=folder) as tmp:
            output = Path(tmp) / path.name
            pilot.draw(scene['prompt'], reference, output, context['quote_digest'])
            _save(path, read_illustration(output))

    process_order(settings, session_factory, order_id, workspace, action='review')
    return 'review'


def _review_ready(card):
    """Cheap preflight only; process_order still verifies the exact edition."""
    if not isinstance(card, dict) or card.get('review_schema') != REVIEW_SCHEMA:
        return False

    def nonempty(value):
        return isinstance(value, str) and bool(value.strip())

    if (card.get('art_decision') != 'pass' or not nonempty(card.get('reviewer'))
            or not nonempty(card.get('art_evidence'))):
        return False
    checks = card.get('checks')
    if not isinstance(checks, dict) or set(checks) != set(CRITERIA):
        return False
    return all(isinstance(item, dict) and item.get('decision') == 'pass'
               and item.get('criterion') == CRITERIA[key]
               and nonempty(item.get('location')) and nonempty(item.get('evidence'))
               for key, item in checks.items())


def advance_desk(settings, session_factory, order_id: int, workspace: Path):
    """Advance a private handoff without model calls or self-approval."""
    folder = _folder(settings, workspace, order_id)
    review = folder / 'review.json'
    if review.exists():
        card = json.loads(_read_file(review, 1024 * 1024))
        if _review_ready(card):
            # Rebuild the edition and verify every decision against the paid
            # brief, exact source and image hashes before exposing any bytes.
            process_order(settings, session_factory, order_id, workspace, action='publish')
        return
    if (folder / 'writer.json').exists() and not (folder / 'manuscript.json').exists():
        return
    # A restored workspace can retain the illustrator's job but lose other
    # derived metadata. Let produce revalidate the paid brief and regenerate
    # only missing files; its non-overwriting writes protect existing work.
    if all((folder / name).is_file() for name in (
        'writer.json', 'manuscript.json', 'draft.json', 'illustrations.json'
    )) and not all(
        (folder / f'{slot:02}.png').is_file() for slot in range(1, EXPECTED_IMAGES + 1)
    ):
        return
    produce(settings, session_factory, order_id, workspace)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Подготовить книгу к независимой проверке.')
    parser.add_argument('order_id', type=int)
    parser.add_argument('workspace', type=Path, help='Приватная папка вне репозитория')
    parser.add_argument('--pilot', action='store_true',
                        help='Только для вымышленного заказа с отдельным разрешением на каждый запрос.')
    args = parser.parse_args(argv)
    try:
        from .config import get_settings
        from .db import SessionLocal

        pilot = None
        if args.pilot:
            from .book_pilot import BookPilot
            pilot = BookPilot()
        step = produce(get_settings(), SessionLocal, args.order_id, args.workspace, pilot=pilot)
        print({'writer': 'Задание автора в writer.json. Ожидается manuscript.json.',
               'illustrator': 'Задания художника в illustrations.json. Ожидаются пять PNG.',
               'review': 'Карточка review.json доступна редактору.'}[step])
        return 0
    except DeskError as exc:
        print(exc, file=sys.stderr)
    except Exception as exc:
        print(f'Выпуск приостановлен ({type(exc).__name__}). Проверьте материалы и журнал расходов.',
              file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main())
