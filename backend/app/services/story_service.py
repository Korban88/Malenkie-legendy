import errno
import logging
from collections.abc import Callable
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone

from sqlalchemy import desc, func, or_, select, text
from sqlalchemy.orm import Session, aliased

from ..config import get_settings
from ..book_release import PersonalizedTextUnavailable, require_complete_images, require_complete_pdf
from ..models import Child, Order, Story, User
from ..money import Money
from .. import series_memory
from .image_service import generate_images
from .pdf_service import generate_pdf
from .payment_id_registry import claim_payment_identity
from .payment_registry_checkout import checkout_registry
from .story_lineage import bind_series, family_books, legacy_source, prepare_choice, resolved_parent, saved_series
from .text_service import choose_style, generate_story_payload
from .web_fulfillment import ApprovedBook
from .web_test_invoice import (
    InvalidTestPaymentEvidence, mark_rub_production_started, require_verified_test_invoice,
)


PDF_PENDING_STATES = ('pdf_pending', 'pdf_retry')
PDF_RETRY_DELAY = timedelta(seconds=30)
log = logging.getLogger(__name__)


def health_db(db: Session) -> list[str]:
    rows = db.execute(
        text("SELECT table_name FROM information_schema.tables WHERE table_schema='public' ORDER BY table_name")
    ).fetchall()
    return [r[0] for r in rows]


def get_or_create_user(db: Session, external_user_id: str, channel: str) -> User:
    user = db.scalar(select(User).where(User.external_id == external_user_id))
    if user:
        if user.channel != channel:
            raise ValueError('User does not belong to this channel')
        return user
    user = User(external_id=external_user_id, channel=channel)
    db.add(user)
    db.flush()
    return user


def get_or_create_child(db: Session, payload: dict, user_id: int, *, existing_only: bool = False) -> Child:
    if payload.get('child_id'):
        existing_child = db.get(Child, payload['child_id'])
        if not existing_child:
            raise ValueError('Child not found')
        if existing_child.user_id != user_id:
            raise ValueError('Child does not belong to this user')
    else:
        if not payload.get('child_name') or not payload.get('age'):
            raise ValueError('child_name and age are required for new child')
        existing_child = None
        if payload.get('story_mode') != 'new' or existing_only:
            matches = db.scalars(select(Child).where(
                Child.user_id == user_id, Child.name == payload['child_name'], Child.age == payload['age'],
            ).limit(2)).all()
            if len(matches) > 1:
                raise ValueError('Select a child profile for this order')
            existing_child = matches[0] if matches else None
    if existing_only:
        # Render the paid snapshot without overwriting preferences saved by
        # a later questionnaire for the same child.
        if existing_child is None:
            raise ValueError('Child not found for the paid order')
        return existing_child
    if existing_child:
        if (payload.get('story_mode') == 'new' and payload.get('child_name') is not None
                and payload['child_name'] != existing_child.name):
            raise ValueError('Child identity does not match the selected profile')
        for field in ('favorite_animal', 'favorite_color', 'hobby', 'favorite_place'):
            val = payload.get(field)
            if val:
                setattr(existing_child, field, val)
        db.flush()
        return existing_child

    child = Child(
        user_id=user_id,
        name=payload['child_name'],
        age=payload['age'],
        gender=payload.get('gender', 'neutral'),
        preferred_style=payload.get('style', 'auto'),
        parent_note=payload.get('parent_note'),
        photo_consent=payload.get('photo_consent', False),
        favorite_animal=payload.get('favorite_animal'),
        favorite_color=payload.get('favorite_color'),
        hobby=payload.get('hobby'),
        favorite_place=payload.get('favorite_place'),
    )
    db.add(child)
    db.flush()
    return child


def _serialize_paid_generation(db: Session, payload: dict) -> None:
    """Serialize requests for a buyer and charge on PostgreSQL.

    Transaction-scoped advisory locks are released even on disconnect.
    Take both keys in a stable order to avoid deadlocks. SQLite is used only
    for isolated smoke tests; this is not a concurrency guarantee on SQLite.
    """
    if db.get_bind().dialect.name != "postgresql":
        return
    keys = ["legendkids:buyer:" + payload["external_user_id"]]
    charge = payload.get("telegram_payment_charge_id")
    if charge:
        keys.append("legendkids:charge:" + charge)
    for key in sorted(keys):
        db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"), {"key": key})


