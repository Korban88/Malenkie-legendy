import base64
import hashlib
import logging
import os
import asyncio
import uuid
import re
import sqlite3
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    ForceReply,
    BufferedInputFile,
    FSInputFile,
    LabeledPrice,
    PreCheckoutQuery,
)

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
BACKEND_URL = os.getenv("BACKEND_URL", "http://127.0.0.1:8010")
BACKEND_INTERNAL_TOKEN = os.getenv("BACKEND_INTERNAL_TOKEN", "")

STORY_PRICE_XTR = 150           # Telegram Stars, без фото
STORY_WITH_PHOTO_PRICE_XTR = 200  # Telegram Stars, с фото
CLIP_SOURCE_CODES = frozenset({"clip_01a", "clip_01b", "clip_02a", "clip_02b", "clip_03a", "clip_03b"})

STEP_IMAGES_DIR = Path('/opt/malenkie-legendy/static/ui')
STEP_IMAGES: dict[str, str] = {
    'welcome':       'welcome.png',
    'ask_name':      'ask_name.png',
    'ask_age':       'ask_age.png',
    'ask_gender':    'ask_gender.png',
    'ask_purpose':   'ask_purpose.png',
    'ask_style':     'ask_style.png',
    'ask_img_style': 'ask_img_style.png',
    'ask_animal':    'ask_animal.png',
    'ask_color':     'ask_color.png',
    'ask_hobby':     'ask_hobby.png',
    'ask_place':     'ask_place.png',
    'ask_photo':     'ask_photo.png',
    'generating':    'generating.png',
}


def age_word(age: int) -> str:
    """Правильное склонение: 1 год, 2-4 года, 5+ лет."""
    if age % 10 == 1 and age % 100 != 11:
        return f"{age} год"
    if age % 10 in (2, 3, 4) and age % 100 not in (12, 13, 14):
        return f"{age} года"
    return f"{age} лет"


def _genitive(name: str) -> str:
    """Rough Russian name → genitive case (родительный падеж) heuristic."""
    if not name:
        return name
    last = name[-1].lower()
    if last == 'а':
        pre = name[-2].lower() if len(name) > 1 else ''
        # After shibilants (ж/ш/щ/ч) and г/к/х → -и; otherwise → -ы
        return name[:-1] + ('и' if pre in 'жшщчгкх' else 'ы')
    if last == 'я':
        return name[:-1] + 'и'
    if last == 'й':
        return name[:-1] + 'я'
    if last == 'ь':
        return name[:-1] + 'я'
    # Consonant ending — typically masculine names like Иван, Максим
    if last in 'бвгджзклмнпрстфхцчшщ':
        return name + 'а'
    return name


async def _answer_step(target: Message, step_id: str, text: str, **kwargs) -> Message:
    """Send a step illustration with caption. Falls back to text-only if image missing."""
    img_path = STEP_IMAGES_DIR / STEP_IMAGES.get(step_id, '')
    if img_path.exists():
        return await target.answer_photo(
            photo=FSInputFile(img_path),
            caption=text,
            **kwargs,
        )
    return await target.answer(text, **kwargs)


# Support both the package import in CI and the standalone bot entry point.
if __package__:
    from .refund_inbox import RefundInbox, persist_before_yield, refund_payload
    from .paid_inbox import PaidReceiptInbox, ProductionRecovery
    from .payment_support import request_review
else:
    from refund_inbox import RefundInbox, persist_before_yield, refund_payload
    from paid_inbox import PaidReceiptInbox, ProductionRecovery
    from payment_support import request_review


class RefundDispatcher(Dispatcher):
    refund_inbox = None
    paid_inbox = None
    refund_inbox_required = False

    async def _listen_updates(self, *args, **kwargs):
        # This is the aiogram 3.15 polling seam. Do not advance the upstream
        # offset on a failed local write, even when handlers run as tasks.
        from contextlib import aclosing
        if self.refund_inbox is None:
            raise RuntimeError("Durable refund inbox is not configured")
        if self.refund_inbox_required and self.paid_inbox is None:
            raise RuntimeError("Durable payment inbox is not configured")
        upstream = super()._listen_updates(*args, **kwargs)
        async with aclosing(persist_before_yield(upstream, self.refund_inbox,
                                                 paid_inbox=self.paid_inbox)) as updates:
            async for update in updates:
                yield update


bot = Bot(BOT_TOKEN)
storage = MemoryStorage()
dp = RefundDispatcher(storage=storage)


# ---------------------------------------------------------------------------
# FSM states
# ---------------------------------------------------------------------------

class Form(StatesGroup):
    name = State()
    age = State()
    gender = State()
    purpose = State()       # NEW: для чего нужна сказка
    style = State()
    img_style = State()
    animal = State()
    color = State()
    hobby = State()
    place = State()
    profile_options = State()
    parent_note = State()
    photo_choice = State()
    photo_upload = State()
    invoice_retry = State()
    awaiting_payment = State()


# ---------------------------------------------------------------------------
# Keyboards
# ---------------------------------------------------------------------------

def kb_start() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Начать новую сказку", callback_data="new_story")],
        [InlineKeyboardButton(text="Продолжить историю", callback_data="pick_continue")],
        [InlineKeyboardButton(text="Мои книги", callback_data="books")],
    ])


async def _question_keyboard(state: FSMContext, markup: InlineKeyboardMarkup) -> InlineKeyboardMarkup:
    key = (await state.get_data()).get("form_nonce")
    if not isinstance(key, str) or re.fullmatch(r"[0-9a-f]{32}", key) is None:
        # Never accept legacy unversioned choices. Their callback explains how to restart.
        return markup
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=button.text, callback_data=f"{button.callback_data}:{key}")
        for button in row] for row in markup.inline_keyboard])


async def _question_button(call: CallbackQuery, state: FSMContext,
                           markup: InlineKeyboardMarkup, expected_step: "State", *, remove_markup: bool = True) -> str | None:
    payload, separator, key = call.data.rpartition(":")
    data = await state.get_data()
    expected_state = getattr(expected_step, "state", expected_step)
    allowed = {button.callback_data for row in markup.inline_keyboard for button in row}
    if (await state.get_state() != expected_state
            or not separator or re.fullmatch(r"[0-9a-f]{32}", key) is None
            or key != data.get("form_nonce") or data.get("profile_selection_id") is not None
            or payload not in allowed):
        await call.answer("Эта кнопка относится к другой анкете. Используйте текущую или начните заново через /start.", show_alert=True)
        return None
    if remove_markup:
        await call.message.edit_reply_markup(reply_markup=None)
        if (_form_identity(await state.get_data()) != _form_identity(data)
                or await state.get_state() != expected_state):
            await call.answer("Анкета уже изменилась.", show_alert=True)
            return None
    return payload.split(":", 1)[1]


def kb_age() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=str(a), callback_data=f"age:{a}") for a in range(3, 7)],
        [InlineKeyboardButton(text=str(a), callback_data=f"age:{a}") for a in range(7, 12)],
    ])


def kb_gender() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="👦 Мальчик", callback_data="gender:male"),
        InlineKeyboardButton(text="👧 Девочка", callback_data="gender:female"),
    ]])


def kb_purpose() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🦁 Стать смелее", callback_data="purpose:brave"),
            InlineKeyboardButton(text="😨 Справиться со страхом", callback_data="purpose:fear"),
        ],
        [
            InlineKeyboardButton(text="🎨 Открыть творца в себе", callback_data="purpose:creativity"),
            InlineKeyboardButton(text="🤝 Научиться дружить", callback_data="purpose:friendship"),
        ],
        [
            InlineKeyboardButton(text="⭐ Поверить в себя", callback_data="purpose:confidence"),
            InlineKeyboardButton(text="🌙 Просто сказка на ночь", callback_data="purpose:bedtime"),
        ],
    ])


def kb_style() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🧙 Волшебная", callback_data="style:magic"),
            InlineKeyboardButton(text="🗺 Приключение", callback_data="style:adventure"),
        ],
        [
            InlineKeyboardButton(text="🌿 О природе", callback_data="style:nature"),
            InlineKeyboardButton(text="🚀 Космос", callback_data="style:space"),
        ],
        [
            InlineKeyboardButton(text="🌙 Нежная (малышам)", callback_data="style:tender"),
            InlineKeyboardButton(text="⚔️ Эпическая", callback_data="style:epic"),
        ],
    ])


def kb_img_style() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🎨 Акварель", callback_data="img_style:watercolor"),
            InlineKeyboardButton(text="🌸 Студия Гибли", callback_data="img_style:ghibli"),
        ],
        [
            InlineKeyboardButton(text="🎭 Советская анимация", callback_data="img_style:soviet"),
            InlineKeyboardButton(text="🎬 Pixar", callback_data="img_style:pixar"),
        ],
        [
            InlineKeyboardButton(text="🖍 Мультик", callback_data="img_style:cartoon"),
            InlineKeyboardButton(text="📖 Книжная", callback_data="img_style:storybook"),
        ],
    ])


def kb_color() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🔴 Красный", callback_data="color:красный"),
            InlineKeyboardButton(text="🔵 Синий", callback_data="color:синий"),
            InlineKeyboardButton(text="🟢 Зелёный", callback_data="color:зелёный"),
        ],
        [
            InlineKeyboardButton(text="🟡 Жёлтый", callback_data="color:жёлтый"),
            InlineKeyboardButton(text="🟣 Фиолетовый", callback_data="color:фиолетовый"),
            InlineKeyboardButton(text="🩷 Розовый", callback_data="color:розовый"),
        ],
        [InlineKeyboardButton(text="Свой вариант", callback_data="custom:color")],
    ])


def kb_hobby() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🎨 Рисование", callback_data="hobby:рисование"),
            InlineKeyboardButton(text="⚽ Спорт", callback_data="hobby:спорт"),
        ],
        [
            InlineKeyboardButton(text="🎵 Музыка", callback_data="hobby:музыка"),
            InlineKeyboardButton(text="📚 Чтение", callback_data="hobby:чтение"),
        ],
        [
            InlineKeyboardButton(text="🎮 Игры", callback_data="hobby:игры"),
            InlineKeyboardButton(text="🍳 Готовка", callback_data="hobby:готовка"),
        ],
        [
            InlineKeyboardButton(text="🔬 Наука/опыты", callback_data="hobby:наука"),
            InlineKeyboardButton(text="🌱 Садоводство", callback_data="hobby:садоводство"),
        ],
        [InlineKeyboardButton(text="Свой вариант", callback_data="custom:hobby")],
    ])


