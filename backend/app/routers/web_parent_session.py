"""Candidate: server-side parent session boundary, not an identity provider.

Only a trusted identity adapter may call the internal issue endpoint after
verifying the parent. Browser-facing requests never supply the parent subject.
No external provider is contacted by this module. Configure an exact HTTPS
origin and install the model before creating/migrating the test schema.
"""
import hashlib
import hmac
import re
import secrets
import time
from typing import Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import Integer, String, update
from sqlalchemy.orm import Mapped, Session, mapped_column

from ..db import Base, get_db
from ..config import get_settings
from .web_prepare import (FirstChildProfile, WebBootstrapRequest,
                          WebPrepareRequest, WebQuestionnaire, bootstrap_first_profile, prepare_web_order)

COOKIE = '__Host-legend-parent'
TOKEN = re.compile(r'[A-Za-z0-9_-]{43}', re.ASCII)
TTL = 3600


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
    client_request_id: str = Field(pattern=r'^[a-f0-9]{32}$')
    questionnaire: BrowserQuestionnaire

    @model_validator(mode='after')
    def source_required(self):
        if (self.story_mode == 'continue') != (self.source_story_id is not None):
            raise ValueError('Only continuation requires a source story')
        return self


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode('ascii')).hexdigest()


def _session_key(request: Request) -> str:
    token = request.cookies.get(COOKIE, '')
    if not TOKEN.fullmatch(token):
        raise HTTPException(401, 'Parent session required')
    return _digest(token)


def _subject(request: Request, db: Session) -> str:
    record = db.get(ParentSession, _session_key(request))
    if record is None or record.revoked_at is not None or record.expires_at <= int(time.time()):
        raise HTTPException(401, 'Parent session required')
    subject = record.subject
    # End the read transaction before the existing checkout/profile code takes
    # its writer lock; no untrusted identity is accepted from the browser.
    db.rollback()
    return subject


def make_parent_router(origin: str) -> APIRouter:
    parsed = urlsplit(origin)
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password
            or parsed.path or parsed.query or parsed.fragment or origin != 'https://' + parsed.netloc):
        raise ValueError('An exact HTTPS origin is required')
    router = APIRouter()

    def same_origin(request: Request):
        if request.headers.getlist('origin') != [origin]:
            raise HTTPException(403, 'Origin not allowed')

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
        token = secrets.token_urlsafe(32)
        db.add(ParentSession(digest=_digest(token), subject=payload.parent_subject,
                             expires_at=int(time.time()) + TTL))
        db.commit()
        response.set_cookie(COOKIE, token, max_age=TTL, secure=True, httponly=True,
                            samesite='strict', path='/')
        response.headers['Cache-Control'] = 'no-store'
        return {'status': 'authenticated'}

    @router.post('/api/web/first-profile', dependencies=[Depends(same_origin)])
    def profile(payload: FirstChildProfile, request: Request, response: Response,
                db: Session = Depends(get_db)):
        subject = _subject(request, db)
        result = bootstrap_first_profile(WebBootstrapRequest(parent_subject=subject, child=payload), db)
        response.headers['Cache-Control'] = 'no-store'
        return {'child_id': result['child_id']}

    @router.post('/api/web/prepare', dependencies=[Depends(same_origin)])
    def prepare(payload: BrowserOrder, request: Request, response: Response,
                db: Session = Depends(get_db)):
        subject = _subject(request, db)
        result = prepare_web_order(WebPrepareRequest(external_user_id='web:' + subject,
                                    **payload.model_dump(exclude_unset=True)), db)
        response.headers['Cache-Control'] = 'no-store'
        return result

    @router.post('/api/web/logout', dependencies=[Depends(same_origin)])
    def logout(request: Request, response: Response, db: Session = Depends(get_db)):
        db.execute(update(ParentSession).where(ParentSession.digest == _session_key(request),
                    ParentSession.revoked_at.is_(None)).values(revoked_at=int(time.time())))
        db.commit()
        response.delete_cookie(COOKIE, path='/', secure=True, httponly=True, samesite='strict')
        response.headers['Cache-Control'] = 'no-store'
        return {'status': 'signed-out'}

    return router


def make_configured_parent_router(settings):
    """Explicit activation only; never infer consent from the bot key."""
    if not settings.web_checkout_origin:
        return None
    if not settings.web_session_issuer_token or len(settings.web_session_issuer_token) < 32:
        raise ValueError('A separate parent session issuer is required')
    if (settings.backend_internal_token and hmac.compare_digest(
            settings.web_session_issuer_token.encode(), settings.backend_internal_token.encode())):
        raise ValueError('Parent session issuer must differ from bot key')
    return make_parent_router(settings.web_checkout_origin)
