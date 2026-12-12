from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.orm import Session

from ..db import get_db
from ..schemas import StoryChoice
from ..internal_auth import require_internal_token
from ..services.payment_service import ChildNotAvailable, confirm_order, create_order
from ..services.telegram_library import find_book, find_profile, list_books
from ..services.telegram_checkout import (
    accept_telegram_receipt,
    check_telegram_invoice,
    create_telegram_invoice,
    record_confirmed_telegram_refund,
)
from ..telegram_checkout_schemas import (
    Identifier,
    TelegramCheckoutCheck,
    TelegramInvoiceCreate,
    TelegramInvoiceResponse,
    TelegramPrecheckoutResponse,
    TelegramReceiptCreate,
    TelegramReceiptResponse,
    TelegramRefundResponse,
)

router = APIRouter(prefix='/api/payments', tags=['payments'], dependencies=[Depends(require_internal_token)])


class OrderCreateRequest(StoryChoice):
    external_user_id: str
    channel: str = 'telegram'
    child_id: int
    tariff: str = Field(pattern='^(story|story_with_photo)$')
    provider: str = Field(pattern='^(telegram|link)$')
    source_code: str | None = Field(default=None, strict=True, pattern=r'^clip_0[1-3][ab]$')
    utm_content: str | None = Field(default=None, strict=True, pattern=r'^clip_0[1-3][ab]$')
    client_request_id: str | None = Field(default=None, strict=True, pattern=r'^[a-f0-9]{32}$')

    @model_validator(mode='after')
    def normalize_attribution(self):
        if self.source_code and self.utm_content and self.source_code != self.utm_content:
            raise ValueError('Conflicting source codes')
        self.source_code = self.source_code or self.utm_content
        return self


class OrderConfirmRequest(BaseModel):
    provider_payment_id: str | None = None


class TelegramLibraryReader(BaseModel):
    external_user_id: Identifier


class TelegramLibraryPage(TelegramLibraryReader):
    before_story_id: int | None = Field(default=None, strict=True, gt=0, le=2147483647)
    include_profile: bool = Field(default=False, strict=True)


@router.post('/telegram/library')
def telegram_library(payload: TelegramLibraryPage, db: Session = Depends(get_db)):
    return list_books(db, payload.external_user_id, payload.before_story_id, include_profile=payload.include_profile)


@router.post('/telegram/library/{story_id}')
def telegram_library_book(story_id: int, payload: TelegramLibraryReader, db: Session = Depends(get_db)):
    if 0 < story_id <= 2147483647:
        book = find_book(db, payload.external_user_id, story_id)
        if book is not None:
            return book
    raise HTTPException(status_code=404, detail='Book not available')


@router.post('/telegram/library/{story_id}/profile')
def telegram_book_profile(story_id: int, payload: TelegramLibraryReader, db: Session = Depends(get_db)):
    if 0 < story_id <= 2147483647:
        profile = find_profile(db, payload.external_user_id, story_id)
        if profile is not None:
            return profile
    raise HTTPException(status_code=404, detail='Book not available')


@router.post('/telegram/invoices', response_model=TelegramInvoiceResponse)
def create_telegram_invoice_endpoint(payload: TelegramInvoiceCreate, db: Session = Depends(get_db)):
    try:
        return create_telegram_invoice(db, payload.model_dump(exclude_unset=True))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail='Invoice request is invalid') from exc


@router.post('/telegram/precheckout', response_model=TelegramPrecheckoutResponse)
def check_telegram_invoice_endpoint(payload: TelegramCheckoutCheck, db: Session = Depends(get_db)):
    try:
        return check_telegram_invoice(db, payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail='Invoice or payment details do not match') from exc


@router.post('/telegram/receipts', response_model=TelegramReceiptResponse)
def accept_telegram_receipt_endpoint(payload: TelegramReceiptCreate, db: Session = Depends(get_db)):
    try:
        return accept_telegram_receipt(db, payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail='Invoice or payment details do not match') from exc


@router.post('/telegram/refund-receipts', response_model=TelegramRefundResponse)
def record_telegram_refund_endpoint(payload: TelegramReceiptCreate, db: Session = Depends(get_db)):
    # Trusted bot-to-backend receipt only. This endpoint never initiates a refund.
    try:
        return record_confirmed_telegram_refund(db, payload.model_dump())
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail='Refund or payment details do not match') from exc


@router.post('/orders')
def create_order_endpoint(payload: OrderCreateRequest, db: Session = Depends(get_db)):
    amount = 350 if payload.tariff == 'story' else 500
    try:
        order = create_order(
            db,
            external_user_id=payload.external_user_id,
            channel=payload.channel,
            child_id=payload.child_id,
            tariff=payload.tariff,
            amount_rub=amount,
            provider=payload.provider,
            story_mode=payload.story_mode,
            source_story_id=payload.source_story_id,
            source_code=payload.source_code,
            client_request_id=payload.client_request_id,
        )
    except ChildNotAvailable as exc:
        raise HTTPException(status_code=404, detail='Child not available') from exc
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail='Checkout request is invalid') from exc
    payment_url = order.meta.get('payment_url')
    instructions = order.meta.get('instructions')
    if order.status == 'paid':
        payment_url = None
        instructions = 'Заказ уже оплачен. Повторный платёж не требуется.'
    elif not payment_url or payment_url.startswith('https://pay.example/'):
        # Older receipts keep these placeholder values for accounting compatibility.
        payment_url = None
        instructions = 'Заказ сохранён. Оплата пока недоступна.'
    elif instructions == 'После оплаты вызовите /api/payments/confirm':
        instructions = None
    return {
        'order_id': order.id,
        'status': order.status,
        'amount_rub': order.amount_rub,
        'provider': order.provider,
        'payment_url': payment_url,
        'instructions': instructions,
    }


@router.post('/orders/{order_id}/confirm')
def confirm_order_endpoint(order_id: int, payload: OrderConfirmRequest, db: Session = Depends(get_db)):
    # No payment-provider signature is verified here. This legacy endpoint
    # must not mark an order as paid until a verified webhook is implemented.
    raise HTTPException(status_code=503, detail="Manual payment confirmation is disabled")