def kb_place() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🌲 Волшебный лес", callback_data="place:лес"),
            InlineKeyboardButton(text="🌊 Берег моря", callback_data="place:море"),
        ],
        [
            InlineKeyboardButton(text="🏔 Горы", callback_data="place:горы"),
            InlineKeyboardButton(text="🏰 Замок", callback_data="place:замок"),
        ],
        [
            InlineKeyboardButton(text="🚀 Космос", callback_data="place:космос"),
            InlineKeyboardButton(text="🌆 Волшебный город", callback_data="place:город"),
        ],
        [InlineKeyboardButton(text="Свой вариант", callback_data="custom:place")],
    ])


PURPOSE_LABELS = {
    'brave': 'Стать смелее', 'fear': 'Справиться со страхом',
    'creativity': 'Открыть творца в себе', 'friendship': 'Научиться дружить',
    'confidence': 'Поверить в себя', 'bedtime': 'Сказка на ночь',
}
GENRE_LABELS = {
    'magic': 'Волшебная', 'adventure': 'Приключение', 'nature': 'О природе',
    'space': 'Космос', 'tender': 'Нежная сказка', 'epic': 'Эпическая',
    'auto': 'На выбор автора',
}
IMAGE_LABELS = {
    'watercolor': 'Акварель', 'ghibli': 'Студия Гибли', 'soviet': 'Советская анимация',
    'pixar': 'Pixar', 'cartoon': 'Мультик', 'storybook': 'Книжная иллюстрация',
}
PROFILE_FIELDS = ('child_id', 'child_name', 'age', 'gender', 'purpose', 'style',
                  'image_style', 'favorite_animal', 'favorite_color', 'hobby',
                  'favorite_place', 'parent_note')


def kb_photo_choice(form_key: str | None = None) -> InlineKeyboardMarkup:
    suffix = f':{form_key}' if form_key else ''
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Добавить фото", callback_data=f"photo:yes{suffix}"),
         InlineKeyboardButton(text="Без фото", callback_data=f"photo:no{suffix}")],
        [InlineKeyboardButton(text="Пожелание к этой книге", callback_data=f"note:write{suffix}")],
    ])


def kb_after_story(pdf_url: str | None, episode: int, child_name: str,
                   story_id: int | None = None) -> InlineKeyboardMarkup:
    # Callback IDs select a book in the authenticated family library. They never contain media URLs.
    specific = type(story_id) is int and 0 < story_id <= 2147483647
    hero = f" · {child_name[:26]}" if child_name and specific else ""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"Продолжить эту историю{hero}" if specific else "Продолжить историю",
                              callback_data=f"continue:{story_id}" if specific else "pick_continue")],
        [InlineKeyboardButton(text="Начать новую сказку", callback_data=f"new_from:{story_id}" if specific else "new_story")],
        [InlineKeyboardButton(text="Мои книги", callback_data="books")],
    ])


# ---------------------------------------------------------------------------
# Оплата (Telegram Stars): registered before all form handlers
# ---------------------------------------------------------------------------

async def _checkout_request(endpoint: str, payload: dict, *, timeout: float = 8) -> dict:
    if not BACKEND_INTERNAL_TOKEN or len(BACKEND_INTERNAL_TOKEN) < 32:
        raise RuntimeError("Checkout is not configured")
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.post(
            f"{BACKEND_URL.rstrip('/')}/api/payments/telegram/{endpoint}",
            json=payload,
            headers={"X-Legend-Internal-Key": BACKEND_INTERNAL_TOKEN},
        )
        response.raise_for_status()
        return response.json()


def _form_identity(data: dict) -> tuple:
    return (data.get("form_nonce"), data.get("invoice_request_id"), data.get("profile_selection_id"))


async def _request_payment(trigger_message: Message, state: FSMContext, *, expected_form: tuple | None = None):
    # A callback's message is authored by the bot. The FSM key identifies the
    # actual customer. Personalized invoices/delivery are private-chat only.
    payer_id = state.key.user_id
    if trigger_message.chat.id != payer_id:
        await trigger_message.answer("Оформите персональную книгу в личном чате с ботом.")
        return
    data = await state.get_data()
    # A navigation token marks a selection in progress, not an invoiceable form.
    if data.get("profile_selection_id") is not None:
        return
    if expected_form is not None and _form_identity(data) != expected_form:
        return
    request_id = data.get("invoice_request_id") or uuid.uuid4().hex
    await state.update_data(invoice_request_id=request_id)
    active_form = (data.get("form_nonce"), request_id, data.get("profile_selection_id"))
    allowed = (
        "story_mode", "source_story_id", "child_id", "child_name", "age", "gender", "style", "image_style",
        "purpose", "parent_note", "favorite_animal", "favorite_color",
        "hobby", "favorite_place", "photo_enabled", "photo_consent", "photo_file_id", "source_code",
    )
    payload = {key: data[key] for key in allowed if key in data}
    payload.update(external_user_id=str(payer_id), channel="telegram",
                   client_request_id=request_id)
    try:
        # The server commits the questionnaire and price BEFORE Telegram sees
        # an invoice. FSM is now only a disposable form, never payment evidence.
        invoice = await _checkout_request("invoices", payload)
    except Exception:
        await _offer_invoice_retry(trigger_message, state, request_id, expected_form=active_form)
        return
    if _form_identity(await state.get_data()) != active_form:
        return

    child_name = invoice["child_name"]
    photo_enabled = invoice["photo_enabled"]
    tariff_label = "с иллюстрацией по фото" if photo_enabled else "с иллюстрациями"
    await state.update_data(
        invoice_payload=invoice["invoice_payload"], order_id=invoice["order_id"],
    )
    await state.set_state(Form.awaiting_payment)
    if data.get("story_mode") == "continue":
        book_label = data.get("selected_title") or f"Книга №{data['source_story_id']}"
        description = f"Продолжение книги «{book_label[:100]}» {tariff_label}"
    else:
        description = f"Новая самостоятельная сказка {tariff_label}"
    try:
        await trigger_message.answer_invoice(
            title=f"Герой сказки — {child_name}"[:32],
            description=description, payload=invoice["invoice_payload"], currency=invoice["currency"],
            prices=[LabeledPrice(label="Сказка", amount=invoice["total_amount"])],
        )
    except TelegramAPIError:
        await _offer_invoice_retry(trigger_message, state, request_id, expected_form=active_form)


async def _offer_invoice_retry(message: Message, state: FSMContext, request_id: str, *, expected_form: tuple):
    if _form_identity(await state.get_data()) != expected_form:
        return
    await state.set_state(Form.invoice_retry)
    await message.answer("Не удалось показать счёт. Можно повторить с теми же ответами.",
                         reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                             InlineKeyboardButton(text="Получить счёт", callback_data=f"invoice:{request_id}")]]))


@dp.callback_query(lambda call: not isinstance(call.message, Message))
async def unavailable_button(call: CallbackQuery):
    await call.answer(
        "Эта кнопка устарела. Вернитесь к последнему вопросу или откройте /start. "
        "Готовые книги — /books. Помощь с оплатой — /paysupport.",
        show_alert=True,
    )


