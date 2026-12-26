"""Opt-in, GET-only reconciliation for previously bound web test invoices."""
import asyncio
import logging
from contextlib import suppress
from threading import Event

from sqlalchemy import select

from ..models import Child, Order, User
from .web_test_invoice import CANCELLATION_KEY, confirm_test_invoice
from .yookassa_test_readback import ReadbackRejected, VerifiedFullTestRefund, VerifiedTestCancellation
from .yookassa_test_transport import TestShopTransport

log = logging.getLogger(__name__)
PAGE_PER_STATUS = 8
POLL_SECONDS = 30
REQUEST_GAP_SECONDS = 1


class WebPaymentReconciler:
    """Confirm abandoned checkouts and check paid orders for full refunds.

    No payment creation, capture, refund initiation, generation or delivery.
    The existing confirmation service rechecks the binding under the order
    lock, including when another worker or the browser won the race.
    """

    def __init__(self, settings, session_factory):
        if (settings.web_yookassa_test_reconciliation_enabled is not True
                or not settings.web_checkout_origin
                or settings.web_yookassa_test_readback_enabled is not True):
            raise ValueError('Reconciliation requires the closed test checkout and readback')
        self._account = settings.web_yookassa_test_account_id
        self._secret = settings.web_yookassa_test_secret
        # Reuse the transport's strict test-shop credential validation, without I/O.
        TestShopTransport(enabled=True, account_id=self._account, secret=self._secret)
        self._sessions = session_factory
        self._cursors = {'created': 0, 'paid': 0}
        self._stopped = Event()

    def _page(self):
        # Separate keyset cursors keep old paid orders from delaying new payments.
        # Collect both queues before confirmation so a newly paid order isn't
        # read twice in one pass. No discovery session is held across HTTPS.
        candidates = {}
        with self._sessions() as db:
            for status, cursor in self._cursors.items():
                rows = db.execute(select(Order.id, Order.user_id)
                    .join(User, Order.user_id == User.id)
                    .join(Child, Order.child_id == Child.id)
                    .where(
                        Order.id > cursor, Order.status == status,
                        Order.provider == 'link', Order.tariff == 'story',
                        User.channel == 'web', User.external_id.startswith('web:'),
                        Child.user_id == Order.user_id, Order.provider_payment_id != '',
                        Order.meta['yookassa_test_invoice_v1']['account_id'].as_string() == self._account,
                        Order.meta[CANCELLATION_KEY].as_string().is_(None),
                        Order.meta['yookassa_test_full_refund_v1'].as_string().is_(None),
                    ).order_by(Order.id).limit(PAGE_PER_STATUS + 1)).all()
                batch = rows[:PAGE_PER_STATUS]
                candidates.update(batch)
                self._cursors[status] = batch[-1].id if len(rows) > PAGE_PER_STATUS else 0
        return candidates

    def _verify(self, order_id: int, owner_id: int):
        if self._stopped.is_set():
            return
        with self._sessions() as db:
            confirm_test_invoice(db, order_id=order_id, owner_id=owner_id,
                                 account_id=self._account, secret=self._secret,
                                 stop_requested=self._stopped.is_set)

    async def reconcile_page(self):
        candidates = await asyncio.to_thread(self._page)
        for index, (order_id, owner_id) in enumerate(candidates.items()):
            if index:
                await asyncio.sleep(REQUEST_GAP_SECONDS)
            try:
                await asyncio.to_thread(self._verify, order_id, owner_id)
            except (VerifiedFullTestRefund, VerifiedTestCancellation):
                # Terminal evidence was committed before the exception.
                continue
            except ReadbackRejected:
                # Includes pending payments. A later pass checks again.
                log.debug('Test payment unconfirmed for order %d', order_id)
            except Exception as exc:
                # Never log payloads, credentials or database parameters.
                log.warning('Test payment deferred for order %d (%s)', order_id, type(exc).__name__)

    async def _poll(self):
        while True:
            try:
                await self.reconcile_page()
            except Exception as exc:
                log.warning('Test payment scan unavailable (%s)', type(exc).__name__)
            await asyncio.sleep(POLL_SECONDS)

    async def run(self, stop: asyncio.Event):
        if stop.is_set():
            return
        poll = asyncio.create_task(self._poll())
        try:
            await stop.wait()
        finally:
            self._stopped.set()
            poll.cancel()
            with suppress(asyncio.CancelledError):
                await poll
