"""Durable registration of successful Telegram payment events.

Uses the refund inbox's existing private SQLite file. This is a receipt
reconciler, not a payment initiator or a generation worker.
"""
import asyncio
import hashlib
import json
import logging
import re
import time

if __package__:
    from .refund_inbox import canonical
else:
    from refund_inbox import canonical


def paid_payload(message):
    paid = getattr(message, 'successful_payment', None)
    if paid is None or message.chat.type != 'private':
        return None
    owner = message.chat.id
    if (type(owner) is not int or owner <= 0 or message.from_user is None
            or type(message.from_user.id) is not int or message.from_user.id != owner):
        raise ValueError('Invalid private payment recipient')
    return dict(invoice_payload=paid.invoice_payload, external_user_id=str(owner),
                currency=paid.currency, total_amount=paid.total_amount,
                telegram_payment_charge_id=paid.telegram_payment_charge_id)


def _ready_receipt(receipt, payload):
    """Accept only the backend's committed, matching paid receipt."""
    invoice = re.fullmatch(r'lk1:([1-9][0-9]{0,18}):[a-f0-9]{32}', payload['invoice_payload'])
    if not invoice or not isinstance(receipt, dict) or receipt.get('status') != 'paid':
        raise ValueError('Invalid payment acknowledgement')
    order = receipt.get('order_id')
    child = receipt.get('child_id')
    ready = receipt.get('ready_story_id')
    generation = receipt.get('generation_payload')
    if (type(order) is not int or not 0 < order <= 2147483647 or order != int(invoice.group(1))
            or type(child) is not int or child <= 0 or type(receipt.get('replayed')) is not bool
            or 'ready_story_id' not in receipt or (ready is not None and (type(ready) is not int or ready <= 0))
            or not isinstance(generation, dict) or type(generation.get('order_id')) is not int
            or type(generation.get('child_id')) is not int
            or generation['order_id'] != order or generation['child_id'] != child
            or generation.get('external_user_id') != payload['external_user_id']
            or generation.get('telegram_payment_charge_id') != payload['telegram_payment_charge_id']
            or generation.get('channel') != 'telegram'):
        raise ValueError('Payment acknowledgement does not match the stored receipt')
    return ready is not None