@dp.callback_query(Form.invoice_retry, F.data.regexp(r"^invoice:[0-9a-f]{32}$"))
async def retry_invoice(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    expected_form = _form_identity(data)
    if call.data.split(":", 1)[1] != data.get("invoice_request_id"):
        await call.answer("Эта кнопка относится к другому заказу.", show_alert=True)
        return
    await call.answer()
    await _request_payment(call.message, state, expected_form=expected_form)


@dp.pre_checkout_query()
async def pre_checkout(query: PreCheckoutQuery, state: FSMContext):
    try:
        result = await _checkout_request("precheckout", {
            "invoice_payload": query.invoice_payload,
            "external_user_id": str(query.from_user.id),
            "currency": query.currency,
            "total_amount": query.total_amount,
        }, timeout=5)
        valid = result.get("ok") is True
        inbox = dp.paid_inbox
        if valid and inbox is not None:
            pending = await asyncio.wait_for(asyncio.to_thread(
                inbox.has_pending_payment, str(query.from_user.id), query.invoice_payload,
            ), timeout=1)
            valid = not pending and dp.paid_inbox is inbox
    except Exception:
        valid = False
    await query.answer(
        ok=valid,
        error_message=None if valid else "Не удалось подтвердить счёт. Если звёзды уже списаны, "
                                          "не платите повторно. Помощь — /paysupport.",
    )


async def _retire_invoice_prompt(state: FSMContext, invoice: str):
    # A receipt can arrive before a delayed sendInvoice times out. Invalidate
    # that retry token only, leaving a newer questionnaire or selection alone.
    current = await state.get_data()
    if (current.get("invoice_payload") == invoice and current.get("order_id")
            and current.get("profile_selection_id") is None):
        await state.set_data({"order_id": current["order_id"]})
        await state.set_state(Form.awaiting_payment)


@dp.message(F.refunded_payment)
async def refunded_payment_handler(message: Message):
    payload = refund_payload(message)
    if payload is None:
        return
    inbox = dp.refund_inbox
    if inbox is None:
        raise RuntimeError("Durable refund inbox is not configured")
    # Polling already persisted the event. Direct dispatcher calls must also
    # persist it, and an exact replay is harmless.
    await asyncio.to_thread(inbox.enqueue, payload)
    # The sender of Telegram's service message can be the bot itself.
    state = dp.fsm.get_context(bot=bot, chat_id=message.chat.id, user_id=message.chat.id)
    await _retire_invoice_prompt(state, payload["invoice_payload"])
    _, failed = await inbox.drain_once(_checkout_request)
    if failed:
        logging.getLogger(__name__).warning("Confirmed Telegram refund could not be recorded; queued for retry")


@dp.message(F.successful_payment)
async def successful_payment_handler(message: Message, state: FSMContext):
    paid = message.successful_payment
    if message.chat.id != message.from_user.id:
        await message.answer("Платёж требует проверки. Откройте личный чат с ботом; повторно платить не нужно.")
        return
    await _retire_invoice_prompt(state, paid.invoice_payload)
    try:
        receipt = await _checkout_request("receipts", {
            "invoice_payload": paid.invoice_payload,
            "external_user_id": str(message.from_user.id),
            "currency": paid.currency,
            "total_amount": paid.total_amount,
            "telegram_payment_charge_id": paid.telegram_payment_charge_id,
        })
    except Exception:
        # A durable bot inbox is still required for backend outages. Do not
        # claim a receipt was saved if that write could not be confirmed.
        await message.answer(
            "Telegram подтвердил оплату, но сервис пока не подтвердил сохранение платежа. "
            "Повторно платить не нужно. Для проверки заказа откройте /paysupport."
        )
        return
    data = receipt["generation_payload"]
    ready_story_id = receipt.get("ready_story_id")
    if ready_story_id is not None:
        # Receipt acceptance checked the payer, charge, and invoice.
        # A ready book must not depend on continued availability of the photo.
        try:
            async with httpx.AsyncClient(timeout=8) as client:
                response = await client.get(
                    f"{BACKEND_URL.rstrip('/')}/api/story/{ready_story_id}",
                    headers={"X-Legend-Internal-Key": BACKEND_INTERNAL_TOKEN},
                )
                response.raise_for_status()
                result = response.json()
            if (result.get("story_id") != ready_story_id
                    or result.get("child_id") != data["child_id"]):
                raise ValueError("Saved story does not match the paid order")
        except Exception:
            await message.answer(
                "Платёж сохранён, но готовую книгу пока не удалось получить. "
                "Повторно платить не нужно."
            )
            return
        await _deliver_generated_book(message, state, data, result)
        return
    try:
        await message.answer(f"Оплата заказа №{receipt['order_id']} сохранена. Подготавливаю книгу.")
    except TelegramAPIError:
        # The receipt is already committed. A rejected status message must not
        # strand this paid order before generation starts.
        pass
    await _generate(message, state, data, photo_file_id=receipt.get("photo_file_id"))


# ---------------------------------------------------------------------------
# /start
# ---------------------------------------------------------------------------

def _pending_source(data: dict) -> dict:
    """One explicit tagged entry may start one order; retries use the original form."""
    source = data.get("source_code")
    if not data.get("order_id") and isinstance(source, str) and source in CLIP_SOURCE_CODES:
        return {"source_code": source}
    return {}


async def _begin_new_hero(message: Message, state: FSMContext):
    source = _pending_source(await state.get_data())
    await state.clear()
    form_key = uuid.uuid4().hex
    await state.update_data(story_mode="new", form_nonce=form_key, invoice_request_id=form_key, **source)
    await state.set_state(Form.name)
    await _send_text_question(message, state, Form.name, "ask_name", "Как зовут ребёнка, который станет героем новой сказки?")


async def _show_books(message: Message, reader_id: int, before: int | None = None,
                      *, mode: str = "books", state: FSMContext | None = None, selection_id: str | None = None):
    request = {"external_user_id": str(reader_id), "before_story_id": before}
    if mode != "books":
        request["include_profile"] = True
    try:
        page = await _checkout_request("library", request)
    except (httpx.HTTPError, RuntimeError, ValueError):
        if selection_id is not None and (await state.get_data()).get("profile_selection_id") != selection_id:
            return
        await message.answer("Не удалось открыть книги. Попробуйте ещё раз.", reply_markup=kb_start())
        return
    if selection_id is not None and (await state.get_data()).get("profile_selection_id") != selection_id:
        return
    if not page["books"] and before is None and mode == "new_story":
        await _begin_new_hero(message, state)
        return
    rows = []
    if mode == "new_story":
        rows.append([InlineKeyboardButton(text="Заполнить новую анкету", callback_data="new_child")])
    action = {"books": "book", "new_story": "new_from", "pick_continue": "continue"}[mode]
    for book in page["books"]:
        if mode == "pick_continue" and book.get("can_continue") is False:
            continue
        title = (book["title"] or "Сказка").strip()[:55]
        child = book.get("child_name")
        label = f"{child} · " if child else ""
        rows.append([InlineKeyboardButton(
            text=f"{label}{title} · ч. {book['episode_number']} · №{book['story_id']}",
            callback_data=f"{action}:{book['story_id']}",
        )])
    if page["next_before_story_id"] is not None:
        rows.append([InlineKeyboardButton(
            text="Предыдущие книги", callback_data=f"{mode}:{page['next_before_story_id']}",
        )])
    if not rows:
        await message.answer("Здесь пока нет книг для продолжения." if mode == "pick_continue"
                             else "Готовых оплаченных книг здесь пока нет.", reply_markup=kb_start())
        return
    prompt = {"books": "Выберите книгу, чтобы получить PDF.",
              "new_story": "Для кого новая сказка? Выберите знакомую анкету по книге или заполните новую.",
              "pick_continue": "Какую книгу продолжить? Новая глава начнётся там, где закончилась выбранная история."}
    await message.answer(prompt[mode], reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


async def _use_book_profile(message: Message, reader_id: int, state: FSMContext, mode: str, story_id: int, *, selection_id: str | None = None, source: dict | None = None):
    if selection_id is None:
        selection_id = uuid.uuid4().hex
        source = _pending_source(await state.get_data())
        await state.update_data(profile_selection_id=selection_id)
    elif (await state.get_data()).get("profile_selection_id") != selection_id:
        return
    try:
        book = await _checkout_request(f"library/{story_id}/profile", {"external_user_id": str(reader_id)})
        if (not isinstance(book, dict) or book.get("story_id") != story_id
                or type(book.get("child_id")) is not int or book["child_id"] <= 0
                or not isinstance(book.get("child_name"), str) or not book["child_name"].strip()):
            raise ValueError("Incomplete book profile")
    except (httpx.HTTPError, RuntimeError, ValueError):
        if (await state.get_data()).get("profile_selection_id") != selection_id:
            return
        # An unsuccessful selection ends the old form, not the durable invoice.
        await state.clear()
        if source:
            await state.update_data(**source)
        await message.answer("Не удалось открыть анкету этой книги. Выберите её заново через /books.")
        return
    if (await state.get_data()).get("profile_selection_id") != selection_id:
        return
    if mode == "continue" and book.get("can_continue") is False:
        await state.clear()
        if source:
            await state.update_data(**source)
        await message.answer("Текст этой книги для продолжения недоступен. Можно заказать новую сказку с той же анкетой.",
                             reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                                 InlineKeyboardButton(text="Начать новую сказку", callback_data=f"new_from:{story_id}")]]))
        return
    form = {key: book[key] for key in PROFILE_FIELDS if key in book}
    missing = []
    for field, label, suggested in (("purpose", "цель", "bedtime"),
                                    ("image_style", "стиль иллюстраций", "watercolor")):
        if not form.get(field):
            missing.append(label)
            form[field] = suggested
    form_key = uuid.uuid4().hex
    title = str(book.get("title") or f"Книга №{story_id}")[:180]
    form.update(story_mode=mode, selected_story_id=story_id, selected_title=title,
                form_nonce=form_key, invoice_request_id=form_key)
    if mode == "continue":
        form["source_story_id"] = story_id
        heading = f"Продолжим книгу «{title}» с её финала."
        edit_label = "Изменить цель, жанр и иллюстрации"
    else:
        # An old request can name a particular event from the previous book.
        # A fresh storyline reuses the child's preferences, never that event.
        form.pop("parent_note", None)
        heading = f"Начнём новую самостоятельную сказку. Возьмём анкету из книги «{title}»."
        edit_label = "Изменить параметры сказки"
    form.update(source)
    await state.set_data(form)
    await state.set_state(Form.profile_options)
    archive_note = (f"\nПредлагаем заново выбрать {' и '.join(missing)}. "
                    "В прежней анкете этих сведений нет.") if missing else ""
    summary = (f"{heading}{archive_note}\n\nРебёнок — {form['child_name']}.\n"
               f"Цель — {PURPOSE_LABELS.get(form.get('purpose'), 'на выбор автора')}.\n"
               f"Жанр — {GENRE_LABELS.get(form.get('style'), 'на выбор автора')}.\n"
               f"Иллюстрации — {IMAGE_LABELS.get(form.get('image_style'), 'на выбор автора')}.")
    await message.answer(summary, reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Подтвердить параметры" if missing else "Сохранить параметры",
                              callback_data=f"keep:{mode}:{story_id}:{form_key}")],
        [InlineKeyboardButton(text=edit_label, callback_data=f"edit:{mode}:{story_id}:{form_key}")],
        [InlineKeyboardButton(text="Выбрать другую книгу" if mode == "continue" else "Выбрать другого ребёнка",
                              callback_data="pick_continue" if mode == "continue" else "new_story")],
    ]))


@dp.message(Command("paysupport"))
async def payment_help(message: Message):
    if message.from_user is None or message.chat.type != "private" or message.chat.id != message.from_user.id:
        await message.answer("Откройте /paysupport в личном чате с ботом.")
        return
    await message.answer(
        "Готовые книги можно скачать через /books. Если звёзды уже списаны, повторно платить не нужно. "
        "Для проверки покупок этого аккаунта выберите причину обращения.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="Книга не пришла", callback_data="support:delivery")],
            [InlineKeyboardButton(text="Запросить возврат", callback_data="support:refund")],
        ]),
    )


@dp.callback_query(F.data.in_({"support:delivery", "support:refund"}))
async def payment_review(call: CallbackQuery):
    if call.message.chat.type != "private" or call.message.chat.id != call.from_user.id:
        await call.answer("Откройте /paysupport в личном чате с ботом.", show_alert=True)
        return
    reason = call.data.split(":")[1]
    try:
        ticket = await asyncio.to_thread(request_review, dp.refund_inbox, call.from_user.id, reason)
    except (OSError, sqlite3.Error):
        await call.answer("Не удалось сохранить обращение. Повторите через /paysupport.", show_alert=True)
        return
    text = f"Обращение №{ticket} сохранено."
    if reason == "refund":
        text += " Для возврата звёзд продавец должен проверить платёж."
    await call.answer(text, show_alert=True)


