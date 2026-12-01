"""Durable private inbox for confirmed incoming Telegram refund events.

No outgoing refund/payment API calls. The backend is the source of truth.
Use a dedicated persistent private directory and a single polling process.
"""
import asyncio
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from contextlib import aclosing, contextmanager
from pathlib import Path

FIELDS = ('invoice_payload', 'external_user_id', 'currency', 'total_amount',
          'telegram_payment_charge_id')


def canonical(payload):
    if set(payload) != set(FIELDS):
        raise ValueError('Invalid refund fields')
    if any(type(payload[k]) is not str or not 1 <= len(payload[k]) <= 128
           for k in FIELDS if k != 'total_amount'):
        raise ValueError('Invalid refund identifiers')
    if payload['currency'] != 'XTR' or type(payload['total_amount']) is not int or payload['total_amount'] <= 0:
        raise ValueError('Invalid refund amount or currency')
    owner = payload['external_user_id']
    if not owner.isascii() or not owner.isdecimal() or owner.startswith('0') or len(owner) > 16:
        raise ValueError('Invalid private recipient')
    return json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=True)


def refund_payload(message):
    refund = getattr(message, 'refunded_payment', None)
    if refund is None or message.chat.type != 'private':
        return None
    if type(message.chat.id) is not int or message.chat.id <= 0:
        raise ValueError('Invalid private refund recipient')
    return {
        'invoice_payload': refund.invoice_payload,
        'external_user_id': str(message.chat.id),
        'currency': refund.currency,
        'total_amount': refund.total_amount,
        'telegram_payment_charge_id': refund.telegram_payment_charge_id,
    }