def _checkpoint_paid_order(db: Session, payload: dict, order_id: int, user_id: int, child_id: int) -> Order:
    """Persist the receipt before provider work; reacquire generation locks.

    A killed generation transaction must not erase an acknowledged paid order.
    The paid receipt includes the generation questionnaire snapshot. Telegram's
    pre-payment questionnaire, retry scheduling and delivery outbox remain separate.
    """
    db.commit()
    _serialize_paid_generation(db, payload)
    order = db.scalar(select(Order).where(Order.id == order_id).with_for_update()
                      .execution_options(populate_existing=True))
    if not order or order.status != "paid":
        raise ValueError("Paid order no longer available")
    if order.user_id != user_id or order.child_id != child_id:
        raise ValueError("Order does not belong to this user and child")
    charge = payload.get('telegram_payment_charge_id')
    if charge and order.provider_payment_id != charge:
        raise ValueError("Payment ID does not match order")
    if order.provider == 'link':
        require_verified_test_invoice(db, order)
    return order


def _paid_questionnaire(order: Order, child: Child, payload: dict) -> dict:
    """Freeze generation inputs with the paid receipt, never raw photo bytes.

    Existing metadata JSON avoids a production schema mutation. Historic receipts
    without a snapshot acquire one on their first explicit recovery request.
    """
    meta = dict(getattr(order, 'meta', None) or {})
    existing = meta.get('questionnaire_v1')
    if existing is not None:
        if not isinstance(existing, dict) or existing.get('version') != 1:
            raise ValueError('Paid questionnaire snapshot is invalid')
        return dict(existing)
    defaults = {'child_name': getattr(child, 'name', payload.get('child_name')),
                'age': getattr(child, 'age', payload.get('age')),
                'gender': getattr(child, 'gender', 'neutral'),
                'style': getattr(child, 'preferred_style', 'auto'),
                'image_style': 'watercolor', 'purpose': 'bedtime',
                'parent_note': getattr(child, 'parent_note', None),
                'favorite_animal': getattr(child, 'favorite_animal', None) or 'кот',
                'favorite_color': getattr(child, 'favorite_color', None) or 'синий',
                'hobby': getattr(child, 'hobby', None) or 'рисование',
                'favorite_place': getattr(child, 'favorite_place', None) or 'лес',
                'episode_number': None, 'photo_enabled': False}
    snapshot = {'version': 1, **{key: payload.get(key) if payload.get(key) is not None else value
                                 for key, value in defaults.items()}}
    if payload.get('story_mode'):
        snapshot['story_mode'] = payload['story_mode']
        snapshot['parent_note'] = payload.get('parent_note')
        if payload['story_mode'] == 'continue':
            snapshot['source_story_id'] = payload['source_story_id']
            # No later questionnaire may fill in preferences or a parent's note
            # missing from the selected historical book.
            for key in ('parent_note', 'favorite_animal', 'favorite_color', 'hobby', 'favorite_place'):
                snapshot[key] = payload.get(key)
    order.meta = {**meta, 'questionnaire_v1': snapshot}
    return dict(snapshot)


def _finish_paid_pdf(db: Session, story: Story, questionnaire: dict | None, *, background: bool = False) -> Story:
    """Render only saved assets under the paid order lock. A replay may have finished first."""
    if story.status not in PDF_PENDING_STATES:
        return story
    try:
        if not isinstance(questionnaire, dict) or questionnaire.get('version') != 1:
            raise ValueError('Saved paid questionnaire is invalid')
        require_complete_images(story.images_urls)
        pdf_url = generate_pdf(
            title=story.title, story_text=story.story_text, image_urls=story.images_urls,
            episode_number=story.episode_number, child_name=questionnaire['child_name'],
            next_hook=story.next_hook or '', gender=questionnaire['gender'],
        )
        require_complete_pdf(pdf_url)
    except Exception as exc:
        if (isinstance(exc, (FileNotFoundError, PermissionError, TimeoutError))
                or isinstance(exc, OSError) and errno.errorcode.get(exc.errno) in {
                    'EIO', 'ENOSPC', 'EDQUOT', 'EROFS', 'ESTALE', 'ENODEV', 'EBUSY', 'EAGAIN', 'EINTR', 'ENOTCONN',
                }):
            story.error_message = 'PDF storage temporarily unavailable'
        else:
            story.status = 'pdf_retry' if story.status == 'pdf_pending' else 'failed'
            story.error_message = 'PDF assembly failed'
        # Refresh the delay even when consecutive outages leave the same state.
        story.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.commit()
        if background:
            log.warning('Staged PDF assembly deferred or failed (%s)', type(exc).__name__)
            return story
        raise
    story.pdf_url = pdf_url
    story.status = 'ready'
    story.error_message = None
    db.commit()
    db.refresh(story)
    return story