@dp.message(Command("books"))
async def cmd_books(message: Message, state: FSMContext | None = None):
    if message.from_user is None or message.chat.type != "private" or message.chat.id != message.from_user.id:
        await message.answer("Откройте /books в личном чате с ботом.")
        return
    selection_id = uuid.uuid4().hex if state is not None else None
    if state is not None:
        await state.update_data(profile_selection_id=selection_id)
    await _show_books(message, message.from_user.id, state=state, selection_id=selection_id)


@dp.callback_query(F.data.in_({"books", "new_story", "pick_continue", "new_child"}))
@dp.callback_query(F.data.regexp(r"^(?:book|books|new_story|pick_continue|new_from|continue):[1-9][0-9]{0,9}$"))
async def select_book(call: CallbackQuery, state: FSMContext | None = None):
    message = call.message
    if not isinstance(message, Message) or message.chat.type != "private" or message.chat.id != call.from_user.id:
        await call.answer("Книги доступны в личном чате с ботом.", show_alert=True)
        return
    action, _, value = call.data.partition(":")
    number = int(value) if value else None
    if number is not None and number > 2147483647:
        await call.answer("Книга недоступна.", show_alert=True)
        return
    selection_id = uuid.uuid4().hex if state is not None else None
    source = _pending_source(await state.get_data()) if state is not None else {}
    if state is not None:
        await state.update_data(profile_selection_id=selection_id)
    try:
        await call.answer()
    except TelegramAPIError:
        pass  # An expired button acknowledgement need not interrupt retrieval.
    if selection_id is not None and (await state.get_data()).get("profile_selection_id") != selection_id:
        return
    if action == "new_child":
        await _begin_new_hero(message, state)
        return
    if action in {"books", "new_story", "pick_continue"}:
        await _show_books(message, call.from_user.id, number, mode=action, state=state, selection_id=selection_id)
        return
    if action in {"continue", "new_from"}:
        await _use_book_profile(message, call.from_user.id, state,
                                "continue" if action == "continue" else "new", number,
                                selection_id=selection_id, source=source)
        return
    try:
        book = await _checkout_request(f"library/{number}", {"external_user_id": str(call.from_user.id)})
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            await message.answer("Книга недоступна. Откройте свои книги через /books.")
            return
        await message.answer("Не удалось получить PDF. Попробуйте /books позже.")
        return
    except (httpx.HTTPError, RuntimeError, ValueError):
        await message.answer("Не удалось получить PDF. Попробуйте /books позже.")
        return
    digest = book.get("pdf_sha256")
    if (not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None
            or not await _send_pdf(message, book["pdf_url"], book["episode_number"],
                                   expected_sha256=digest, choices_for_story=number)):
        await message.answer("Не удалось доставить PDF. Книгу можно снова выбрать через /books.")


@dp.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    if message.from_user is None or message.chat.type != "private" or message.chat.id != message.from_user.id:
        return
    await state.clear()
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) == 2 and parts[1] in CLIP_SOURCE_CODES:
        await state.update_data(source_code=parts[1])
    await _answer_step(
        message, 'welcome',
        "Здесь можно заказать сказку, в которой ваш ребёнок станет главным героем. "
        "Если у вас уже есть книга, выберите, с какой истории продолжить.",
        reply_markup=kb_start(),
    )


@dp.callback_query(F.data == "start_story")
async def cb_start_story(call: CallbackQuery, state: FSMContext):
    # Older Telegram messages used this one callback for both actions.
    if (not isinstance(call.message, Message) or call.message.chat.type != "private"
            or call.message.chat.id != call.from_user.id):
        return
    source = _pending_source(await state.get_data())
    await state.clear()
    if source:
        await state.update_data(**source)
    await call.message.answer("Хотите продолжить знакомую историю или начать новую?", reply_markup=kb_start())
    await call.answer()


@dp.message(StateFilter(None), F.text.lower().contains("сказка"))
async def text_skazka(message: Message, state: FSMContext):
    await message.answer("Какую сказку вы хотите заказать?", reply_markup=kb_start())


# ---------------------------------------------------------------------------
# Шаг 1: Имя
# ---------------------------------------------------------------------------

async def _text_step_current(state: FSMContext, expected_step: "State") -> bool:
    data = await state.get_data()
    key = data.get("form_nonce")
    return (await state.get_state() == expected_step.state
            and isinstance(key, str) and re.fullmatch(r"[0-9a-f]{32}", key) is not None
            and data.get("profile_selection_id") is None)


class TextQuestionReceiptError(RuntimeError):
    """The transport did not return a usable question identity."""


async def _send_text_question(target: Message, state: FSMContext, step: "State",
                              step_id: str | None, text: str, **kwargs):
    if not await _text_step_current(state, step):
        return
    before = await state.get_data()
    previous = before.get("text_question")
    if (isinstance(previous, dict) and previous.get("nonce") == before.get("form_nonce")
            and previous.get("step") == step.state and previous.get("chat_id") == target.chat.id
            and previous.get("message_id") is None):
        # The same question already has an in-flight send. Keep its ownership.
        return
    marker = {"nonce": before["form_nonce"], "step": step.state,
              "chat_id": target.chat.id, "attempt": uuid.uuid4().hex,
              "message_id": None}
    await state.update_data(text_question=marker)
    # ForceReply keeps the normal typing UI for text-only/custom questions.
    # Hybrid questions retain their inline choices, with explicit reply guidance.
    if kwargs.get("reply_markup") is None:
        kwargs["reply_markup"] = ForceReply(force_reply=True)
    else:
        text += "\n\nЧтобы написать свой вариант, ответьте на это сообщение."
    try:
        sent = (await _answer_step(target, step_id, text, **kwargs) if step_id is not None
                else await target.answer(text, **kwargs))
    except (TelegramAPIError, asyncio.CancelledError):
        current = await state.get_data()
        if (await _text_step_current(state, step) and current.get("text_question") == marker):
            if "text_question" in before:
                current["text_question"] = before["text_question"]
            else:
                current.pop("text_question", None)
            await state.set_data(current)
        raise
    current = await state.get_data()
    if await _text_step_current(state, step) and current.get("text_question") == marker:
        receipt_chat = getattr(getattr(sent, "chat", None), "id", None)
        receipt_id = getattr(sent, "message_id", None)
        if receipt_chat == marker["chat_id"] and type(receipt_id) is int and receipt_id > 0:
            await state.update_data(text_question={**marker, "message_id": receipt_id})
        else:
            if "text_question" in before:
                current["text_question"] = before["text_question"]
            else:
                current.pop("text_question", None)
            await state.set_data(current)
            # Returning normally would commit a transition to a question that
            # cannot be answered. Let the caller's guarded rollback run.
            raise TextQuestionReceiptError("Text question has no usable message identity")
    return sent


async def _text_answer_current(message: Message, state: FSMContext, step: "State") -> bool:
    if not await _text_step_current(state, step):
        return False
    data = await state.get_data()
    prompt = data.get("text_question")
    if (not isinstance(prompt, dict) or prompt.get("nonce") != data.get("form_nonce")
            or prompt.get("step") != step.state or prompt.get("chat_id") != message.chat.id
            or type(prompt.get("message_id")) is not int
            or prompt["message_id"] <= 0):
        return False
    reply = message.reply_to_message
    # IDs identify messages; the Bot API does not promise chronological ordering.
    # An unbound answer cannot establish which of two identical questions it answers.
    if reply is not None and reply.chat.id == message.chat.id and reply.message_id == prompt["message_id"]:
        return True
    await message.answer("Ответьте на последний вопрос бота через «Ответить» или воспользуйтесь кнопками.")
    return False


async def _rollback_owned_text_transition(state: FSMContext, expected_step: "State",
                                          next_step: "State", before: dict, advanced: dict,
                                          changes: dict):
    current = await state.get_data()
    if (await state.get_state() != next_step.state
            or current.get("form_nonce") != before.get("form_nonce")
            or current.get("profile_selection_id") is not None
            or current.get("text_question") != advanced.get("text_question")):
        return
    # Do not revert a newer write to a field this transition owns.
    if any(key not in current or current[key] != advanced[key] for key in changes):
        return
    # An unrelated field is not ownership evidence. Retain its current value.
    for key in changes:
        if key in before:
            current[key] = before[key]
        else:
            current.pop(key, None)
    await state.set_data(current)
    await state.set_state(expected_step)


async def _advance_text_step(message: Message, state: FSMContext, expected_step: "State",
                             next_step: "State", step_id: str, text: str, keyboard, **changes):
    if not await _text_step_current(state, expected_step):
        return
    before = await state.get_data()
    advanced = await state.update_data(**changes)
    await state.set_state(next_step)
    try:
        markup = await _question_keyboard(state, keyboard)
        if next_step in (Form.color, Form.hobby, Form.place):
            await _send_text_question(message, state, next_step, step_id, text, reply_markup=markup)
        else:
            await _answer_step(message, step_id, text, reply_markup=markup)
    except (TelegramAPIError, asyncio.CancelledError, TextQuestionReceiptError):
        await _rollback_owned_text_transition(state, expected_step, next_step, before, advanced, changes)
        raise


@dp.message(Form.name)
async def form_name(message: Message, state: FSMContext):
    if not await _text_answer_current(message, state, Form.name):
        return
    name = (message.text or "").strip()
    if not name or len(name) > 50:
        await message.answer("Пожалуйста, напишите имя ребёнка (до 50 символов).")
        return
    await _advance_text_step(
        message, state, Form.name, Form.age, 'ask_age',
        f"Замечательно, {name}! 🌟\n\nСколько лет ребёнку?",
        kb_age(), child_name=name, story_mode="new",
    )


# ---------------------------------------------------------------------------
# Шаг 2: Возраст
# ---------------------------------------------------------------------------

@dp.callback_query(Form.age, F.data.startswith("age:"))
async def cb_age(call: CallbackQuery, state: FSMContext):
    age_value = await _question_button(call, state, kb_age(), Form.age)
    if age_value is None:
        return
    age = int(age_value)
    await state.update_data(age=age)
    await state.set_state(Form.gender)
    await _answer_step(
        call.message, 'ask_gender',
        f"Отлично, {age_word(age)} — запомнил! 👶\n\nМальчик или девочка?",
        reply_markup=await _question_keyboard(state, kb_gender()),
    )
    await call.answer()