class PaidReceiptInbox:
    def __init__(self, refund_inbox):
        self.storage = refund_inbox
        self._drain_lock = asyncio.Lock()
        with self.storage.db() as conn:
            conn.execute('''CREATE TABLE IF NOT EXISTS paid_inbox (
                digest TEXT PRIMARY KEY, payload TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                due REAL NOT NULL, registered INTEGER NOT NULL DEFAULT 0,
                done INTEGER NOT NULL DEFAULT 0)''')

    def enqueue(self, payload):
        body = canonical(payload)
        digest = hashlib.sha256(body.encode()).hexdigest()
        with self.storage.db() as conn:
            conn.execute('INSERT OR IGNORE INTO paid_inbox(digest,payload,due) VALUES(?,?,?)',
                         (digest, body, time.time()))
            self._prune_refunds(conn)
        return digest

    def capture(self, message):
        payload = paid_payload(message)
        return self.enqueue(payload) if payload is not None else None

    def has_pending_payment(self, recipient, invoice):
        # A successful Telegram update may already be durable here while the
        # backend still reports an unpaid invoice. Include receipts in backoff.
        with self.storage.db() as conn:
            return conn.execute(
                """SELECT 1 FROM paid_inbox WHERE done=0
                   AND json_extract(payload, '$.external_user_id')=?
                   AND json_extract(payload, '$.invoice_payload')=? LIMIT 1""",
                (recipient, invoice),
            ).fetchone() is not None

    @staticmethod
    def _prune_refunds(conn):
        # Only a positively reconciled, exact refund may retire a paid receipt.
        # A pending refund may need the payment to be registered first.
        conn.execute("UPDATE paid_inbox SET done=1,payload='' WHERE done=0 AND digest IN "
                     "(SELECT digest FROM refund_inbox WHERE done=1)")

    def pending(self, *, now=None, limit=16):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('Invalid scan limit')
        with self.storage.db() as conn:
            self._prune_refunds(conn)
            return conn.execute('SELECT digest,payload,attempts FROM paid_inbox WHERE done=0 AND due<=? '
                                'ORDER BY registered,due,digest LIMIT ?',
                                (time.time() if now is None else now, limit)).fetchall()

    def _record(self, digest, body, *, ready):
        with self.storage.db() as conn:
            self._prune_refunds(conn)
            # A committed receipt is not a completed book. Keep the original
            # minimal payload for restart recovery until a ready book or refund.
            conn.execute('UPDATE paid_inbox SET registered=1,attempts=0,due=?,done=?,payload=? '
                         'WHERE digest=? AND payload=? AND done=0',
                         (time.time()+60, int(ready), '' if ready else body, digest, body))

    def _retry(self, digest, body, attempts):
        with self.storage.db() as conn:
            self._prune_refunds(conn)
            conn.execute('UPDATE paid_inbox SET attempts=attempts+1,due=? '
                         'WHERE digest=? AND payload=? AND done=0',
                         (time.time()+min(300,2**min(attempts,8)),digest,body))

    async def drain_once(self, request, *, now=None, limit=16, recovery=None):
        confirmed = failed = 0
        async with self._drain_lock:
            for digest, body, attempts in await asyncio.to_thread(self.pending, now=now, limit=limit):
                payload = json.loads(body)
                ticket = (self.storage.delivery_ticket(payload['external_user_id'])
                          if recovery is not None else None)
                try:
                    response = await request('receipts', payload)
                    ready = _ready_receipt(response, payload)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    await asyncio.to_thread(self._retry,digest,body,attempts)
                    failed += 1
                else:
                    await asyncio.to_thread(self._record,digest,body,ready=ready)
                    confirmed += 1
                    if recovery is not None and not ready:
                        recovery.offer(response, payload, ticket)
        return confirmed, failed


class ProductionRecovery:
    """One optional headless attempt at a time; the durable inbox remains the queue.

    Only an explicitly eligible receipt authorizes an offer. The server must
    independently recheck the paid order under its lock before provider work.
    """
    def __init__(self, storage, generate):
        self.storage = storage
        self.generate = generate
        self.task = None
        self.closed = False

    def offer(self, receipt, payment, ticket):
        if self.closed or self.task is not None and not self.task.done():
            return False
        if ticket is None or receipt.get('production_recovery_eligible') is not True:
            return False
        if _ready_receipt(receipt, payment):
            return False
        data = dict(receipt['generation_payload'])
        mode, source = data.get('story_mode'), data.get('source_story_id')
        if (mode not in ('new', 'continue') or (mode == 'new' and source is not None)
                or (mode == 'continue' and (type(source) is not int or not 0 < source <= 2147483647))
                or data.get('resume_pdf_only') or data.get('photo_base64') is not None):
            return False
        photo = receipt.get('photo_file_id')
        if type(data.get('photo_enabled')) is not bool:
            return False
        if data['photo_enabled']:
            if data.get('photo_consent') is not True or not isinstance(photo, str) or not photo or len(photo) > 1024:
                return False
        elif photo is not None:
            return False
        owner = payment['external_user_id']

        def allowed():
            return not self.closed and self.storage.delivery_allowed(owner, ticket=ticket)

        if not allowed():
            return False
        data['resume_unstarted_only'] = True
        self.task = asyncio.create_task(self._run(data, photo, allowed))
        return True

    async def _run(self, data, photo, allowed):
        try:
            if allowed():
                await self.generate(data, photo, allowed)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Never log a private snapshot or assume a timeout did not spend.
            logging.getLogger(__name__).warning('Automatic production recovery remains unconfirmed')

    async def close(self):
        self.closed = True
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