def recover_next_paid_pdf(session_factory: Callable[[], Session], *, allow_web: bool = False) -> bool:
    """Assemble one staged book from disk; never start text or image generation."""
    with session_factory() as db:
        if allow_web and db.get_bind().dialect.name == 'sqlite':
            db.connection().exec_driver_sql('BEGIN IMMEDIATE')
        due = datetime.now(timezone.utc).replace(tzinfo=None) - PDF_RETRY_DELAY
        eligible = (Order.provider == 'telegram_stars') & (User.channel == 'telegram')
        if allow_web:
            eligible = or_(eligible, (Order.provider == 'link') & (User.channel == 'web')
                           & (Order.tariff == 'story')
                           & (Order.meta['rub_production_v1'].as_string() == 'started'))
        # A RUB order with multiple Story rows needs reconciliation, not PDF assembly.
        # Exclude it from the candidate query so it cannot starve a valid order.
        duplicate = aliased(Story)
        has_duplicate = select(duplicate.id).where(
            duplicate.order_id == Order.id, duplicate.id != Story.id,
        ).correlate(Order, Story).exists()
        candidate = db.execute(
            select(Story, Order)
            .join(Order, Story.order_id == Order.id)
            .join(Child, Story.child_id == Child.id)
            .join(User, Child.user_id == User.id)
            .where(
                Story.status.in_(PDF_PENDING_STATES),
                or_(Story.error_message.is_(None), Story.updated_at <= due),
                Order.status == 'paid', eligible,
                Order.provider_payment_id != '',
                Order.child_id == Child.id, Order.user_id == Child.user_id,
                or_(Order.provider != 'link', ~has_duplicate),
            )
            .order_by(Story.updated_at, Story.id)
            .limit(1)
            .with_for_update(of=Order, skip_locked=True)
        ).one_or_none()
        if candidate is None:
            return False
        story, order = candidate
        # A foreground replay may finish between our initial snapshot and lock.
        db.refresh(story)
        if story.status in PDF_PENDING_STATES and (story.error_message is None or story.updated_at <= due):
            if order.provider == 'link':
                # Recheck after the order lock; the initial snapshot may be stale.
                if db.scalar(select(Story.id).where(
                    Story.order_id == order.id, Story.id != story.id,
                ).limit(1)) is not None:
                    return True
                try:
                    require_verified_test_invoice(db, order)
                except InvalidTestPaymentEvidence:
                    # No assembly without matching durable evidence. Defer this
                    # candidate so a damaged receipt cannot starve the queue.
                    story.error_message = 'Verified test receipt unavailable'
                    story.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
                    db.commit()
                    log.warning('Staged RUB PDF deferred: invalid receipt')
                    return True
            snapshot = order.meta.get('questionnaire_v1') if isinstance(order.meta, dict) else None
            _finish_paid_pdf(db, story, snapshot, background=True)
        return True


