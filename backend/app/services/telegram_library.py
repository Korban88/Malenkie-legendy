"""Read-only access to previously purchased Telegram books."""

import logging

from sqlalchemy import func
from sqlalchemy.orm import Session

from ..book_release import require_complete_pdf
from ..models import Child, Story
from .story_lineage import family_book_profile, family_books


PAGE_SIZE = 8
log = logging.getLogger(__name__)


def _owned_books(external_user_id: str, *, include_profile=False):
    columns = [Story.id, Story.episode_number, Story.title, Story.pdf_url]
    if include_profile:
        columns.extend([Child.id.label('child_id'), Child.name.label('child_name'),
                        (func.length(func.trim(Story.story_text)) > 0).label('can_continue')])
    return family_books(external_user_id).with_only_columns(*columns)


def _checked_digest(row) -> str | None:
    try:
        return require_complete_pdf(row.pdf_url)
    except Exception as exc:
        # A PDF decoder can reject malformed files with library-specific errors.
        # Only isolate validation of this file, never mask a database error.
        log.warning('Library PDF unavailable for story %d (%s)', row.id, type(exc).__name__)
        return None


def list_books(db: Session, external_user_id: str, before_story_id: int | None, *, include_profile=False) -> dict:
    books = []
    while True:
        query = _owned_books(external_user_id, include_profile=include_profile)
        if before_story_id is not None:
            query = query.where(Story.id < before_story_id)
        rows = db.execute(query.order_by(Story.id.desc()).limit(PAGE_SIZE + 1)).all()
        for row in rows:
            if _checked_digest(row) is None:
                continue
            if len(books) == PAGE_SIZE:
                return {'books': books, 'next_before_story_id': books[-1]['story_id']}
            book = {'story_id': row.id, 'episode_number': row.episode_number, 'title': row.title}
            if include_profile:
                book.update(child_id=row.child_id, child_name=row.child_name, can_continue=bool(row.can_continue))
            books.append(book)
        if len(rows) <= PAGE_SIZE:
            return {'books': books, 'next_before_story_id': None}
        before_story_id = rows[-1].id


def find_book(db: Session, external_user_id: str, story_id: int) -> dict | None:
    row = db.execute(_owned_books(external_user_id).where(Story.id == story_id)).one_or_none()
    if row is None:
        return None
    digest = _checked_digest(row)
    if digest is None:
        return None
    return {'episode_number': row.episode_number, 'pdf_url': row.pdf_url, 'pdf_sha256': digest}


def find_profile(db: Session, external_user_id: str, story_id: int) -> dict | None:
    row = db.execute(family_books(external_user_id).where(Story.id == story_id)).one_or_none()
    if row is None or _checked_digest(row.Story) is None:
        return None
    return {**family_book_profile(*row), 'story_id': row.Story.id, 'child_id': row.Child.id,
            'episode_number': row.Story.episode_number, 'title': row.Story.title,
            'can_continue': bool((row.Story.story_text or '').strip())}