# ---------------------------------------------------------------------------
# Шаг 3: Пол
# ---------------------------------------------------------------------------

@dp.callback_query(Form.gender, F.data.startswith("gender:"))
async def cb_gender(call: CallbackQuery, state: FSMContext):
    gender = await _question_button(call, state, kb_gender(), Form.gender)
    if gender is None:
        return
    gender_labels = {"male": "Мальчик 👦", "female": "Девочка 👧"}
    await state.update_data(gender=gender)
    await state.set_state(Form.purpose)
    await _answer_step(
        call.message, 'ask_purpose',
        f"{gender_labels.get(gender, gender)} — понял!\n\n"
        "✨ Какую роль сыграет эта сказка для вашего ребёнка?\n\n"
        "Выберите то, что сейчас важнее всего:",
        reply_markup=await _question_keyboard(state, kb_purpose()),
    )
    await call.answer()


# ---------------------------------------------------------------------------
# Шаг 4: Цель сказки (purpose) — NEW
# ---------------------------------------------------------------------------

@dp.callback_query(Form.purpose, F.data.startswith("purpose:"))
async def cb_purpose(call: CallbackQuery, state: FSMContext):
    purpose = await _question_button(call, state, kb_purpose(), Form.purpose)
    if purpose is None:
        return
    await state.update_data(purpose=purpose)
    await state.set_state(Form.style)
    await _answer_step(
        call.message, 'ask_style',
        f"Цель — {PURPOSE_LABELS.get(purpose, purpose)}.\n\nКакой жанр сказки выбираем?",
        reply_markup=await _question_keyboard(state, kb_style()),
    )
    await call.answer()


# ---------------------------------------------------------------------------
# Шаг 5: Стиль сюжета
# ---------------------------------------------------------------------------

@dp.callback_query(Form.style, F.data.startswith("style:"))
async def cb_style(call: CallbackQuery, state: FSMContext):
    style = await _question_button(call, state, kb_style(), Form.style)
    if style is None:
        return
    await state.update_data(style=style)
    await state.set_state(Form.img_style)
    await _answer_step(
        call.message, 'ask_img_style',
        "🖼 Выберите стиль иллюстраций:\n\n"
        "• 🎨 Акварель — нежная ручная акварель\n"
        "• 🌸 Студия Гибли — аниме, «Мой сосед Тоторо»\n"
        "• 🎭 Советская анимация — тёплая классика советских мультфильмов\n"
        "• 🎬 Pixar — объёмный 3D-мультфильм\n"
        "• 🖍 Мультик — яркий плоский мультяшный стиль\n"
        "• 📖 Книжная — классическая книжная иллюстрация",
        reply_markup=await _question_keyboard(state, kb_img_style()),
    )
    await call.answer()


# ---------------------------------------------------------------------------
# Шаг 6: Стиль иллюстраций
# ---------------------------------------------------------------------------

@dp.callback_query(Form.img_style, F.data.startswith("img_style:"))
async def cb_img_style(call: CallbackQuery, state: FSMContext):
    before = await state.get_data()
    is_continuation = before.get("story_mode") == "continue"
    img_style = await _question_button(call, state, kb_img_style(), Form.img_style,
                                       remove_markup=is_continuation)
    if img_style is None:
        return
    style_names = {
        'watercolor': 'Акварель 🎨',
        'ghibli':     'Студия Гибли 🌸',
        'soviet':     'Советская анимация 🎭',
        'pixar':      'Pixar 🎬',
        'cartoon':    'Мультик 🖍',
        'storybook':  'Книжная 📖',
    }
    before = await state.get_data()
    advanced = await state.update_data(image_style=img_style)

    data = await state.get_data()
    if data.get("story_mode") == "continue":
        await _ask_photo(call.message, state)
        await call.answer()
        return
    name = data.get("child_name", "Герой")

    await state.set_state(Form.animal)
    try:
        await _send_text_question(
            call.message, state, Form.animal, 'ask_animal',
            f"{style_names.get(img_style, img_style)} — отличный выбор! 🌟\n\n"
            f"🐾 Какое любимое животное у {_genitive(name)}?\n\n"
            "Напишите название — это животное станет волшебным другом в сказке!\n"
            "(например: кот, дракон, единорог, лиса, черепаха...)",
        )
    except (TelegramAPIError, asyncio.CancelledError, TextQuestionReceiptError):
        await _rollback_owned_text_transition(state, Form.img_style, Form.animal, before, advanced,
                                              {"image_style": img_style})
        raise
    # The prompt is now bound. Old choices are already rejected by the FSM.
    # Optional UI cleanup must not undo the committed question.
    current = await state.get_data()
    if current.get("form_nonce") == before.get("form_nonce"):
        try:
            await call.message.edit_reply_markup(reply_markup=None)
        except TelegramAPIError:
            pass
    await call.answer()


# ---------------------------------------------------------------------------
# Шаг 7: Любимое животное
# ---------------------------------------------------------------------------

@dp.message(Form.animal)
async def form_animal(message: Message, state: FSMContext):
    if not await _text_answer_current(message, state, Form.animal):
        return
    animal = (message.text or "").strip().lower()
    if not animal or len(animal) > 50:
        await message.answer("Напишите название любимого животного 🐾")
        return
    await _advance_text_step(
        message, state, Form.animal, Form.color, 'ask_color',
        f"Отличный выбор — {animal}! 🌟\n\nКакой любимый цвет?",
        kb_color(), favorite_animal=animal,
    )


# ---------------------------------------------------------------------------
# Шаг 8: Любимый цвет
# ---------------------------------------------------------------------------

async def _advance_to_photo(message: Message, state: FSMContext, expected_step: "State", **changes):
    if not await _text_step_current(state, expected_step):
        return
    before = await state.get_data()
    advanced = await state.update_data(**changes)
    try:
        await _ask_photo(message, state)
    except (TelegramAPIError, asyncio.CancelledError):
        await _rollback_owned_text_transition(state, expected_step, Form.photo_choice, before, advanced, changes)
        raise


async def _save_preference(message: Message, state: FSMContext, field: str, value: str):
    limit = 50 if field == "favorite_color" else 120
    if not value or len(value) > limit:
        await message.answer(f"Напишите свой вариант одним сообщением, до {limit} знаков.")
        return
    if field == "favorite_color":
        await _advance_text_step(message, state, Form.color, Form.hobby, "ask_hobby",
                                 "Чем ребёнок больше всего любит заниматься?", kb_hobby(),
                                 favorite_color=value)
    elif field == "hobby":
        await _advance_text_step(message, state, Form.hobby, Form.place, "ask_place",
                                 "Где ребёнку хотелось бы оказаться в сказке?", kb_place(),
                                 hobby=value)
    elif field == "favorite_place":
        await _advance_to_photo(message, state, Form.place, favorite_place=value)


@dp.callback_query(Form.color, F.data.regexp(r"^custom:color(?::[0-9a-f]{32})?$"))
@dp.callback_query(Form.hobby, F.data.regexp(r"^custom:hobby(?::[0-9a-f]{32})?$"))
@dp.callback_query(Form.place, F.data.regexp(r"^custom:place(?::[0-9a-f]{32})?$"))
async def custom_preference(call: CallbackQuery, state: FSMContext):
    parts = call.data.split(":", 2)
    keyboard = {"color": kb_color, "hobby": kb_hobby, "place": kb_place}.get(parts[1] if len(parts) > 1 else "")
    if keyboard is None or await _question_button(call, state, keyboard(), getattr(Form, parts[1]), remove_markup=False) is None:
        return
    prompts = {"custom:color": "Какой цвет любит ребёнок?", "custom:hobby": "Чем любит заниматься ребёнок?",
               "custom:place": "В каком месте будет происходить сказка?"}
    await _send_text_question(call.message, state, getattr(Form, parts[1]), None,
                              prompts[f"custom:{parts[1]}"] + " Напишите свой вариант одним сообщением.")
    await call.answer()


@dp.message(Form.color)
@dp.message(Form.hobby)
@dp.message(Form.place)
async def written_preference(message: Message, state: FSMContext):
    step = {Form.color.state: Form.color, Form.hobby.state: Form.hobby,
            Form.place.state: Form.place}.get(await state.get_state())
    if step is None or not await _text_answer_current(message, state, step):
        return
    field = {Form.color.state: "favorite_color", Form.hobby.state: "hobby",
             Form.place.state: "favorite_place"}[step.state]
    await _save_preference(message, state, field, (message.text or "").strip())


@dp.callback_query(Form.color, F.data.startswith("color:"))
async def cb_color(call: CallbackQuery, state: FSMContext):
    value = await _question_button(call, state, kb_color(), Form.color)
    if value is None:
        return
    await _save_preference(call.message, state, "favorite_color", value)
    await call.answer()


# ---------------------------------------------------------------------------
# Шаг 9: Хобби
# ---------------------------------------------------------------------------

@dp.callback_query(Form.hobby, F.data.startswith("hobby:"))
async def cb_hobby(call: CallbackQuery, state: FSMContext):
    value = await _question_button(call, state, kb_hobby(), Form.hobby)
    if value is None:
        return
    await _save_preference(call.message, state, "hobby", value)
    await call.answer()


# ---------------------------------------------------------------------------
# Шаг 10: Любимое место
# ---------------------------------------------------------------------------

@dp.callback_query(Form.place, F.data.startswith("place:"))
async def cb_place(call: CallbackQuery, state: FSMContext):
    value = await _question_button(call, state, kb_place(), Form.place)
    if value is None:
        return
    await _save_preference(call.message, state, "favorite_place", value)
    await call.answer()


async def _ask_photo(message: Message, state: FSMContext):
    data = await state.get_data()
    note = data.get("parent_note")
    note_text = (f"Сохранённое пожелание: {note[:200]}{'…' if len(note) > 200 else ''}"
                 if note else "По желанию можно добавить, что учесть в этой сказке.")
    await state.set_state(Form.photo_choice)
    await _answer_step(message, "ask_photo",
                       f"{note_text}\n\nИспользовать фото ребёнка для иллюстраций этой книги?\n"
                       f"Без фото — {STORY_PRICE_XTR} звёзд, с фото — {STORY_WITH_PHOTO_PRICE_XTR}.",
                       reply_markup=kb_photo_choice(data.get("form_nonce")))