def bind_untracked_order(db, order, payload):
    snapshot = (order.meta or {}).get('questionnaire_v1') or {}
    if snapshot.get('story_mode'):
        inputs = {**snapshot, 'external_user_id': payload['external_user_id'],
                  'channel': payload.get('channel', 'telegram'), 'child_id': order.child_id}
        _, source = prepare_choice(db, inputs)
        return bind_series(order, source, source.Story.episode_number + 1 if source else 1)
    source = legacy_source(db, payload, order.child_id)
    # Old keyboards could not authorize parallel branches. While a previous
    # implicit selection still awaits payment or delivery, its successor has no
    # finished canonical book to follow. A modern explicit choice is independent.
    mode = 'continue' if source is not None else 'new'
    unfinished = select(Order.id).where(
        Order.id != order.id, Order.user_id == order.user_id, Order.child_id == order.child_id,
        Order.status.in_(('created', 'paid')),
        Order.meta['series_v1']['mode'].as_string() == mode,
        Order.meta['questionnaire_v1']['story_mode'].as_string().is_(None),
        ~select(Story.id).where(Story.order_id == Order.id, Story.status.in_(('ready', 'failed'))).exists(),
    )
    if source is not None:
        unfinished = unfinished.where(Order.meta['series_v1']['parent_story_id'].as_integer() == source.Story.id)
    if db.scalar(unfinished.limit(1)) is not None:
        raise ValueError('Another legacy checkout is pending; choose a book explicitly or retry after it is ready')
    owned = family_books(payload['external_user_id'], payload.get('channel', 'telegram'), ready_only=False)
    owned = owned.where(Story.child_id == order.child_id)
    highest = db.scalar(owned.with_only_columns(func.max(Story.episode_number))) or 0
    episode = 1 if get_settings().force_episode_one else (payload.get('episode_number') or highest + 1)
    if db.scalar(owned.with_only_columns(Story.id).where(Story.episode_number == episode)):
        raise ValueError('Requested episode already exists; choose a source book')
    return bind_series(order, source, episode)


def _check_saved_choice(order, payload):
    mode = payload.get('story_mode')
    if mode is None and payload.get('source_story_id') is None:
        return
    series = saved_series(order)
    snapshot = (getattr(order, 'meta', None) or {}).get('questionnaire_v1') or {}
    expected_mode = series['mode'] if series else snapshot.get('story_mode')
    expected_source = series.get('parent_story_id') if series else snapshot.get('source_story_id')
    if not expected_mode or (mode, payload.get('source_story_id')) != (expected_mode, expected_source):
        raise ValueError('Story selection cannot change after the order is saved')


def production_recovery_eligible(db, order, generation):
    """Classify a known unstarted order; callers must hold the paid-order lock
    when using this predicate to authorize a provider attempt.
    """
    meta = order.meta
    if (order.status != 'paid' or order.provider != 'telegram_stars'
            or not isinstance(meta, dict)
            or meta.get('telegram_production_v1') != 'unstarted'
            or generation.get('channel') != 'telegram'
            or generation.get('order_id') != order.id
            or generation.get('child_id') != order.child_id
            or not order.provider_payment_id
            or generation.get('telegram_payment_charge_id') != order.provider_payment_id
            or generation.get('resume_pdf_only')):
        return False
    snapshot = meta.get('questionnaire_v1')
    if not isinstance(snapshot, dict) or snapshot.get('version') != 1:
        return False
    try:
        series = saved_series(order)
    except ValueError:
        return False
    if (series is None or snapshot.get('story_mode') != series['mode']
            or snapshot.get('source_story_id') != series.get('parent_story_id')
            or generation.get('story_mode') != series['mode']
            or generation.get('source_story_id') != series.get('parent_story_id')):
        return False
    # Existing rows (even failed/inconsistent) belong to separate reconciliation.
    return db.scalar(select(Story.id).where(Story.order_id == order.id).limit(1)) is None


