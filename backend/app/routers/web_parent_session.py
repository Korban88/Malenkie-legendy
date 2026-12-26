"""Server-side parent session boundary for the closed checkout.

The internal issuer authenticates a verified parent. An optional private
invitation can issue the same session without exposing a parent subject.
External provider access is restricted to explicitly configured test checkout. Configure an exact HTTPS
origin and install the model before creating/migrating the test schema.
"""
import hashlib
import hmac
import re
import secrets
import time
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Integer, String, select, update
from sqlalchemy.orm import Mapped, Session, mapped_column

from ..db import Base, get_db
from ..config import get_settings
from ..telegram_checkout_schemas import ClipSourceCode
from .web_prepare import (FirstChildProfile, WebBootstrapRequest,
                          WebPrepareRequest, WebQuestionnaire, bootstrap_first_profile, prepare_web_order)

COOKIE = '__Host-legend-parent'
TOKEN = re.compile(r'[A-Za-z0-9_-]{43}', re.ASCII)
TTL = 3600
FORM_GENERATION_HEADER = 'x-legend-session-generation'
FORM_GENERATION_DOMAIN = b'legendkids/form-session/v1\x00'


CLOSED_CHECKOUT_PAGE = Path(__file__).resolve().parents[3] / 'prototype' / 'closed-checkout.html'


def _closed_checkout_page() -> Response:
    """Inert return shell; all family data and actions require the parent cookie."""
    try:
        content = CLOSED_CHECKOUT_PAGE.read_bytes()
    except OSError:
        raise HTTPException(503, 'Closed checkout page unavailable',
                            headers={'Cache-Control': 'no-store'}) from None
    return Response(content, media_type='text/html', headers={
        'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff',
        'Referrer-Policy': 'no-referrer', 'X-Frame-Options': 'DENY',
    })


class ParentSession(Base):
    __tablename__ = 'web_parent_sessions'
    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    subject: Mapped[str] = mapped_column(String(32), nullable=False)
    expires_at: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    revoked_at: Mapped[int | None] = mapped_column(Integer, nullable=True)


