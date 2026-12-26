"""Single-use access to the closed checkout, issued by an operator only.

After starting the configured service with WEB_PARENT_INVITES_ENABLED=true,
run python -m backend.app.routers.web_parent_invite in a private console.
Keep parent_subject for subsequent --subject reissues. Share only the code.
"""
import argparse
import hashlib
import json
import re
import secrets
import time

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import Integer, String, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Mapped, Session, mapped_column

from ..config import get_settings
from ..db import Base, SessionLocal, get_db
from ..models import User
from .web_parent_session import TOKEN, _issue_parent_session


class ParentInvite(Base):
    __tablename__ = 'web_parent_invites'
    subject: Mapped[str] = mapped_column(String(32), primary_key=True)
    digest: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    expires_at: Mapped[int] = mapped_column(Integer, nullable=False)
    redeemed_at: Mapped[int | None] = mapped_column(Integer, nullable=True)


def _invite_digest(code: str) -> str:
    return hashlib.sha256(b'legendkids/invite/v1\x00' + code.encode('ascii')).hexdigest()


def issue_invite(db: Session, *, subject: str | None = None, ttl_minutes: int = 30) -> dict:
    """Create a new family or replace an existing family's outstanding invitation."""
    if type(ttl_minutes) is not int or not 1 <= ttl_minutes <= 1440:
        raise ValueError('Invitation lifetime must be between 1 and 1440 minutes')
    if subject is not None and not re.fullmatch(r'[a-f0-9]{32}', subject):
        raise ValueError('Invalid parent subject')

    code = secrets.token_urlsafe(32)
    expires_at = int(time.time()) + ttl_minutes * 60
    fields = dict(digest=_invite_digest(code), expires_at=expires_at, redeemed_at=None)
    with db.begin():
        if subject is None:
            subject = secrets.token_hex(16)
            db.add(ParentInvite(subject=subject, **fields))
        else:
            changed = db.execute(update(ParentInvite).where(
                ParentInvite.subject == subject).values(**fields))
            if not changed.rowcount:
                # Families previously authenticated by the trusted adapter
                # may already have a profile but no invitation row.
                known = db.scalar(select(User.id).where(
                    User.channel == 'web', User.external_id == 'web:' + subject))
                if known is None:
                    raise ValueError('Unknown parent subject')
                db.add(ParentInvite(subject=subject, **fields))
    return {'parent_subject': subject, 'code': code, 'expires_at': expires_at}


def _invalid_code() -> HTTPException:
    return HTTPException(401, 'Invalid or expired invitation', headers={'Cache-Control': 'no-store'})


async def _read_code(request: Request) -> str:
    # Read a bounded body without reflecting the invitation in validation errors.
    types = request.headers.getlist('content-type')
    if len(types) != 1 or types[0].partition(';')[0].strip().lower() != 'application/json':
        raise HTTPException(415, 'JSON required', headers={'Cache-Control': 'no-store'})
    raw = bytearray()
    async for piece in request.stream():
        if len(raw) + len(piece) > 512:
            raise _invalid_code()
        raw.extend(piece)
    try:
        payload = json.loads(raw)
    except ValueError:
        raise _invalid_code() from None
    if not isinstance(payload, dict) or set(payload) != {'code'}:
        raise _invalid_code()
    code = payload['code']
    if not isinstance(code, str) or not TOKEN.fullmatch(code):
        raise _invalid_code()
    return code


invite_router = APIRouter()


@invite_router.post('/api/web/parent/redeem-invite')
def redeem_invitation(response: Response, code: str = Depends(_read_code),
                      db: Session = Depends(get_db)):
    now = int(time.time())
    try:
        # A concurrent request must win this same write before it gets a session.
        subject = db.scalar(update(ParentInvite).where(
            ParentInvite.digest == _invite_digest(code),
            ParentInvite.expires_at > now, ParentInvite.redeemed_at.is_(None)
        ).values(redeemed_at=now).returning(ParentInvite.subject))
        if subject is None:
            db.rollback()
            raise _invalid_code()
        _issue_parent_session(db, response, subject)
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(503, 'Sign-in unavailable', headers={'Cache-Control': 'no-store'}) from None
    return {'ok': True}


def main() -> None:
    parser = argparse.ArgumentParser(description='Issue a one-time web parent invitation')
    parser.add_argument('--subject', help='Reissue for this existing web parent')
    parser.add_argument('--ttl-minutes', type=int, default=30)
    args = parser.parse_args()
    settings = get_settings()
    if not settings.web_parent_invites_enabled or not settings.web_checkout_origin:
        parser.error('Invitations require an enabled closed checkout')
    try:
        with SessionLocal() as db:
            result = issue_invite(db, subject=args.subject, ttl_minutes=args.ttl_minutes)
    except ValueError as exc:
        parser.error(str(exc))
    except SQLAlchemyError:
        parser.error('Invitation storage unavailable. Check the service and its database.')
    print(json.dumps(result))


if __name__ == '__main__':
    main()