def dispatch_verified_web_order(db: Session, *, order_id: int, owner_id: int,
                                generate: Callable[[Session, dict], Story]) -> bool:
    """Handoff to an explicitly supplied trusted executor; no default provider.

    This is not a timer or a browser spend permit. The generator must reacquire
    its own locks and enforce the durable receipt and single-attempt claim.
    """
    if db.in_transaction():
        raise ValueError('Web production dispatch requires a fresh session')
    if type(order_id) is not int or type(owner_id) is not int or min(order_id, owner_id) <= 0:
        raise ValueError('Invalid dispatch identity')
    try:
        row = db.execute(select(Order, User.external_id).join(
            User, Order.user_id == User.id).join(Child, Order.child_id == Child.id).where(
            Order.id == order_id, Order.user_id == owner_id, Child.user_id == owner_id,
            User.channel == 'web', Order.provider == 'link', Order.tariff == 'story',
            Order.status == 'paid').with_for_update(of=Order)).one_or_none()
        if row is None:
            return False
        order, external_id = row
        if (not isinstance(order.meta, dict) or order.meta.get('rub_production_v1') != 'unstarted'
                or not isinstance(external_id, str) or not external_id.startswith('web:')
                or db.scalar(select(Story.id).where(Story.order_id == order_id).limit(1)) is not None):
            return False
        require_verified_test_invoice(db, order)
        payload = {'external_user_id': external_id, 'channel': 'web',
                   'order_id': order_id, 'child_id': order.child_id}
    finally:
        db.rollback()
    generate(db, payload)
    return True


def _unique_story_for_paid_order(db: Session, query, paid_order: Order) -> Story | None:
    if paid_order.provider != 'link':
        return db.scalar(query)
    matches = db.scalars(query.limit(2)).all()
    if len(matches) > 1:
        raise ValueError('Ambiguous saved stories require reconciliation')
    return matches[0] if matches else None