class VerifiedSubject(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    parent_subject: str = Field(pattern=r'^[a-f0-9]{32}$')


# Keep the six public goals aligned with editorial_review.PURPOSES. An unknown
# goal cannot produce the required editorial card, so reject it before saving
# a payable order. The internal preparation contract is not exposed here.
class BrowserQuestionnaire(WebQuestionnaire):
    purpose: Literal['brave', 'fear', 'creativity', 'friendship', 'confidence', 'bedtime']
    # Match the product text and image provider contracts. Unknown genre codes
    # lose their literary guide; unknown image codes silently fall back to watercolor.
    style: Literal['auto', 'tender', 'magical', 'magic', 'adventure', 'nature', 'space', 'epic']
    image_style: Literal['watercolor', 'ghibli', 'soviet', 'pixar', 'cartoon', 'storybook', 'disney']


# Explicit allowlist keeps future internal fields out of browser input.
class BrowserOrder(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    child_id: int = Field(gt=0, le=2147483647)
    tariff: Literal['story']
    story_mode: Literal['new', 'continue']
    source_story_id: int | None = Field(default=None, gt=0, le=2147483647)
    source_code: ClipSourceCode | None = None
    client_request_id: str = Field(pattern=r'^[a-f0-9]{32}$')
    questionnaire: BrowserQuestionnaire

    @model_validator(mode='after')
    def source_required(self):
        if (self.story_mode == 'continue') != (self.source_story_id is not None):
            raise ValueError('Only continuation requires a source story')
        return self


class BrowserProfiles(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    after_child_id: int | None = Field(default=None, gt=0, le=2147483647)


def _owned_profiles(payload: BrowserProfiles, subject: str, db: Session) -> dict:
    from ..models import Child, User

    page_size = 20
    query = select(Child.id, Child.name, Child.age, Child.gender).join(
        User, Child.user_id == User.id).where(
        User.external_id == 'web:' + subject, User.channel == 'web')
    if payload.after_child_id is not None:
        query = query.where(Child.id > payload.after_child_id)
    try:
        rows = db.execute(query.order_by(Child.id).limit(page_size + 1)).all()
        profiles = [{'child_id': row.id, 'name': row.name, 'age': row.age,
                     'gender': row.gender} for row in rows[:page_size]]
        return {'profiles': profiles,
                'next_after_child_id': profiles[-1]['child_id'] if len(rows) > page_size else None}
    finally:
        db.rollback()


class BrowserBooks(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    child_id: int = Field(gt=0, le=2147483647)
    after_story_id: int | None = Field(default=None, gt=0, le=2147483647)


def _has_single_web_order_story(db: Session, order_id: int, story_id: int) -> bool:
    from ..models import Story

    # Include every saved version, even failed or mismatched-child rows.
    # The caller already holds the Order lock; never pick a winner silently.
    ids = db.scalars(select(Story.id).where(Story.order_id == order_id).limit(2)).all()
    return ids == [story_id]


def _owned_books(payload: BrowserBooks, subject: str, db: Session) -> dict:
    from ..book_release import require_complete_pdf
    from ..models import Child, Order, Story, User
    from ..services.web_test_invoice import require_verified_test_invoice

    # Bound the number of potentially expensive PDF checks per request. The
    # cursor advances over candidates, including unavailable books.
    page_size = 5
    query = select(Story, Order).join(Order, Story.order_id == Order.id).join(
        Child, Story.child_id == Child.id).join(User, Order.user_id == User.id).where(
        User.external_id == 'web:' + subject, User.channel == 'web',
        Child.user_id == User.id, Order.child_id == Child.id,
        Story.child_id == payload.child_id, Order.provider == 'link',
        Order.tariff == 'story', Order.status == 'paid', Story.status == 'ready',
        Story.pdf_url != '', Order.provider_payment_id != '')
    if payload.after_story_id is not None:
        query = query.where(Story.id > payload.after_story_id)
    try:
        rows = db.execute(query.order_by(Story.id).limit(page_size + 1)
                          .with_for_update(of=Order).execution_options(populate_existing=True)).all()
        books = []
        for story, order in rows[:page_size]:
            if not _has_single_web_order_story(db, order.id, story.id):
                continue
            try:
                require_verified_test_invoice(db, order)
            except ValueError:
                continue
            try:
                require_complete_pdf(story.pdf_url)
            except Exception:
                continue
            books.append({'story_id': story.id, 'order_id': order.id,
                          'title': story.title or '', 'episode_number': story.episode_number,
                          'can_continue': bool((story.story_text or '').strip())})
        return {'books': books, 'next_after_story_id': rows[page_size - 1][0].id
                if len(rows) > page_size else None}
    finally:
        db.rollback()


class BrowserSessionStatus(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    order_id: int | None = Field(default=None, gt=0, le=2147483647)
    client_request_id: str | None = Field(default=None, pattern=r'^[a-f0-9]{32}$')

    @model_validator(mode='after')
    def one_lookup(self):
        if self.order_id is not None and self.client_request_id is not None:
            raise ValueError('Choose one order lookup')
        return self


def _owned_order_status(payload: BrowserSessionStatus, subject: str, db: Session) -> dict:
    """Recover a committed checkout without replaying the family questionnaire."""
    from ..models import Child, Order, User
    from ..money import Money
    from ..services.payment_service import prepared_input_digest

    result = {'status': 'authenticated'}
    if payload.order_id is None and payload.client_request_id is None:
        return result
    query = select(Order).join(User, Order.user_id == User.id).join(
        Child, Order.child_id == Child.id).where(
        User.external_id == 'web:' + subject, User.channel == 'web',
        Child.user_id == User.id, Order.provider == 'link', Order.tariff == 'story')
    if payload.order_id is not None:
        query = query.where(Order.id == payload.order_id)
    else:
        query = query.where(Order.meta['web_checkout_v1']['client_request_id'].as_string() == payload.client_request_id)
    try:
        rows = db.scalars(query.limit(2)).all()
        if not rows:
            if payload.client_request_id is not None:
                return result
            raise HTTPException(404, 'Order unavailable', headers={'Cache-Control': 'no-store'})
        if len(rows) != 1:
            raise ValueError('Ambiguous checkout')
        order = rows[0]
        meta = order.meta
        bound = (order.provider_payment_id is not None
                 or isinstance(meta, dict) and 'yookassa_test_invoice_v1' in meta)
        # A committed but still unbound order needs the same protected readback
        # whether the tab retained the order ID or only its request ID.
        recover_checkout = (payload.client_request_id is not None
                            or order.status == 'created' and not bound)
        if recover_checkout and order.status == 'created':
            if not isinstance(meta, dict):
                raise ValueError('Prepared checkout unavailable')
            expected = meta.get('prepared_input_v1')
            actual = prepared_input_digest(order.meta, order_id=order.id,
                owner_id=order.user_id, child_id=order.child_id, tariff=order.tariff,
                amount_rub=order.amount_rub, provider=order.provider)
            if expected != actual:
                raise ValueError('Prepared checkout integrity mismatch')
        money = Money.from_rubles(order.amount_rub).to_metadata()
        result = {**result, 'order_id': order.id, 'money': money}
        # A returning tab may know the order ID but have no local payment state.
        # Show a settled order without reopening the invoice or returning the form.
        if recover_checkout or order.status in ('paid', 'refunded'):
            result['checkout_status'] = order.status
        if recover_checkout:
            if order.status == 'created' and not bound:
                # Only the owned, integrity-checked production snapshot.
                snapshot = order.meta.get('questionnaire_v1')
                if not isinstance(snapshot, dict) or snapshot.get('version') != 1:
                    raise ValueError('Prepared questionnaire unavailable')
                fields = ('child_name', 'age', 'gender', 'purpose', 'style', 'image_style',
                          'favorite_animal', 'favorite_color', 'hobby', 'favorite_place', 'parent_note')
                result['checkout_questionnaire'] = {key: snapshot.get(key) for key in fields}
                result['checkout_digest'] = actual
            elif order.status == 'created' and bound:
                # Request-ID recovery still needs the original choice, but an
                # already bound invoice needs no fresh questionnaire confirmation.
                result['checkout_invoice_bound'] = True
            # The browser must compare the committed choice with its pending
            # session-bound digest before accepting a recovered quote.
            from ..services.story_lineage import saved_series
            series = saved_series(order)
            if series is not None:
                result['checkout_choice'] = {
                    'child_id': order.child_id, 'story_mode': series['mode'],
                    'source_story_id': series.get('parent_story_id'),
                }
        return result
    except (ValueError, TypeError):
        raise HTTPException(409, 'Order unavailable', headers={'Cache-Control': 'no-store'}) from None
    finally:
        db.rollback()


class BrowserConfirmation(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    order_id: int = Field(gt=0, le=2147483647)


class BrowserInvoiceOpen(BrowserConfirmation):
    checkout_digest: str | None = Field(default=None, pattern=r'^[a-f0-9]{64}$')


class BrowserInvoiceRetry(BrowserConfirmation):
    checkout_digest: str = Field(pattern=r'^[a-f0-9]{64}$')
    canceled_payment_id: str = Field(pattern=r'^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$')


def _confirm_owned_test_payment(payload: BrowserConfirmation, subject: str,
                                db: Session, settings, *, test_generate=None) -> dict:
    """Browser may request readback, never supply provider identity or price."""
    from ..models import Child, Order, User
    from ..services.web_test_invoice import confirm_test_invoice
    from ..services.yookassa_test_readback import VerifiedFullTestRefund, VerifiedTestCancellation

    if (not settings.web_yookassa_test_readback_enabled
            or not re.fullmatch(r'[0-9]{1,32}', settings.web_yookassa_test_account_id)
            or not settings.web_yookassa_test_secret):
        raise HTTPException(503, 'Test payment verification unavailable')
    owned = db.execute(select(Order.user_id, Order.status).join(
        User, Order.user_id == User.id).join(Child, Order.child_id == Child.id).where(
        Order.id == payload.order_id, User.external_id == 'web:' + subject,
        User.channel == 'web', Child.user_id == User.id,
        Order.provider == 'link', Order.tariff == 'story')).one_or_none()
    if owned is None:
        db.rollback()
        raise HTTPException(404, 'Order unavailable')
    owner_id, status = owned
    db.rollback()  # The readback service requires a fresh dedicated transaction.
    if status == 'refunded':
        return {'order_id': payload.order_id, 'status': 'refunded'}
    try:
        confirm_test_invoice(db, order_id=payload.order_id, owner_id=owner_id,
            account_id=settings.web_yookassa_test_account_id,
            secret=settings.web_yookassa_test_secret)
    except VerifiedFullTestRefund:
        return {'order_id': payload.order_id, 'status': 'refunded'}
    except VerifiedTestCancellation as exc:
        # The service commits verified cancellation before raising this evidence.
        # This is not a receipt or permission to create another payment.
        evidence = exc.cancellation
        return {'order_id': payload.order_id, 'status': 'canceled',
                'canceled_payment_id': evidence.payment_id,
                'checkout_digest': evidence.quote_digest}
    except ValueError:
        raise HTTPException(409, 'Test payment not verified') from None
    # Only an explicitly injected isolated executor may run here. The normal
    # configured router has no executor and cannot start paid providers.
    if test_generate is not None:
        from ..services.story_service import dispatch_verified_web_order
        try:
            dispatch_verified_web_order(db, order_id=payload.order_id,
                                        owner_id=owner_id, generate=test_generate)
        except Exception:
            db.rollback()
            # Payment was committed before dispatch. Retry/recovery must not
            # create another invoice or bypass the production claim.
            raise HTTPException(503, 'Paid order production unavailable',
                                headers={'Cache-Control': 'no-store'}) from None
    return {'order_id': payload.order_id, 'status': 'paid'}


def _open_owned_test_invoice(payload: BrowserInvoiceOpen | BrowserInvoiceRetry, subject: str,
                             db: Session, settings, origin: str, *,
                             confirmation_generation: str, require_active_session,
                             retry_canceled_payment_id: str | None = None) -> dict:
    """Open or recover a test invoice using only trusted server parameters."""
    from ..models import Child, Order, User
    from ..services.yookassa_test_creation import (
        create_reserved_test_invoice, resume_bound_test_invoice,
    )
    from ..services.yookassa_test_transport import TestShopTransport

    if (not settings.web_yookassa_test_creation_enabled
            or not settings.web_yookassa_test_readback_enabled):
        raise HTTPException(503, 'Test checkout unavailable')
    try:
        transport = TestShopTransport(enabled=True,
            account_id=settings.web_yookassa_test_account_id,
            secret=settings.web_yookassa_test_secret)
    except ValueError:
        raise HTTPException(503, 'Test checkout unavailable') from None
    order = db.scalar(select(Order).join(User, Order.user_id == User.id)
        .join(Child, Order.child_id == Child.id).where(
            Order.id == payload.order_id, User.external_id == 'web:' + subject,
            User.channel == 'web', Child.user_id == User.id,
            Order.provider == 'link', Order.tariff == 'story'))
    if order is None:
        db.rollback()
        raise HTTPException(404, 'Order unavailable')
    owner_id, status = order.user_id, order.status
    meta = order.meta
    digest = meta.get('prepared_input_v1') if isinstance(meta, dict) else None
    bound = (order.provider_payment_id is not None
             or isinstance(meta, dict) and 'yookassa_test_invoice_v1' in meta)
    db.rollback()
    if retry_canceled_payment_id is not None and (status != 'created' or not bound):
        raise HTTPException(409, 'Test invoice requires reconciliation')
    if status == 'refunded':
        return {'order_id': payload.order_id, 'status': 'refunded'}
    if status not in ('created', 'paid') or (status == 'paid' and not bound):
        raise HTTPException(409, 'Test invoice requires reconciliation')
    args = dict(order_id=payload.order_id, owner_id=owner_id,
                account_id=settings.web_yookassa_test_account_id, quote_digest=digest)
    try:
        if bound and retry_canceled_payment_id is None:
            invoice = resume_bound_test_invoice(db, **args,
                get_test_payment=transport.get_test_payment)
        else:
            # The digest must come from the parent's confirmed snapshot.
            # Reservation rechecks both digests under its writer lock.
            if payload.checkout_digest is None:
                raise ValueError('Explicit checkout confirmation required')
            retry = ({'retry_canceled_payment_id': retry_canceled_payment_id}
                     if retry_canceled_payment_id is not None else {})
            invoice = create_reserved_test_invoice(db, **args,
                return_url=origin + '/', post_test_payment=transport.post_test_payment,
                confirmed_quote_digest=payload.checkout_digest,
                confirmation_generation=confirmation_generation,
                require_active_session=require_active_session, **retry)
    except ValueError:
        raise HTTPException(409, 'Test invoice requires reconciliation') from None
    result = {'order_id': payload.order_id, 'status': 'verification_required'}
    if invoice.confirmation_url is not None:
        result.update(status='payment_required', payment_url=invoice.confirmation_url)
    return result


def _download_owned_test_book(payload: BrowserConfirmation, subject: str,
                              db: Session, settings) -> Response:
    """Return only the paid parent's ready book, never a storage URL."""
    from ..book_release import require_complete_pdf
    from ..models import Child, Order, Story, User
    from ..private_media import locate_media
    from ..services.web_test_invoice import require_verified_test_invoice

    rows = db.execute(select(Story, Order).join(Order, Story.order_id == Order.id)
        .join(Child, Story.child_id == Child.id)
        .join(User, Order.user_id == User.id).where(
            Order.id == payload.order_id, User.external_id == 'web:' + subject,
            User.channel == 'web', Child.user_id == User.id, Order.child_id == Child.id,
            Order.provider == 'link', Order.tariff == 'story', Order.status == 'paid',
            Story.status == 'ready', Story.pdf_url != '').limit(2).with_for_update(of=Order)
        .execution_options(populate_existing=True)).all()
    if len(rows) != 1:
        db.rollback()
        raise HTTPException(404, 'Book unavailable')
    story, order = rows[0]
    if not _has_single_web_order_story(db, order.id, story.id):
        db.rollback()
        raise HTTPException(404, 'Book unavailable')
    try:
        require_verified_test_invoice(db, order)
    except ValueError:
        db.rollback()
        raise HTTPException(404, 'Book unavailable') from None
    try:
        digest = require_complete_pdf(story.pdf_url)
        filename = urlsplit(story.pdf_url).path.rsplit('/', 1)[-1]
        path = locate_media(settings.stories_dir, filename, kind='stories')
        with path.open('rb') as source:
            content = source.read(30 * 1024 * 1024 + 1)
        if (len(content) > 30 * 1024 * 1024
                or not hmac.compare_digest(hashlib.sha256(content).hexdigest(), digest)):
            raise ValueError('PDF changed during validation')
    except Exception:
        # Only the file validation boundary is isolated; database errors above
        # must not be disguised as an absent book.
        db.rollback()
        raise HTTPException(404, 'Book unavailable') from None
    db.rollback()
    return Response(content, media_type='application/pdf', headers={
        'Cache-Control': 'private, no-store', 'Content-Disposition': 'attachment; filename="legendkids.pdf"',
        'X-Content-Type-Options': 'nosniff',
    })


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode('ascii')).hexdigest()


def _session_key(request: Request) -> str:
    token = request.cookies.get(COOKIE, '')
    if not TOKEN.fullmatch(token):
        raise HTTPException(401, 'Parent session required')
    return _digest(token)


def _form_generation(session_key: str) -> str:
    """Domain-separated public correlation marker; never accepted as a credential."""
    return hashlib.sha256(FORM_GENERATION_DOMAIN + session_key.encode('ascii')).hexdigest()


def _subject(request: Request, db: Session, *, bind_form: bool = False) -> str:
    session_key = _session_key(request)
    record = db.get(ParentSession, session_key)
    if record is None or record.revoked_at is not None or record.expires_at <= int(time.time()):
        raise HTTPException(401, 'Parent session required')
    if bind_form:
        supplied = request.headers.getlist(FORM_GENERATION_HEADER)
        if (len(supplied) != 1
                or not re.fullmatch(r'[a-f0-9]{64}', supplied[0], re.ASCII)
                or not hmac.compare_digest(supplied[0], _form_generation(session_key))):
            db.rollback()
            raise HTTPException(401, 'Parent session changed',
                                headers={'Cache-Control': 'no-store'})
    subject = record.subject
    # End the read transaction before the existing checkout/profile code takes
    # its writer lock; no untrusted identity is accepted from the browser.
    db.rollback()
    return subject


def _require_active_session_for_reservation(db: Session, session_key: str, subject: str) -> None:
    """Lock the parent session inside the invoice reservation transaction."""
    record = db.scalar(select(ParentSession).where(ParentSession.digest == session_key)
        .with_for_update().execution_options(populate_existing=True))
    if (record is None or record.subject != subject or record.revoked_at is not None
            or record.expires_at <= int(time.time())):
        raise HTTPException(401, 'Parent session required',
                            headers={'Cache-Control': 'no-store'})


def _issue_parent_session(db: Session, response: Response, subject: str) -> None:
    """Commit any single-use claim and its session together before setting the cookie."""
    token = secrets.token_urlsafe(32)
    db.add(ParentSession(digest=_digest(token), subject=subject, expires_at=int(time.time()) + TTL))
    db.commit()
    response.set_cookie(COOKIE, token, max_age=TTL, secure=True, httponly=True,
                        samesite='strict', path='/')
    response.headers['Cache-Control'] = 'no-store'


def make_parent_router(origin: str, *, test_generate=None, enable_invites=False) -> APIRouter:
    """Optional trusted executor for isolated integration tests only."""
    parsed = urlsplit(origin)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
            or parsed.path or parsed.query or parsed.fragment or origin != 'https://' + parsed.netloc):
        raise ValueError('An exact HTTPS origin is required')
    router = APIRouter()
    # The payment return URL is the existing origin root. Its first cross-site
    # navigation may omit a SameSite=Strict cookie. Serve only the inert shell;
    # the subsequent same-origin API requests still require a trusted session.
    router.add_api_route('/', _closed_checkout_page, methods=['GET'], include_in_schema=False)

    def same_origin(request: Request):
        if request.headers.getlist('origin') != [origin]:
            raise HTTPException(403, 'Origin not allowed', headers={'Cache-Control': 'no-store'})

    if enable_invites:
        from .web_parent_invite import invite_router
        router.include_router(invite_router, dependencies=[Depends(same_origin)])

    def require_session_issuer(request: Request):
        settings = get_settings()
        expected = getattr(settings, 'web_session_issuer_token', '')
        bot_key = settings.backend_internal_token
        # An IdP adapter is a different trust boundary from the Telegram bot.
        # Even an accidentally reused key must not enable session issuance.
        if (not expected or len(expected) < 32 or
                (bot_key and hmac.compare_digest(expected.encode(), bot_key.encode()))):
            raise HTTPException(503, 'Parent session issuer is not configured')
        supplied = request.headers.getlist('x-legend-web-issuer-key')
        if len(supplied) != 1 or not hmac.compare_digest(supplied[0].encode(), expected.encode()):
            raise HTTPException(401, 'Unauthorized')

    @router.post('/api/internal/web/parent-session', dependencies=[Depends(require_session_issuer)])
    def issue(payload: VerifiedSubject, response: Response, db: Session = Depends(get_db)):
        _issue_parent_session(db, response, payload.parent_subject)
        return {'status': 'authenticated'}

    @router.post('/api/web/session-status', dependencies=[Depends(same_origin)])
    def session_status(payload: BrowserSessionStatus, request: Request, response: Response,
                       db: Session = Depends(get_db)):
        try:
            subject = _subject(request, db)
        except HTTPException as exc:
            if enable_invites and exc.status_code == 401:
                exc.headers = {'Cache-Control': 'no-store', 'X-Legend-Invite-Enabled': '1'}
            raise
        result = _owned_order_status(payload, subject, db)
        response.headers[FORM_GENERATION_HEADER] = _form_generation(_session_key(request))
        response.headers['Cache-Control'] = 'no-store'
        return result

    @router.post('/api/web/profiles', dependencies=[Depends(same_origin)])
    def profiles(payload: BrowserProfiles, request: Request, response: Response,
                 db: Session = Depends(get_db)):
        result = _owned_profiles(payload, _subject(request, db, bind_form=True), db)
        response.headers['Cache-Control'] = 'private, no-store'
        return result

    @router.post('/api/web/books', dependencies=[Depends(same_origin)])
    def books(payload: BrowserBooks, request: Request, response: Response,
              db: Session = Depends(get_db)):
        result = _owned_books(payload, _subject(request, db, bind_form=True), db)
        response.headers['Cache-Control'] = 'private, no-store'
        return result

    @router.post('/api/web/first-profile', dependencies=[Depends(same_origin)])
    def profile(payload: FirstChildProfile, request: Request, response: Response,
                db: Session = Depends(get_db)):
        subject = _subject(request, db, bind_form=True)
        result = bootstrap_first_profile(WebBootstrapRequest(parent_subject=subject, child=payload), db)
        response.headers['Cache-Control'] = 'no-store'
        return {'child_id': result['child_id']}

    @router.post('/api/web/prepare', dependencies=[Depends(same_origin)])
    def prepare(payload: BrowserOrder, request: Request, response: Response,
                db: Session = Depends(get_db)):
        subject = _subject(request, db, bind_form=True)
        result = prepare_web_order(WebPrepareRequest(external_user_id='web:' + subject,
                                    **payload.model_dump(exclude_unset=True)), db)
        # Return the same integrity-checked, owned snapshot on a normal prepare
        # as on recovery. Keep the internal prepare API and its status intact.
        if result['status'] == 'created':
            snapshot = _owned_order_status(BrowserSessionStatus(order_id=result['order_id']), subject, db)
            if 'checkout_digest' in snapshot:
                if 'checkout_choice' not in snapshot:
                    raise HTTPException(409, 'Order unavailable', headers={'Cache-Control': 'no-store'})
                result.update({key: snapshot[key] for key in (
                    'checkout_status', 'checkout_questionnaire', 'checkout_choice', 'checkout_digest')})
        response.headers['Cache-Control'] = 'private, no-store'
        return result

    @router.post('/api/web/open-test-invoice', dependencies=[Depends(same_origin)])
    def open_invoice(payload: BrowserInvoiceOpen, request: Request, response: Response,
                     db: Session = Depends(get_db)):
        subject = _subject(request, db, bind_form=True)
        session_key = _session_key(request)
        result = _open_owned_test_invoice(payload, subject, db, get_settings(), origin,
            confirmation_generation=_form_generation(session_key),
            require_active_session=lambda active_db: _require_active_session_for_reservation(
                active_db, session_key, subject))
        response.headers['Cache-Control'] = 'no-store'
        return result

    @router.post('/api/web/retry-test-invoice', dependencies=[Depends(same_origin)])
    def retry_invoice(payload: BrowserInvoiceRetry, request: Request, response: Response,
                      db: Session = Depends(get_db)):
        subject = _subject(request, db, bind_form=True)
        session_key = _session_key(request)
        result = _open_owned_test_invoice(payload, subject, db, get_settings(), origin,
            confirmation_generation=_form_generation(session_key),
            require_active_session=lambda active_db: _require_active_session_for_reservation(
                active_db, session_key, subject),
            retry_canceled_payment_id=payload.canceled_payment_id)
        response.headers['Cache-Control'] = 'no-store'
        return result

    @router.post('/api/web/confirm-test-payment', dependencies=[Depends(same_origin)])
    def confirm_payment(payload: BrowserConfirmation, request: Request, response: Response,
                        db: Session = Depends(get_db)):
        subject = _subject(request, db)
        result = _confirm_owned_test_payment(payload, subject, db, get_settings(),
                                             test_generate=test_generate)
        response.headers['Cache-Control'] = 'no-store'
        return result

    @router.post('/api/web/download-book', dependencies=[Depends(same_origin)])
    def download_book(payload: BrowserConfirmation, request: Request,
                      db: Session = Depends(get_db)):
        return _download_owned_test_book(payload, _subject(request, db), db, get_settings())

    @router.post('/api/web/logout', dependencies=[Depends(same_origin)])
    def logout(request: Request, response: Response, db: Session = Depends(get_db)):
        session_key = _session_key(request)
        supplied = request.headers.getlist('x-legend-session-generation')
        if (len(supplied) != 1
                or not re.fullmatch(r'[a-f0-9]{64}', supplied[0], re.ASCII)
                or not hmac.compare_digest(supplied[0], _form_generation(session_key))):
            raise HTTPException(409, 'Parent session changed', headers={'Cache-Control': 'no-store'})
        db.execute(update(ParentSession).where(ParentSession.digest == session_key,
                    ParentSession.revoked_at.is_(None)).values(revoked_at=int(time.time())))
        db.commit()
        # Never clear the shared cookie in an asynchronous response: it may now
        # contain a newer login. Revocation is authoritative; expiry/reissue clears it.
        response.headers['Cache-Control'] = 'no-store'
        return {'status': 'signed-out'}

    return router


def _require_separate_parent_issuer(settings):
    if not settings.web_session_issuer_token or len(settings.web_session_issuer_token) < 32:
        raise ValueError('A separate parent session issuer is required')
    if (settings.backend_internal_token and hmac.compare_digest(
            settings.web_session_issuer_token.encode(), settings.backend_internal_token.encode())):
        raise ValueError('Parent session issuer must differ from bot key')


def _require_isolated_test_executor(settings, test_generate):
    origin = settings.web_checkout_origin or ''
    parsed = urlsplit(origin)
    if (not callable(test_generate) or parsed.scheme != 'https'
            or not (parsed.hostname or '').endswith('.invalid')
            or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment
            or origin != 'https://' + parsed.netloc
            or not settings.web_yookassa_test_creation_enabled
            or not settings.web_yookassa_test_readback_enabled):
        raise ValueError('Synthetic executor requires an isolated test checkout')


def recover_isolated_web_order(settings, session_factory, *, order_id: int,
                               owner_id: int, test_generate) -> bool:
    """One explicitly scoped test recovery tick, independent of browser sessions.

    No default executor, order discovery, HTTP route, or startup registration.
    The isolated caller must supply a synthetic executor and an owned test order.
    Never use a paid provider here. The existing dispatcher validates the durable
    receipt and the generator enforces its single-attempt claim.
    """
    _require_separate_parent_issuer(settings)
    _require_isolated_test_executor(settings, test_generate)
    from ..services.story_service import dispatch_verified_web_order
    with session_factory() as db:
        return dispatch_verified_web_order(db, order_id=order_id, owner_id=owner_id,
                                           generate=test_generate)


def make_configured_parent_router(settings, *, test_generate=None):
    """Explicit activation; a synthetic executor is an in-process test seam only."""
    if not settings.web_checkout_origin:
        if test_generate is not None:
            raise ValueError('Synthetic executor requires a closed test origin')
        return None
    _require_separate_parent_issuer(settings)
    options = {}
    if getattr(settings, 'web_parent_invites_enabled', False) is True:
        options['enable_invites'] = True
    if test_generate is not None:
        _require_isolated_test_executor(settings, test_generate)
        options['test_generate'] = test_generate
    return make_parent_router(settings.web_checkout_origin, **options)
