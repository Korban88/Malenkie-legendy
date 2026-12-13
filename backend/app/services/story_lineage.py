"""Bind a paid order to one family book before generation or recovery."""

import hashlib
import json

from sqlalchemy import select

from ..book_release import require_complete_pdf
from ..models import Child, Order, Story, User


def family_books(external_user_id, channel='telegram', *, ready_only=True):
    query = (
        select(Story, Child, Order).select_from(Story)
        .join(Order, Story.order_id == Order.id)
        .join(Child, Story.child_id == Child.id)
        .join(User, Order.user_id == User.id)
        .where(
            User.channel == channel, User.external_id == external_user_id,
            Child.user_id == User.id, Order.child_id == Child.id,
            Order.status == 'paid', Order.provider_payment_id != '',
        )
    )
    if channel == 'telegram':
        query = query.where(Order.provider == 'telegram_stars')
    if ready_only:
        query = query.where(Story.status == 'ready', Story.pdf_url != '')
    return query


def story_source(db, payload, story_id, *, verify_pdf=False):
    query = family_books(payload['external_user_id'], payload.get('channel', 'telegram'))
    row = db.execute(query.where(Story.id == story_id)).one_or_none()
    if (row is None or not (row.Story.story_text or '').strip()
            or payload.get('child_id') not in (None, row.Child.id)):
        raise ValueError('Source book is unavailable for this child')
    if row.Order.provider == 'link':
        # Count every stored version, including non-ready and mismatched-child rows.
        ids = db.scalars(select(Story.id).where(Story.order_id == row.Order.id).limit(2)).all()
        if ids != [row.Story.id]:
            raise ValueError('Source book is unavailable for this child')
    if verify_pdf:
        try:
            require_complete_pdf(row.Story.pdf_url)
        except Exception as exc:
            raise ValueError('Source book is unavailable for this child') from exc
    return row


def family_book_profile(story, child, order):
    # Some older books have no questionnaire. The story's style and the child's
    # identity are recoverable; a later book's preferences do not prove this one's.
    snapshot = (order.meta or {}).get('questionnaire_v1')
    saved = snapshot if isinstance(snapshot, dict) and snapshot.get('version') == 1 else {}
    defaults = {
        'child_name': child.name, 'age': child.age, 'gender': child.gender,
        'style': story.style, 'image_style': None, 'purpose': None,
        'parent_note': None, 'favorite_animal': None, 'favorite_color': None,
        'hobby': None, 'favorite_place': None,
    }
    return {key: saved.get(key) if saved.get(key) is not None else value
            for key, value in defaults.items()}


def prepare_choice(db, payload):
    mode, source_id = payload.get('story_mode'), payload.get('source_story_id')
    if mode not in (None, 'new', 'continue') or (mode == 'continue') != (source_id is not None):
        raise ValueError('Invalid story selection')
    if mode != 'continue':
        return payload, None
    if type(source_id) is not int or not 0 < source_id <= 2147483647:
        raise ValueError('Invalid source book')
    source = story_source(db, payload, source_id, verify_pdf=True)
    profile = family_book_profile(*source)
    data = {**profile, **payload, 'child_id': source.Child.id}
    if not data.get('purpose') or not data.get('image_style'):
        raise ValueError('Choose a purpose and illustration style for the selected historical book')
    for key in ('child_name', 'age', 'gender'):
        if key in payload and payload[key] is not None and payload[key] != profile[key]:
            raise ValueError('Child identity does not match the selected book')
        data[key] = profile[key]
    return data, source


def _digest(story):
    canon = [story.id, story.child_id, story.episode_number, story.title,
             story.story_text, story.next_hook, story.memory or {}, story.recap or []]
    encoded = json.dumps(canon, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()
    return hashlib.sha256(encoded).hexdigest()


def legacy_source(db, payload, child_id):
    """Allow old clients to follow one series. Multiple series require a book ID."""
    query = family_books(payload['external_user_id'], payload.get('channel', 'telegram')).where(
        Story.child_id == child_id,
    )
    summary = query.with_only_columns(
        Story.id, Story.episode_number, Order.id.label('order_id'),
        Order.meta['series_v1']['root_order_id'].as_integer().label('root_id'),
    ).order_by(Story.episode_number.desc(), Story.id.desc())
    rows = db.execute(summary).all()
    if not rows:
        return None
    numbers = {row.episode_number for row in rows}
    roots = {row.root_id for row in rows if row.root_id is not None}
    historic = {row.order_id for row in rows if row.root_id is None}
    if (len(numbers) != len(rows) or len(roots) > 1
            or (historic and roots and not roots.issubset(historic))):
        raise ValueError('Choose a specific book to continue or start a new story')
    return story_source(db, payload, rows[0].id)


def saved_series(order):
    entry = (getattr(order, 'meta', None) or {}).get('series_v1')
    if entry is None or (isinstance(entry, dict) and all(value is None for value in entry.values())):
        return None
    if (not isinstance(entry, dict) or entry.get('mode') not in ('new', 'continue')
            or type(entry.get('root_order_id')) is not int or entry['root_order_id'] <= 0
            or type(entry.get('episode_number')) is not int or entry['episode_number'] <= 0):
        raise ValueError('Saved story selection is incomplete')
    if entry['mode'] == 'new':
        if entry['root_order_id'] != order.id or entry.get('parent_story_id') is not None:
            raise ValueError('Saved story root is invalid')
    elif (type(entry.get('parent_story_id')) is not int or entry['parent_story_id'] <= 0
          or not isinstance(entry.get('parent_sha256'), str) or len(entry['parent_sha256']) != 64):
        raise ValueError('Saved source book is incomplete')
    return entry


def bind_series(order, source, episode_number):
    parent = source.Story if source is not None else None
    ancestor = saved_series(source.Order) if parent else None
    root_id = ancestor['root_order_id'] if ancestor else None
    series = {
        'mode': 'continue' if parent else 'new',
        'root_order_id': (root_id or source.Order.id) if parent else order.id,
        'parent_story_id': parent.id if parent else None,
        'parent_sha256': _digest(parent) if parent else None,
        'episode_number': episode_number,
    }
    order.meta = {**(order.meta or {}), 'series_v1': series}
    return series


def resolved_parent(db, payload, child_id, series):
    if series['mode'] == 'new':
        return None
    source = story_source(db, {**payload, 'child_id': child_id}, series['parent_story_id'])
    if _digest(source.Story) != series['parent_sha256']:
        raise ValueError('The saved source for this order has changed')
    return source.Story