def generate_story(db: Session, payload: dict, *, approved_book: ApprovedBook | None = None) -> Story:
    if approved_book is not None and (payload.get('channel') != 'web' or not payload.get('order_id')
                                      or payload.get('telegram_payment_charge_id')):
        raise ValueError('Approved inputs require a paid web order')
    recovery_only = payload.get('resume_unstarted_only') is True
    if recovery_only and (not payload.get('order_id') or not payload.get('telegram_payment_charge_id')
                          or payload.get('channel') != 'telegram' or payload.get('resume_pdf_only')):
        raise ValueError('Automatic production recovery requires an explicit paid Telegram order')
    if payload.get('resume_pdf_only') and not payload.get('order_id'):
        raise ValueError('A saved paid order is required for PDF recovery')
    # Only the legacy charge-only generation path can insert a new receipt.
    active = (checkout_registry(db) if not payload.get('order_id')
              and payload.get('telegram_payment_charge_id') else None)
    _serialize_paid_generation(db, payload)
    user = get_or_create_user(db, payload['external_user_id'], payload.get('channel', 'telegram'))

    # Every production generation requires a paid order. Telegram payment IDs
    # are trusted only through the authenticated internal bot-to-backend channel.
    order_id = payload.get('order_id')
    charge_id = payload.get('telegram_payment_charge_id')
    if not order_id and not charge_id:
        raise ValueError('Paid order is required before story generation')
    if order_id:
        paid_order = db.get(Order, order_id)
        if not paid_order:
            raise ValueError('Order must be paid before story generation')
    else:
        paid_order = db.scalar(select(Order).where(
            Order.provider == 'telegram_stars', Order.provider_payment_id == charge_id,
        ))
    if paid_order is not None:
        if paid_order.user_id != user.id or payload.get('child_id') not in (None, paid_order.child_id):
            raise ValueError('Payment belongs to another user or child')
        if paid_order.status != 'paid':
            raise ValueError('Order must be paid before story generation')
        if charge_id and paid_order.provider_payment_id != charge_id:
            raise ValueError('Payment ID does not match order')
        if paid_order.provider == 'link':
            require_verified_test_invoice(db, paid_order)
        _check_saved_choice(paid_order, payload)
        child = get_or_create_child(db, {**payload, 'child_id': paid_order.child_id}, user.id, existing_only=True)
        order_id = paid_order.id
    else:
        payload, source = prepare_choice(db, payload)
        child = get_or_create_child(db, payload, user.id)
        photo_enabled = payload.get('photo_enabled', False)
        money = Money(currency='XTR', minor_units=200 if photo_enabled else 150)
        # In migrated mode the new order, claim and assignment are one savepoint.
        # A conflicting historical ID must not leave a paid order without a receipt.
        with (db.begin_nested() if active is not None else nullcontext()):
            paid_order = Order(
                user_id=user.id, child_id=child.id,
                tariff='story_with_photo' if photo_enabled else 'story',
                amount_rub=money.minor_units,  # Legacy XTR column.
                provider='telegram_stars', status='paid',
                provider_payment_id=charge_id if active is None else None,
                meta={'currency': 'XTR', 'money_v1': money.to_metadata()},
            )
            db.add(paid_order)
            db.flush()
            if active is not None:
                _, registry = active
                conn = db.connection()
                claim_payment_identity(conn, Order.__table__, registry, order_id=paid_order.id,
                                       provider=paid_order.provider, payment_id=charge_id)
                paid_order.provider_payment_id = charge_id
                db.flush()
            order_id = paid_order.id
            if payload.get('story_mode'):
                bind_series(paid_order, source, source.Story.episode_number + 1 if source else 1)

    # Do not let a recovery-only request backfill a legacy questionnaire.
    if recovery_only and not production_recovery_eligible(db, paid_order, payload):
        raise ValueError('Order is not eligible for automatic production recovery')

    # Commit the paid receipt before expensive provider requests. Recheck ownership
    # after the transaction boundary while holding the paid-order lock.
    questionnaire = _paid_questionnaire(paid_order, child, payload)
    user_id, child_id = user.id, child.id
    paid_order = _checkpoint_paid_order(db, payload, order_id, user_id, child_id)
    # The checkpoint releases transaction locks. Re-evaluate the authoritative
    # state after reacquiring them; a stale receipt is never a spend permit.
    if recovery_only and not production_recovery_eligible(db, paid_order, payload):
        raise ValueError('Order is not eligible for automatic production recovery')

    # A paid order is an idempotency key: never create a second story for it.
    order_story = select(Story).where(Story.order_id == order_id).execution_options(populate_existing=True)
    story_for_order = _unique_story_for_paid_order(db, order_story, paid_order)
    if story_for_order is not None:
        if story_for_order.child_id != child_id:
            raise ValueError('Saved story does not belong to this paid child')
        # A concurrent importer may already be rendering the staged story.
        # Only the original claimant and timed PDF recovery should render it.
        if approved_book is not None:
            return story_for_order
        return _finish_paid_pdf(db, story_for_order, questionnaire)
    if payload.get('resume_pdf_only'):
        raise ValueError('Saved PDF inputs are unavailable')

    series = saved_series(paid_order)
    if series is None:
        # Historical receipts acquire a single source on their first recovery.
        series = bind_untracked_order(db, paid_order, {**payload, 'episode_number': questionnaire['episode_number']})
        _checkpoint_paid_order(db, payload, order_id, user_id, child_id)
        concurrent = _unique_story_for_paid_order(db, order_story, paid_order)
        if concurrent is not None:
            if concurrent.child_id != child_id:
                raise ValueError('Saved story does not belong to this paid child')
            return _finish_paid_pdf(db, concurrent, questionnaire)
    episode_number = series['episode_number']
    parent = resolved_parent(db, payload, child_id, series)
    history = series_memory.load_branch(db, payload, child_id, series['root_order_id'], parent)
    recall = series_memory.requested_history(db, payload, child_id, series['root_order_id'], parent,
                                             questionnaire['parent_note'], questionnaire['child_name'])

    style = choose_style(questionnaire['age'], questionnaire['style'])
    image_style = questionnaire['image_style']
    purpose = questionnaire['purpose']

    # Record the irreversible boundary before the first potentially billable
    # request. A started attempt without staged assets has an ambiguous cost:
    # even a duplicate paid event must not start another provider request.
    # The paid-order lock was reacquired after every earlier checkpoint.
    production = paid_order.meta if isinstance(paid_order.meta, dict) else {}
    if approved_book is not None:
        approved_book.check_order(paid_order)
    if paid_order.provider == 'link':
        if approved_book is None and get_settings().web_approved_books_dir:
            raise ValueError('Closed checkout requires approved inputs')
        mark_rub_production_started(db, paid_order)
    elif 'telegram_production_v1' in production:
        if production['telegram_production_v1'] != 'unstarted':
            raise ValueError('Production attempt requires reconciliation before retry')
        paid_order.meta = {**production, 'telegram_production_v1': 'started'}
    # Offline inputs have no provider cost. Commit the claim and staged
    # story together, so a crash before staging leaves the job retryable.
    if approved_book is None and (paid_order.provider == 'link' or 'telegram_production_v1' in production):
        paid_order = _checkpoint_paid_order(db, payload, order_id, user_id, child_id)
        concurrent = _unique_story_for_paid_order(db, order_story, paid_order)
        if concurrent is not None:
            if concurrent.child_id != child_id:
                raise ValueError('Saved story does not belong to this paid child')
            return _finish_paid_pdf(db, concurrent, questionnaire)

    story = Story(
        child_id=child.id,
        order_id=order_id,
        episode_number=episode_number,
        style=style,
        status='generating',
    )
    db.add(story)
    db.flush()

    try:
        if approved_book is not None:
            text_payload = approved_book.manuscript.model_dump(exclude={'version', 'quote_digest', 'image_sha256'})
            images_urls = approved_book.image_urls
        else:
            text_payload = generate_story_payload(
                {
                    'child_name': questionnaire['child_name'],
                    'age': questionnaire['age'],
                    'gender': questionnaire['gender'],
                    'style': questionnaire['style'],
                    'episode_number': episode_number,
                    'parent_note': questionnaire['parent_note'],
                    'story_mode': series['mode'],
                    'require_personalized_text': True,
                    'previous_story': ({'title': parent.title or '', 'story_text': parent.story_text,
                                        'next_hook': parent.next_hook or ''} if parent else None),
                    'previous_memory': parent.memory if parent and isinstance(parent.memory, dict) else {},
                    'previous_recap': parent.recap if parent and isinstance(parent.recap, list) else [],
                    'series_notes': series_memory.prompt_notes(history, purpose, recall) if parent else '',
                    'image_style': image_style,
                    'purpose': purpose,
                    'favorite_animal': questionnaire['favorite_animal'],
                    'favorite_color': questionnaire['favorite_color'],
                    'hobby': questionnaire['hobby'],
                    'favorite_place': questionnaire['favorite_place'],
                }
            )

            images_urls: list[str | None] = []
            photo_hash = None
            try:
                images_urls, photo_hash = generate_images(
                    child_name=questionnaire['child_name'],
                    age=questionnaire['age'],
                    style=style,
                    photo_base64=payload.get('photo_base64') if questionnaire['photo_enabled'] else None,
                    char_desc=text_payload.get('char_desc', ''),
                    scene_prompts=text_payload.get('image_prompts', []),
                    count=5,
                    image_style=image_style,
                )
                if photo_hash:
                    child.photo_hash = photo_hash
            except Exception as img_exc:
                raise RuntimeError('Illustration generation failed') from img_exc

        require_complete_images(images_urls)

        story.title = text_payload['title']
        story.story_text = text_payload['story_text']
        story.recap = text_payload.get('recap', [])
        story.next_hook = text_payload.get('next_hook')
        story.memory = dict(text_payload.get('memory') or {})
        history = series_memory.advance(history, story, purpose)
        story.memory = {**story.memory, series_memory.SNAPSHOT_KEY: series_memory.pack(history, story, series['root_order_id'])}
        story.images_urls = images_urls
        story.status = 'pdf_pending'
    except PersonalizedTextUnavailable:
        # The durable receipt and its source predate this transaction.
        # New invoices keep the started marker: ambiguous provider costs must
        # be reconciled before another attempt. Older orders have no marker.
        db.rollback()
        raise
    except Exception as exc:
        if approved_book is not None:
            db.rollback()
            raise
        story.status = 'failed'
        story.error_message = str(exc)
        db.commit()
        db.refresh(story)
        raise

    # Commit complete inputs before rendering. Competing replays serialize on
    # the same order. Refresh even if the session keeps objects on commit.
    _checkpoint_paid_order(db, payload, order_id, user_id, child_id)
    db.refresh(story)
    return _finish_paid_pdf(db, story, questionnaire)


def list_child_stories(db: Session, child_id: int, limit: int = 10) -> list[Story]:
    return list(
        db.scalars(
            select(Story)
            .where(Story.child_id == child_id)
            .order_by(desc(Story.episode_number))
            .limit(limit)
        )
    )