@dp.callback_query(Form.profile_options, F.data.regexp(r"^(?:keep|edit):(?:continue|new):[1-9][0-9]{0,9}(?::[0-9a-f]{32})?$"))
async def profile_options(call: CallbackQuery, state: FSMContext):
    choice, mode, story, *nonce = call.data.split(":")
    data = await state.get_data()
    if (data.get("profile_selection_id") is not None or not nonce
            or data.get("form_nonce") != nonce[0]
            or data.get("story_mode") != mode or data.get("selected_story_id") != int(story)):
        await call.answer("Эта кнопка относится к другой анкете. Выберите книгу заново через /books.", show_alert=True)
        return
    if choice == "keep":
        await _ask_photo(call.message, state)
    else:
        await state.set_state(Form.purpose)
        await _answer_step(call.message, "ask_purpose", "Что вы хотите передать ребёнку этой сказкой?",
                           reply_markup=await _question_keyboard(state, kb_purpose()))
    await call.answer()


async def _current_form_button(call: CallbackQuery, state: FSMContext) -> bool:
    parts = call.data.split(":", 2)
    posted_key = parts[2] if len(parts) == 3 else None
    if (await state.get_data()).get("form_nonce") != posted_key:
        await call.answer("Эта кнопка относится к другой анкете.", show_alert=True)
        return False
    return True


@dp.callback_query(Form.photo_choice, F.data.regexp(r"^note:write(?::[0-9a-f]{32})?$"))
async def ask_parent_note(call: CallbackQuery, state: FSMContext):
    if not await _current_form_button(call, state):
        return
    if not await _text_step_current(state, Form.photo_choice):
        return
    before = await state.get_data()
    suffix = call.data.removeprefix("note:write")
    await state.set_state(Form.parent_note)
    try:
        await _send_text_question(call.message, state, Form.parent_note, None,
                                  "Что важно учесть в этой книге? Напишите пожелание одним сообщением.",
                                  reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                                      InlineKeyboardButton(text="Без пожелания", callback_data=f"note:clear{suffix}")]]))
    except (TelegramAPIError, asyncio.CancelledError, TextQuestionReceiptError):
        await _rollback_owned_text_transition(state, Form.photo_choice, Form.parent_note, before, before, {})
        raise
    await call.answer()


@dp.callback_query(Form.parent_note, F.data.regexp(r"^note:clear(?::[0-9a-f]{32})?$"))
async def clear_parent_note(call: CallbackQuery, state: FSMContext):
    if not await _current_form_button(call, state):
        return
    await state.update_data(parent_note=None)
    await _ask_photo(call.message, state)
    await call.answer()


@dp.message(Form.parent_note)
async def form_parent_note(message: Message, state: FSMContext):
    if not await _text_answer_current(message, state, Form.parent_note):
        return
    note = (message.text or "").strip()
    if not note or len(note) > 4000:
        await message.answer("Напишите пожелание текстом, до 4000 знаков, или нажмите «Без пожелания».")
        return
    await _advance_to_photo(message, state, Form.parent_note, parent_note=note)

# ---------------------------------------------------------------------------
# Шаг 11: Выбор — добавить фото или нет
# ---------------------------------------------------------------------------

@dp.callback_query(Form.photo_choice, F.data.regexp(r"^photo:(?:yes|no)(?::[0-9a-f]{32})?$"))
@dp.callback_query(Form.photo_upload, F.data.regexp(r"^photo:no(?::[0-9a-f]{32})?$"))
async def cb_photo_choice(call: CallbackQuery, state: FSMContext):
    if not await _current_form_button(call, state):
        return
    expected_form = _form_identity(await state.get_data())
    choice = call.data.split(":")[1]
    await call.message.edit_reply_markup(reply_markup=None)
    if _form_identity(await state.get_data()) != expected_form:
        return
    if choice == "yes":
        await state.set_state(Form.photo_upload)
        await call.message.answer(
            "Пришлите одно фото, на котором хорошо видно лицо ребёнка.\n"
            "Отправляя фото, вы разрешаете использовать его для иллюстраций этой книги. "
            "Для восстановления заказа сохраняется ссылка на файл в Telegram.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Продолжить без фото", callback_data=call.data.replace("photo:yes", "photo:no", 1))]]),
        )
    else:
        await state.update_data(photo_base64=None, photo_file_id=None,
                                photo_enabled=False, photo_consent=False)
        await call.message.answer("Анкета готова. Перейдём к оплате сказки.")
        await _request_payment(call.message, state, expected_form=expected_form)
    await call.answer()


# ---------------------------------------------------------------------------
# Шаг 12: Приём фото
# ---------------------------------------------------------------------------

@dp.message(Form.photo_upload, F.photo)
async def form_photo(message: Message, state: FSMContext):
    expected_form = _form_identity(await state.get_data())
    photo = message.photo[-1]
    # Persist only the Telegram reference with the invoice, never image bytes.
    # Download after the paid receipt is durable, so a bot restart is recoverable.
    await state.update_data(photo_base64=None, photo_file_id=photo.file_id,
                            photo_enabled=True, photo_consent=True)
    await message.answer("Фото получено. Перейдём к оплате сказки.")
    await _request_payment(message, state, expected_form=expected_form)


@dp.message(Form.photo_upload)
async def form_photo_wrong(message: Message, state: FSMContext):
    await message.answer("Пришлите изображение как фото или нажмите «Продолжить без фото» в предыдущем сообщении.")


# ---------------------------------------------------------------------------
# Вспомогательная: скачать и отправить картинку
# ---------------------------------------------------------------------------

_PRIVATE_MEDIA_NAME = re.compile(r"^[a-f0-9]{32}\.(?:png|jpg|jpeg|webp|pdf)$", re.I)


def _private_media_filename(locator: str, kind: str) -> str:
    """A story response is only a locator. Never fetch an arbitrary external URL."""
    if kind not in ("images", "stories"):
        raise ValueError("Unknown media kind")
    parsed = urlsplit(locator)
    expected = f"/files/{kind}/"
    if parsed.path.count("/") != 3 or not parsed.path.startswith(expected):
        raise ValueError("Unexpected media locator")
    filename = parsed.path[len(expected):]
    if not _PRIVATE_MEDIA_NAME.fullmatch(filename):
        raise ValueError("Invalid private media filename")
    if kind == "stories" and not filename.lower().endswith(".pdf"):
        raise ValueError("Expected PDF")
    if kind == "images" and filename.lower().endswith(".pdf"):
        raise ValueError("Expected image")
    return filename


async def _download_private_media(locator: str, kind: str) -> tuple[str, bytes]:
    if not BACKEND_INTERNAL_TOKEN or len(BACKEND_INTERNAL_TOKEN) < 32:
        raise RuntimeError("Private media access is not configured")
    filename = _private_media_filename(locator, kind)
    endpoint = f"{BACKEND_URL.rstrip('/')}/api/internal/files/{kind}/{filename}"
    async with httpx.AsyncClient(timeout=60) as client:
        response = await client.get(endpoint, headers={
            "X-Legend-Internal-Key": BACKEND_INTERNAL_TOKEN,
        })
        response.raise_for_status()
    content = response.content
    if not content or len(content) > 30 * 1024 * 1024:
        raise ValueError("Unexpected media size")
    if kind == "stories" and not content.startswith(b"%PDF-"):
        raise ValueError("Response is not a PDF")
    if kind == "images" and not (content.startswith(b"\x89PNG\r\n\x1a\n") or
                                  content.startswith(b"\xff\xd8\xff") or
                                  content.startswith(b"RIFF") and content[8:12] == b"WEBP"):
        raise ValueError("Response is not a supported image")
    return filename, content


async def _send_image(message: Message, img_url: str, caption: str = '', *, allowed=None) -> bool:
    try:
        filename, content = await _download_private_media(img_url, "images")
        if allowed is not None and not allowed():
            return False
        await message.answer_photo(
            photo=BufferedInputFile(content, filename=filename),
            caption=caption,
        )
        return True
    except Exception:
        return False