class RefundInbox:
    def __init__(self, path):
        self.path = Path(path).absolute()
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        if self.path.parent.stat().st_mode & 0o077:
            raise PermissionError('Refund inbox directory is not private')
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        try:
            st = os.fstat(fd)
            self._storage_identity = (st.st_dev, st.st_ino)
        finally:
            os.close(fd)
        self._drain_lock = asyncio.Lock()
        # A receipt can be reconciled while an authorized send awaits I/O.
        # Keep a process-local generation per recipient so that clearing
        # the pending row cannot reopen that already-started delivery.
        self._delivery_lock = threading.RLock()
        self._delivery_versions = {}
        self._write_failed = False
        with self.db() as conn:
            conn.execute('''CREATE TABLE IF NOT EXISTS refund_inbox (
                digest TEXT PRIMARY KEY, payload TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                due REAL NOT NULL, done INTEGER NOT NULL DEFAULT 0)''')

    def _check_storage_identity(self):
        # A valid but different database at the same path must not erase a
        # pending refund or reopen an already authorized delivery in this process.
        try:
            st = self.path.lstat()
            if self.path.is_symlink() or st.st_mode & 0o077:
                raise PermissionError('Refund inbox file is not private')
            if (st.st_dev, st.st_ino) != self._storage_identity:
                raise OSError('Refund inbox storage identity changed')
        except OSError:
            self._write_failed = True
            raise

    @contextmanager
    def db(self):
        self._check_storage_identity()
        # Never silently create a replacement database after a storage failure.
        conn = sqlite3.connect(self.path.as_uri() + '?mode=rw', uri=True, timeout=5)
        try:
            self._check_storage_identity()
            conn.execute('PRAGMA synchronous=FULL')
            conn.execute('PRAGMA secure_delete=ON')
            with conn:
                yield conn
        finally:
            conn.close()

    def enqueue(self, payload):
        body = canonical(payload)
        digest = hashlib.sha256(body.encode()).hexdigest()
        with self._delivery_lock:
            try:
                with self.db() as conn:
                    inserted = conn.execute(
                        'INSERT OR IGNORE INTO refund_inbox(digest,payload,due) VALUES(?,?,?)',
                        (digest, body, time.time()),
                    ).rowcount == 1
            except Exception:
                # A failed durable write stops polling. Do not start new
                # deliveries from this process before it is repaired/restarted.
                self._write_failed = True
                raise
            if inserted:
                owner = payload['external_user_id']
                self._delivery_versions[owner] = self._delivery_versions.get(owner, 0) + 1
        return digest

    def pending(self, *, now=None, limit=16):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('Invalid scan limit')
        with self.db() as conn:
            return conn.execute('SELECT digest,payload,attempts FROM refund_inbox WHERE done=0 AND due<=? ORDER BY due,digest LIMIT ?',
                                (time.time() if now is None else now, limit)).fetchall()

    def delivery_ticket(self, recipient):
        """Capture a generation before any awaited delivery authorization."""
        with self._delivery_lock:
            if not self.delivery_allowed(recipient):
                return None
            return self._delivery_versions.get(recipient, 0)

    def delivery_allowed(self, recipient, *, ticket=None):
        """Conservative recipient-scoped pause until all refunds are recorded.

        Backoff controls when a receipt is retried, not whether a book can
        be sent. A missing or unreadable local inbox must fail closed.
        A ticket also rejects a refund that arrived and was already reconciled
        after the authorization began. Tickets never leave this process.
        """
        if not isinstance(recipient, str) or re.fullmatch(r'[1-9][0-9]{0,15}', recipient) is None:
            return False
        with self._delivery_lock:
            if self._write_failed or (ticket is not None
                    and ticket != self._delivery_versions.get(recipient, 0)):
                return False
            try:
                with self.db() as conn:
                    return conn.execute(
                        "SELECT 1 FROM refund_inbox WHERE done=0 "
                        "AND json_extract(payload, '$.external_user_id')=? LIMIT 1",
                        (recipient,),
                    ).fetchone() is None
            except (sqlite3.Error, OSError):
                return False

    def retry(self, digest, body, attempts):
        with self.db() as conn:
            conn.execute('UPDATE refund_inbox SET attempts=attempts+1,due=? WHERE digest=? AND payload=? AND done=0',
                         (time.time()+min(300,2**min(attempts,8)),digest,body))

    def acknowledge(self, digest, body):
        # A duplicate cannot resurrect a confirmed receipt. Keep no full payload
        # after positive persistence by the protected backend.
        with self.db() as conn:
            conn.execute("UPDATE refund_inbox SET done=1,payload='' WHERE digest=? AND payload=? AND done=0",
                         (digest,body))

    async def drain_once(self, request, *, now=None, limit=16):
        confirmed = failed = 0
        async with self._drain_lock:
            for digest, body, attempts in await asyncio.to_thread(self.pending, now=now, limit=limit):
                try:
                    payload = json.loads(body)
                    receipt = await request('refund-receipts', payload)
                    invoice = re.fullmatch(r'lk1:([1-9][0-9]{0,18}):[a-f0-9]{32}', payload['invoice_payload'])
                    if (not invoice or not isinstance(receipt,dict) or receipt.get('status') != 'refunded'
                        or type(receipt.get('order_id')) is not int
                        or not 0 < receipt['order_id'] <= 2147483647
                        or receipt['order_id'] != int(invoice.group(1))
                        or type(receipt.get('replayed')) is not bool):
                        raise ValueError('Invalid refund acknowledgement')
                except asyncio.CancelledError:
                    raise
                except Exception:
                    await asyncio.to_thread(self.retry,digest,body,attempts)
                    failed += 1
                else:
                    await asyncio.to_thread(self.acknowledge,digest,body)
                    confirmed += 1
        return confirmed, failed


async def persist_before_yield(updates, inbox, *, paid_inbox=None):
    """Persist before the underlying aiogram iterator can advance its offset."""
    async with aclosing(updates):
        async for update in updates:
            message = getattr(update, 'message', None)
            payload = refund_payload(message)
            if payload is not None:
                await asyncio.to_thread(inbox.enqueue, payload)
            if paid_inbox is not None and getattr(message, 'successful_payment', None) is not None:
                await asyncio.to_thread(paid_inbox.capture, message)
            yield update
