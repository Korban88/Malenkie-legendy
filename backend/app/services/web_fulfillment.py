"""Fulfil verified, closed web orders from a private, pre-approved book package.

The book_operator command atomically publishes <WEB_APPROVED_BOOKS_DIR>/
<checkout_digest>/ with book.json, 01.png (cover) and 02.png ... 05.png.
The directory is trusted operator storage, never an upload or web route.
There is deliberately no fallback to online generation.
"""
import asyncio
import hashlib
import logging
import os
import re
import tempfile
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from PIL import Image
from pydantic import BaseModel, ConfigDict, Field

from ..book_release import EXPECTED_IMAGES
from ..editorial_review import digest as editorial_digest
from ..models import Order
from ..story_structure import require_four_chapters
from .web_recovery_candidates import find_unstarted_web_candidates
from .yookassa_test_readback import DIGEST

log = logging.getLogger(__name__)
PAGE_SIZE = 25
POLL_SECONDS = 5
APPROVED_EDITION = 'approved_edition_sha256_v1'


class Manuscript(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, str_strip_whitespace=True)
    version: int = Field(ge=1, le=1)
    quote_digest: str = Field(pattern=r'^[0-9a-f]{64}$')
    title: str = Field(min_length=1, max_length=250)
    story_text: str = Field(min_length=1, max_length=100_000)
    next_hook: str = Field(min_length=1, max_length=2000)
    image_sha256: list[str] = Field(min_length=EXPECTED_IMAGES, max_length=EXPECTED_IMAGES)
    recap: list[str] = Field(default_factory=list)
    memory: dict = Field(default_factory=dict)


@dataclass(frozen=True)
class ApprovedBook:
    manuscript: Manuscript
    image_urls: list[str]
    account_id: str

    def check_order(self, order: Order) -> None:
        # Recheck under the order lock, after the handoff's transaction boundary.
        if (order.provider != 'link' or order.meta.get('prepared_input_v1') != self.manuscript.quote_digest
                or order.meta.get('yookassa_test_receipt_v1', {}).get('account_id') != self.account_id):
            raise ValueError('Approved book does not belong to this receipt')
        # Legacy packages predate the operator. Once pinned, even a malformed
        # or null digest must fail closed. Hash the same object we will render.
        if (APPROVED_EDITION in order.meta
                and order.meta[APPROVED_EDITION] != editorial_digest(self.manuscript.model_dump())):
            raise ValueError('Manuscript differs from the approved edition')


def _read_file(path: Path, limit: int) -> bytes:
    if path.is_symlink() or not path.is_file() or path.resolve().parent != path.parent:
        raise ValueError('Invalid approved file')
    with path.open('rb') as source:
        content = source.read(limit + 1)
    if not content or len(content) > limit:
        raise ValueError('Invalid approved file size')
    return content


def _store_image(directory: Path, digest: str, content: bytes) -> str:
    # Keep an immutable, order-specific copy available after a restart. A
    # retried import names the same bytes identically even if its DB work rolled back.
    filename = hashlib.sha256(bytes.fromhex(digest) + content).hexdigest()[:32] + '.png'
    target = directory / filename
    if target.exists():
        if _read_file(target, len(content)) != content:
            raise ValueError('Stored illustration mismatch')
    else:
        output = tempfile.NamedTemporaryFile(dir=directory, delete=False)
        temp = Path(output.name)
        try:
            with output:
                output.write(content)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temp, target)
        finally:
            temp.unlink(missing_ok=True)
    return '/files/images/' + filename


def read_illustration(path: Path, expected: str | None = None) -> bytes:
    image = _read_file(path, 15 * 1024 * 1024)
    if expected is not None and hashlib.sha256(image).hexdigest() != expected:
        raise ValueError('Approved illustration changed')
    with Image.open(BytesIO(image)) as decoded:
        if decoded.format != 'PNG' or decoded.width * decoded.height > 20_000_000:
            raise ValueError('Invalid approved illustration')
        decoded.verify()
    return image