async def _send_pdf(message: Message, pdf_url: str, episode: int, *,
                    expected_sha256: str | None = None,
                    automatic_order: tuple[int, int, str] | None = None,
                    recovered: bool = False, choices_for_story: int | None = None) -> bool:
    """Manual retrieval is repeatable; an automatic paid send is at most once."""
    try:
        inbox = dp.refund_inbox
        guard_recipient = None
        ticket = None
        if inbox is not None:
            if message.chat.type != "private":
                return False
            guard_recipient = str(message.chat.id)
            ticket = inbox.delivery_ticket(guard_recipient)
            if ticket is None:
                return False

        def refund_allows_delivery():
            # Direct synthetic dispatcher tests do not start polling. In the
            # running bot the durable inbox is mandatory, including shutdown.
            if dp.refund_inbox is not inbox:
                return False
            if inbox is None:
                return not dp.refund_inbox_required
            return inbox.delivery_allowed(guard_recipient, ticket=ticket)

        if recovered and automatic_order is None:
            return False
        if not refund_allows_delivery():
            return False
        _, content = await _download_private_media(pdf_url, "stories")
        if expected_sha256 is not None and hashlib.sha256(content).hexdigest() != expected_sha256:
            return False
        filename = f"legendkids-episode-{episode}.pdf"
        # Prepare the exact attachment before reserving the one automatic attempt.
        attachment = BufferedInputFile(content, filename=filename)
        claim = None
        if automatic_order is not None:
            order_id, story_id, recipient = automatic_order
            if (type(order_id) is not int or order_id <= 0
                    or type(story_id) is not int or story_id <= 0
                    or message.chat.type != "private" or str(message.chat.id) != recipient
                    or not isinstance(expected_sha256, str)
                    or re.fullmatch(r"[0-9a-f]{64}", expected_sha256) is None):
                return False
            # The refund may have been committed locally during PDF download.
            if not refund_allows_delivery():
                return False
            response = await _checkout_request("delivery/reserve-recovered" if recovered else "delivery/reserve", {
                "order_id": order_id, "story_id": story_id,
                "external_user_id": recipient, "expected_sha256": expected_sha256,
            })
            claim = response.get("reservation")
            if (not isinstance(claim, dict)
                    or claim.get("order_id") != order_id or claim.get("story_id") != story_id
                    or claim.get("recipient") != recipient or claim.get("pdf_url") != pdf_url
                    or claim.get("pdf_sha256") != expected_sha256
                    or not isinstance(claim.get("token"), str)
                    or re.fullmatch(r"[0-9a-f]{32}", claim["token"]) is None):
                return False
        if automatic_order is None and inbox is not None:
            # The callback's first library authorization may already be stale.
            # Reauthorize the exact book after downloading, within the ticket.
            if (type(choices_for_story) is not int or choices_for_story <= 0
                    or not isinstance(expected_sha256, str)
                    or re.fullmatch(r"[0-9a-f]{64}", expected_sha256) is None
                    or not refund_allows_delivery()):
                return False
            book = await _checkout_request(f"library/{choices_for_story}", {
                "external_user_id": guard_recipient,
            })
            if (not isinstance(book, dict) or book.get("pdf_url") != pdf_url
                    or book.get("pdf_sha256") != expected_sha256
                    or book.get("episode_number") != episode):
                return False
        if claim is not None:
            # Automatic actions refer only to the authenticated reserved book.
            choices_for_story = story_id
        markup = {"reply_markup": kb_after_story(None, episode, "", choices_for_story)} if choices_for_story else {}
        # Recheck after the awaited reservation/download and immediately
        # before starting the transport. A consumed automatic reservation is
        # not retried; authorized manual retrieval remains possible later.
        if not refund_allows_delivery():
            return False
        sent = await message.answer_document(
            document=attachment,
            caption="Ваша персональная сказка в PDF",
            **markup,
        )
        if claim is None:
            return True
        # A timeout, malformed response or wrong chat must never be treated as
        # a positive receipt. The reservation remains consumed on all failures.
        chat = getattr(sent, "chat", None)
        document = getattr(sent, "document", None)
        message_id = getattr(sent, "message_id", None)
        if (getattr(chat, "type", None) != "private"
                or str(getattr(chat, "id", None)) != recipient
                or type(message_id) is not int or not 0 < message_id <= 2147483647
                or getattr(document, "file_name", None) != filename
                or getattr(document, "file_size", None) != len(content)
                or not isinstance(getattr(document, "file_id", None), str)
                or not document.file_id):
            return False
        receipt = {"order_id": order_id, "token": claim["token"], "message_id": message_id}
        # Only the idempotent acknowledgement may be retried, never the send.
        for _ in range(2):
            try:
                acknowledged = await _checkout_request("delivery/acknowledge", receipt)
                return acknowledged.get("acknowledged") is True
            except Exception:
                continue
        return False
    except Exception:
        return False

# Last callback route: old questionnaire and invoice buttons outlive the FSM.
dp.callback_query.register(unavailable_button)


@dp.message(Form.awaiting_payment)
async def awaiting_payment_fallback(message: Message):
    await message.answer(
        "Если звёзды уже списаны, повторно платить не нужно. "
        "Готовые книги — /books. Помощь с оплатой и возвратом — /paysupport. Новая сказка — /start."
    )


# ---------------------------------------------------------------------------
# Генерация сказки
# ---------------------------------------------------------------------------

async def _generate(trigger_message: Message, state: FSMContext, data: dict,
                    *, photo_file_id: str | None = None):
    # Only the backend's durable paid snapshot is accepted, never current FSM.
    data = dict(data)
    if not data.get("telegram_payment_charge_id"):
        await trigger_message.answer("Для этого заказа нет подтверждённой оплаты.")
        return
    if not BACKEND_INTERNAL_TOKEN or len(BACKEND_INTERNAL_TOKEN) < 32:
        await trigger_message.answer("Сервис временно не готов к выдаче книги. Платёж сохранён; не оплачивайте повторно.")
        return

    child_name      = data.get("child_name", "Герой")
    age             = data.get("age", 7)
    gender          = data.get("gender", "neutral")
    purpose         = data.get("purpose", "bedtime")
    style           = data.get("style", "auto")
    image_style     = data.get("image_style", "watercolor")
    animal          = data.get("favorite_animal", "кот")
    color           = data.get("favorite_color", "синий")
    hobby           = data.get("hobby", "рисование")
    place           = data.get("favorite_place", "лес")
    photo_b64       = None
    photo_enabled   = data.get("photo_enabled", False)
    photo_consent   = data.get("photo_consent", False)
    charge_id       = data.get("telegram_payment_charge_id")
    resume_pdf_only = data.get("resume_pdf_only") is True
    if photo_enabled and not resume_pdf_only:
        if not photo_consent or not photo_file_id:
            await trigger_message.answer(
                "Платёж сохранён, но согласованное фото недоступно. "
                "Заказ требует восстановления; повторно платить не нужно."
            )
            return
        try:
            file = await bot.get_file(photo_file_id)
            downloaded = await bot.download_file(file.file_path)
            photo_bytes = downloaded.read(10 * 1024 * 1024 + 1)
            if not photo_bytes or len(photo_bytes) > 10 * 1024 * 1024:
                raise ValueError("Photo is empty or too large")
            photo_b64 = base64.b64encode(photo_bytes).decode()
        except Exception:
            await trigger_message.answer(
                "Платёж сохранён, но фото пока не удалось получить из Telegram. "
                "Повторно платить не нужно; заказ требует восстановления."
            )
            return

    img_style_labels = {
        'watercolor': 'акварель', 'ghibli': 'Студия Гибли', 'soviet': 'Советская анимация',
        'pixar': 'Pixar', 'cartoon': 'мультик', 'storybook': 'книжная',
    }
    purpose_labels = {
        'brave': 'стать смелее', 'fear': 'справиться со страхом',
        'creativity': 'открыть творца в себе', 'friendship': 'научиться дружить',
        'confidence': 'поверить в себя', 'bedtime': 'уютная сказка на ночь',
    }

    try:
        await _answer_step(
            trigger_message, 'generating',
            f"✨ Создаю персональную сказку для {_genitive(child_name)}...\n\n"
            f"🎯 Цель: {purpose_labels.get(purpose, purpose)}\n"
            f"🐾 Любимое животное: {animal}\n"
            f"🎨 Любимый цвет: {color}\n"
            f"💪 Любимое занятие: {hobby}\n"
            f"🗺 Место приключений: {place}\n"
            f"🖼 Стиль иллюстраций: {img_style_labels.get(image_style, image_style)}\n\n"
            "Книга готовится. Чат можно закрыть; повторная оплата не нужна.",
        )
    except (TelegramAPIError, OSError):
        # Progress text and optional local step art are not payment or
        # generation prerequisites. The paid snapshot remains authoritative.
        pass

    payload = {
        "external_user_id": data["external_user_id"],
        "channel": "telegram",
        "child_name": child_name,
        "age": age,
        "gender": gender,
        "purpose": purpose,
        "style": style,
        "image_style": image_style,
        "favorite_animal": animal,
        "favorite_color": color,
        "hobby": hobby,
        "favorite_place": place,
        "photo_enabled": photo_enabled,
        "photo_consent": photo_consent,
        "child_id": data["child_id"],
        "order_id": data["order_id"],
        "parent_note": data.get("parent_note"),
    }
    for key in ("story_mode", "source_story_id"):
        if key in data:
            payload[key] = data[key]
    if photo_b64:
        payload["photo_base64"] = photo_b64
    if resume_pdf_only:
        payload["resume_pdf_only"] = True
    if charge_id:
        payload["telegram_payment_charge_id"] = charge_id

    try:
        async with httpx.AsyncClient(timeout=480) as client:
            resp = await client.post(f"{BACKEND_URL}/api/story/generate", json=payload, headers={"X-Legend-Internal-Key": BACKEND_INTERNAL_TOKEN})
            resp.raise_for_status()
            result = resp.json()
    except httpx.ReadTimeout:
        await trigger_message.answer(
            f"Платёж заказа №{data['order_id']} сохранён, но результат пока не получен. "
            "Не оформляйте новый заказ и не платите повторно."
        )
        return
    except httpx.HTTPStatusError as e:
        await trigger_message.answer(
            f"Не удалось получить книгу заказа №{data['order_id']} "
            f"(ошибка {e.response.status_code}). Платёж сохранён; повторная оплата не нужна."
        )
        return
    except Exception:
        await trigger_message.answer(
            f"Книга заказа №{data['order_id']} пока не получена. "
            "Платёж сохранён; повторная оплата не нужна."
        )
        return

    await _deliver_generated_book(trigger_message, state, data, result)


