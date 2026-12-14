"""Internal preparation only: no payment initiation or confirmation.

A trusted server-side web adapter must authenticate a parent before calling
this API. Never expose the internal token or accept a browser-supplied identity.
"""
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy.orm import Session

from ..db import get_db
from ..internal_auth import require_internal_token
from ..services.payment_service import ChildNotAvailable, create_order
from ..money import Money
from ..telegram_checkout_schemas import ClipSourceCode

router = APIRouter(prefix='/api/payments/web', tags=['payments'],
                   dependencies=[Depends(require_internal_token)])

ChoiceText = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=64)]


class WebQuestionnaire(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    purpose: ChoiceText
    style: ChoiceText
    image_style: ChoiceText
    parent_note: str | None = Field(default=None, max_length=1000)
    favorite_animal: str | None = Field(default=None, max_length=120)
    favorite_color: str | None = Field(default=None, max_length=50)
    hobby: str | None = Field(default=None, max_length=120)
    favorite_place: str | None = Field(default=None, max_length=120)


class WebPrepareRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    external_user_id: str = Field(min_length=1, max_length=128)
    child_id: int = Field(gt=0, le=2147483647)
    tariff: Literal['story']
    story_mode: Literal['new', 'continue']
    source_story_id: int | None = Field(default=None, gt=0, le=2147483647)
    source_code: ClipSourceCode | None = None
    client_request_id: str = Field(pattern=r'^[a-f0-9]{32}$')
    questionnaire: WebQuestionnaire

    @model_validator(mode='after')
    def source_required(self):
        if (self.story_mode == 'continue') != (self.source_story_id is not None):
            raise ValueError('Only continuation requires a source story')
        return self


@router.post('/prepare')
def prepare_web_order(payload: WebPrepareRequest, db: Session = Depends(get_db)):
    try:
        order = create_order(db, payload.external_user_id, 'web', payload.child_id,
            'story', 350, 'link', story_mode=payload.story_mode,
            source_story_id=payload.source_story_id,
            source_code=payload.source_code,
            client_request_id=payload.client_request_id,
            questionnaire=payload.questionnaire.model_dump(exclude_unset=True))
    except ChildNotAvailable:
        db.rollback()
        raise HTTPException(404, 'Child not available') from None
    except ValueError:
        db.rollback()
        raise HTTPException(409, 'Checkout request is unavailable') from None
    # No payment URL or provider secret is exposed. The legacy unsigned
    # confirmation stays disabled. A separate verified provider must bind the invoice.
    return {'order_id': order.id, 'status': order.status,
            'money': Money.from_rubles(order.amount_rub).to_metadata()}


class FirstChildProfile(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    name: Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=120)]
    age: int = Field(ge=2, le=12)
    gender: Literal['male', 'female', 'neutral']


class WebBootstrapRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    # Must be resolved from an authenticated parent session by the trusted
    # server adapter; never take this subject from a browser request body.
    parent_subject: str = Field(pattern=r'^[a-f0-9]{32}$')
    child: FirstChildProfile


@router.post('/first-profile')
def bootstrap_first_profile(payload: WebBootstrapRequest, db: Session = Depends(get_db)):
    from sqlalchemy import select
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from ..models import User, Child

    external_id = 'web:' + payload.parent_subject
    dialect = db.get_bind().dialect.name
    if dialect == 'sqlite':
        conn = db.connection()
        if conn.connection.driver_connection.in_transaction:
            raise HTTPException(503, 'Profile storage unavailable')
        conn.exec_driver_sql('BEGIN IMMEDIATE')
        insert = sqlite_insert
    elif dialect == 'postgresql':
        insert = pg_insert
    else:
        raise HTTPException(503, 'Profile storage unavailable')
    try:
        db.execute(insert(User).values(external_id=external_id, channel='web')
                   .on_conflict_do_nothing(index_elements=['external_id']))
        user = db.scalar(select(User).where(User.external_id == external_id).with_for_update())
        if user is None or user.channel != 'web':
            raise HTTPException(409, 'Profile unavailable')
        children = db.scalars(select(Child).where(Child.user_id == user.id).limit(2)).all()
        profile = payload.child.model_dump()
        if children:
            if len(children) != 1 or any(getattr(children[0], k) != v for k,v in profile.items()):
                # This endpoint is only for the first profile. Do not silently
                # overwrite a family profile or guess which child was intended.
                raise HTTPException(409, 'Select an existing profile')
            child = children[0]
        else:
            child = Child(user_id=user.id, **profile)
            db.add(child)
            db.flush()
        result = {'external_user_id': external_id, 'child_id': child.id}
        db.commit()
        return result
    except Exception:
        db.rollback()
        raise