def load_approved_book(root: Path, digest: str, settings) -> ApprovedBook | None:
    if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
        raise ValueError('Invalid checkout digest')
    folder = root / digest
    manifest = folder / 'book.json'
    if not manifest.exists():
        return None
    if folder.is_symlink() or folder.resolve().parent != root:
        raise ValueError('Invalid approved book directory')
    book = Manuscript.model_validate_json(_read_file(manifest, 512 * 1024))
    if book.quote_digest != digest:
        raise ValueError('Approval belongs to another order')
    require_four_chapters(book.story_text)
    images = Path(settings.images_dir).resolve()
    images.mkdir(parents=True, exist_ok=True)
    urls = []
    for index, expected in enumerate(book.image_sha256, start=1):
        image = read_illustration(folder / f'{index:02}.png', expected)
        urls.append(_store_image(images, digest, image))
    return ApprovedBook(book, urls, settings.web_yookassa_test_account_id)


def approved_root(settings) -> Path:
    root = Path(settings.web_approved_books_dir)
    if (not root.is_absolute() or not root.is_dir()
            or not settings.web_checkout_origin or not settings.web_yookassa_test_readback_enabled
            or not re.fullmatch(r'[0-9]{1,32}', settings.web_yookassa_test_account_id)):
        raise ValueError('Approved books require a private directory and configured test checkout')
    return root.resolve()


class ApprovedBookWorker:
    """Scan once per interval, without letting a missing package block other families."""

    def __init__(self, settings, session_factory):
        self.root = approved_root(settings)
        self.workspace = None
        if getattr(settings, 'web_editorial_workspace', ''):
            from ..book_operator import private_workspace
            self.workspace = private_workspace(settings, settings.web_editorial_workspace)
        self.settings = settings
        self.session_factory = session_factory
        self.cursor = 0

    def _fulfill(self, db, payload):
        from .story_service import generate_story

        order = db.get(Order, payload['order_id'])
        if order.meta['yookassa_test_receipt_v1']['account_id'] != self.settings.web_yookassa_test_account_id:
            raise ValueError('Another test shop')
        digest = order.meta['prepared_input_v1']
        pinned = APPROVED_EDITION in order.meta
        db.rollback()
        if self.workspace:
            if not (self.root / digest).exists():
                from ..book_production import advance_desk
                advance_desk(self.settings, self.session_factory, payload['order_id'], self.workspace)
            if not pinned:
                # Approval can have committed during advance_desk. Re-read the
                # pin rather than trusting files copied into this directory.
                current = db.get(Order, payload['order_id'], populate_existing=True)
                if current is None or APPROVED_EDITION not in current.meta:
                    return
                db.rollback()
        approved = load_approved_book(self.root, digest, self.settings)
        if approved is not None:
            generate_story(db, payload, approved_book=approved)

    def tick(self) -> bool:
        """Return whether another page should be scanned before sleeping."""
        from .story_service import dispatch_verified_web_order

        with self.session_factory() as db:
            candidates = find_unstarted_web_candidates(db, after_order_id=self.cursor, limit=PAGE_SIZE)
        for order_id, owner_id in candidates:
            self.cursor = order_id
            try:
                with self.session_factory() as db:
                    dispatch_verified_web_order(db, order_id=order_id, owner_id=owner_id,
                                                generate=self._fulfill)
            except Exception as exc:
                # Never log receipt data, manuscript, filesystem paths or a child's name.
                log.warning('Approved book deferred for order %d (%s)', order_id, type(exc).__name__)
        if len(candidates) == PAGE_SIZE:
            return True
        self.cursor = 0
        return False

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                if await asyncio.to_thread(self.tick):
                    continue
            except Exception as exc:
                log.warning('Approved book scan unavailable (%s)', type(exc).__name__)
            try:
                await asyncio.wait_for(stop.wait(), timeout=POLL_SECONDS)
            except asyncio.TimeoutError:
                pass