async def _deliver_generated_book(trigger_message: Message, state: FSMContext,
                                  data: dict, result: dict):
    # All initial previews and documents must go only to the paid buyer.
    sender = trigger_message.from_user
    if (sender is None or trigger_message.chat.type != "private"
            or trigger_message.chat.id != sender.id
            or str(sender.id) != data.get("external_user_id")):
        return
    child_name = data.get("child_name", "Герой")
    illustrations = result.get("images_urls")
    # Do not deliver a failed/incomplete paid order, including legacy records.
    if (result.get("status") != "ready" or not result.get("pdf_url")
            or not result.get("story_text")
            or not isinstance(illustrations, list) or len(illustrations) != 5
            or not all(isinstance(url, str) and url.strip() for url in illustrations)):
        await trigger_message.answer(
            "Оплата получена, но полная иллюстрированная книга пока не готова. "
            "Повторно платить не нужно. Заказ требует восстановления."
        )
        return

    story_text  = result.get("story_text", "")
    pdf_url     = result.get("pdf_url")
    cover_url, *chapter_urls = illustrations
    episode     = result.get("episode_number", 1)
    title       = result.get("title", "")
    next_hook   = result.get("next_hook")

    # Carry the refund generation across the PDF and all optional previews.
    inbox = dp.refund_inbox
    recipient = str(sender.id)
    preview_ticket = inbox.delivery_ticket(recipient) if inbox is not None else None

    def preview_allowed():
        if dp.refund_inbox is not inbox:
            return False
        if inbox is None:
            return not dp.refund_inbox_required
        return preview_ticket is not None and inbox.delivery_allowed(recipient, ticket=preview_ticket)

    class PreviewStopped(Exception):
        pass

    async def preview_answer(*args, **kwargs):
        if not preview_allowed():
            raise PreviewStopped()
        return await trigger_message.answer(*args, **kwargs)

    async def preview_image(url, **kwargs):
        if not preview_allowed():
            raise PreviewStopped()
        return await _send_image(trigger_message, url, allowed=preview_allowed, **kwargs)

    # Reuse the same ownership, technical PDF gate and byte digest as /books.
    # The generation response alone does not bind the later downloaded bytes.
    story_id = result.get("story_id")
    try:
        if type(story_id) is not int or story_id <= 0:
            raise ValueError("Invalid paid story ID")
        book = await _checkout_request(f"library/{story_id}", {
            "external_user_id": str(sender.id),
        })
        digest = book.get("pdf_sha256") if isinstance(book, dict) else None
        if (not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None
                or book.get("pdf_url") != pdf_url or book.get("episode_number") != episode):
            raise ValueError("Paid book verification failed")
    except (httpx.HTTPError, RuntimeError, ValueError):
        if not preview_allowed():
            return
        await trigger_message.answer(
            "Оплата получена, но книгу пока не удалось проверить. "
            "Повторно платить не нужно. Попробуйте /books позже."
        )
        return

    # Reserve and deliver the exact paid PDF before optional previews. A replay
    # (including an unknown transport outcome) may only use explicit /books.
    if not preview_allowed():
        return
    if not await _send_pdf(trigger_message, pdf_url, episode, expected_sha256=digest,
                           automatic_order=(data.get("order_id"), story_id, str(sender.id))):
        if not preview_allowed():
            return
        await trigger_message.answer(
            "Автоматическая выдача не подтверждена или уже была начата. "
            "Повторно платить не нужно. Готовую книгу можно получить через /books."
        )
        return

    # The paid PDF is the primary deliverable. Telegram may reject an optional
    # preview message (for example malformed generated Markdown) or photo.
    # Such a failure must not prevent the existing PDF from being delivered.
    preview_complete = True
    # Count the PDF, confirmation, five images, and optional intro/hook first.
    # The complete story is in the PDF; bound duplicate chat text to 14 total
    # delivery messages, even for long or legacy chapters.
    preview_text_budget = 14 - 2 - 5 - int(episode > 1) - int(bool(next_hook))
    try:
        if episode > 1:
            await preview_answer(
                f"📚 *Эпизод {episode}: продолжение приключений {_genitive(child_name)}!*\n\n"
                "История продолжается с того места, где остановилась...",
                parse_mode="Markdown",
            )

        # ── Разбиваем текст на главы ──────────────────────────────────────────
        # ── Обложка: images[0] с названием сказки ────────────────────────────
        if not await preview_image(cover_url, caption=f"📖 {title}"):
            preview_complete = False

        # ── Главы: картинка → текст (images[1-4] для первых 4 глав) ──────────
        # A legacy ready book may have a preface or mixed line endings.
        # Only a numbered heading uses a scene; the PDF retains all text.
        text = story_text.replace('\r\n', '\n').replace('\r', '\n').strip()
        parts = re.split(
            r"^[ \t]*(Глава[ \t]+(?:\d+|[IVXLCDM]+|первая|вторая|третья|четв[её]ртая|"
            r"пятая|шестая|седьмая|восьмая|девятая|десятая)\b[^\n]*)$",
            text, flags=re.MULTILINE | re.IGNORECASE,
        )
        scenes = iter(chapter_urls)
        for ch_title, ch_text in zip(["", *parts[1::2]], parts[::2]):
            scene = next(scenes, None) if ch_title else None
            if scene:
                if not await preview_image(scene, caption=ch_title.strip()[:1024]):
                    preview_complete = False

            full_chapter = (ch_title.strip() + '\n\n' + ch_text.strip()).strip()
            for i in range(0, len(full_chapter), 4000):
                if preview_text_budget <= 0:
                    preview_complete = False
                    break
                await preview_answer(full_chapter[i:i + 4000])
                preview_text_budget -= 1

        # ── Анонс следующей серии ─────────────────────────────────────────────
        if next_hook:
            await preview_answer(f"💫 _{next_hook}_", parse_mode="Markdown")

    except (TelegramAPIError, PreviewStopped):
        preview_complete = False

    confirmation = "Сказка доставлена документом выше. Его можно открыть повторно в этом чате."
    if not preview_complete:
        confirmation += " Предпросмотр в чате мог быть неполным; полная книга находится в PDF."
    try:
        await preview_answer(
            confirmation,
            reply_markup=kb_after_story(None, episode, child_name, story_id),
        )
    except (TelegramAPIError, PreviewStopped):
        # The verified document already contains the selected-book actions.
        pass
    # A late payment for an old invoice must not erase a newer questionnaire.
    current = await state.get_data()
    if (current.get("order_id") == data["order_id"]
            and current.get("profile_selection_id") is None):
        await state.clear()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

async def _dispatch_recovered_page(transport, after_story_id=0):
    """One bounded scan page, independent of updates and FSM state."""
    from functools import partial
    from types import SimpleNamespace

    page = await _checkout_request("delivery/pending", {"after_story_id": after_story_id})
    if not isinstance(page, dict):
        raise ValueError("Invalid delivery page")
    candidates = page.get("candidates")
    cursor = page.get("next_after_story_id")
    if (not isinstance(candidates, list) or len(candidates) > 16
            or "next_after_story_id" not in page
            or (cursor is not None and (type(cursor) is not int
                or not after_story_id < cursor <= 2147483647))):
        raise ValueError("Invalid delivery page")
    for item in candidates:
        if not isinstance(item, dict):
            continue
        order, story, episode = (item.get(k) for k in ("order_id", "story_id", "episode_number"))
        recipient, locator, digest = (item.get(k) for k in ("recipient", "pdf_url", "pdf_sha256"))
        if (any(type(n) is not int or not 0 < n <= 2147483647 for n in (order, story, episode))
                or story <= after_story_id or (cursor is not None and story > cursor)
                or not isinstance(recipient, str) or re.fullmatch(r"[1-9][0-9]{0,15}", recipient) is None
                or not isinstance(locator, str) or not locator
                or not isinstance(digest, str) or re.fullmatch(r"[a-f0-9]{64}", digest) is None):
            continue
        # The authenticated reserve-recovered call independently rechecks
        # eligibility, owner and exact PDF bytes. Never use a group destination.
        target = SimpleNamespace(chat=SimpleNamespace(type="private", id=int(recipient)),
                                 answer_document=partial(transport.send_document, chat_id=int(recipient)))
        await _send_pdf(target, locator, episode, expected_sha256=digest,
                        automatic_order=(order, story, recipient), recovered=True)
    return cursor if cursor is not None else 0


async def _recovered_delivery_loop(transport):
    import logging

    cursor = 0
    while True:
        try:
            cursor = await _dispatch_recovered_page(transport, cursor)
        except Exception:
            # Do not log family identifiers, document locators or auth headers.
            logging.getLogger(__name__).warning("Recovered delivery scan failed")
        await asyncio.sleep(15)


async def _refund_reconciliation_loop(inbox):
    while True:
        try:
            _, failed = await inbox.drain_once(_checkout_request)
            if failed:
                logging.getLogger(__name__).warning("Refund reconciliation remains pending")
        except Exception:
            logging.getLogger(__name__).warning("Refund inbox scan failed")
        await asyncio.sleep(2)


async def _recover_unstarted_order(data, photo_file_id, allowed):
    """No FSM, payment initiation or Telegram message; delivery has its own worker."""
    if (data.get('resume_unstarted_only') is not True or not allowed()
            or not BACKEND_INTERNAL_TOKEN or len(BACKEND_INTERNAL_TOKEN) < 32):
        return
    payload = dict(data)
    if photo_file_id is not None:
        file = await bot.get_file(photo_file_id)
        downloaded = await bot.download_file(file.file_path)
        photo_bytes = downloaded.read(10 * 1024 * 1024 + 1)
        if not photo_bytes or len(photo_bytes) > 10 * 1024 * 1024:
            raise ValueError('Photo is empty or too large')
        payload['photo_base64'] = base64.b64encode(photo_bytes).decode()
    if not allowed():
        return
    async with httpx.AsyncClient(timeout=480) as client:
        if not allowed():
            return
        response = await client.post(f"{BACKEND_URL.rstrip('/')}/api/story/generate", json=payload,
                                     headers={'X-Legend-Internal-Key': BACKEND_INTERNAL_TOKEN})
        response.raise_for_status()


async def _paid_reconciliation_loop(inbox, recovery=None):
    # The default remains receipt-only. An explicitly enabled headless worker
    # accepts at most one recovery offer, independently of reconciliation.
    while True:
        try:
            _, failed = await inbox.drain_once(_checkout_request, recovery=recovery)
            if failed:
                logging.getLogger(__name__).warning("Payment reconciliation remains pending")
        except Exception:
            logging.getLogger(__name__).warning("Payment inbox scan failed")
        await asyncio.sleep(2)


async def _run_bot():
    # A missing/unwritable durable directory is a startup error, not permission
    # to consume payment service events with memory-only state.
    path = os.getenv("LEGENDKIDS_REFUND_INBOX_PATH", "")
    if not path or not Path(path).is_absolute():
        raise RuntimeError("Configure an absolute persistent private refund inbox path")
    inbox = await asyncio.to_thread(RefundInbox, path)
    paid_inbox = await asyncio.to_thread(PaidReceiptInbox, inbox)
    dp.refund_inbox = inbox
    dp.paid_inbox = paid_inbox
    dp.refund_inbox_required = True
    delivery_enabled = os.getenv("LEGENDKIDS_AUTO_RECOVERY_DELIVERY") == "1"
    production_enabled = os.getenv("LEGENDKIDS_AUTO_RECOVERY_PRODUCTION") == "1"
    recovery = ProductionRecovery(inbox, _recover_unstarted_order) if delivery_enabled and production_enabled else None
    workers = [asyncio.create_task(_refund_reconciliation_loop(inbox)),
               asyncio.create_task(_paid_reconciliation_loop(paid_inbox, recovery))]
    if delivery_enabled:
        workers.append(asyncio.create_task(_recovered_delivery_loop(bot)))
    try:
        await dp.start_polling(bot)
    finally:
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        if recovery is not None:
            await recovery.close()
        dp.refund_inbox = None
        dp.paid_inbox = None


if __name__ == "__main__":
    asyncio.run(_run_bot())
