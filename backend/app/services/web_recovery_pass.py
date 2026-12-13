"""One explicitly bounded synthetic web recovery page; never registered at startup."""
from dataclasses import dataclass


@dataclass(frozen=True)
class RecoveryPage:
    next_after_order_id: int
    examined: int
    handed_off: int
    no_longer_eligible: int
    rejected_receipt: int


def run_isolated_web_recovery_page(settings, session_factory, *, after_order_id: int,
                                   limit: int, test_generate) -> RecoveryPage:
    """Advance across rejected receipts without calling a real provider.

    This is a manual test seam, not a scheduler or spend authorization. A
    handoff is not a completed book. Unexpected errors, including any error
    after invoking the executor, abort the page instead of being swallowed.
    """
    from ..routers.web_parent_session import (
        _require_isolated_test_executor, _require_separate_parent_issuer,
        recover_isolated_web_order,
    )
    from .web_recovery_candidates import find_unstarted_web_candidates
    from .web_test_invoice import InvalidTestPaymentEvidence

    _require_separate_parent_issuer(settings)
    _require_isolated_test_executor(settings, test_generate)
    with session_factory() as db:
        candidates = find_unstarted_web_candidates(db, after_order_id=after_order_id, limit=limit)
    cursor = after_order_id
    handed_off = ineligible = rejected = 0
    for order_id, owner_id in candidates:
        invoked = False

        def tracked_generate(db, payload):
            nonlocal invoked
            invoked = True
            return test_generate(db, payload)

        try:
            dispatched = recover_isolated_web_order(settings, session_factory,
                order_id=order_id, owner_id=owner_id, test_generate=tracked_generate)
        except InvalidTestPaymentEvidence:
            if invoked:
                raise
            rejected += 1
        else:
            if dispatched:
                handed_off += 1
            else:
                ineligible += 1
        cursor = order_id
    return RecoveryPage(cursor, len(candidates), handed_off, ineligible, rejected)

def run_isolated_web_recovery_batch(settings, session_factory, *, limit: int,
                                    scan_limit: int, test_generate) -> RecoveryPage:
    """One bounded scan; limit caps handoffs, scan_limit caps examined orders."""
    if (type(limit) is not int or not 1 <= limit <= 100 or
            type(scan_limit) is not int or not limit <= scan_limit <= 1000):
        raise ValueError('Invalid recovery budget')
    cursor = examined = handed_off = ineligible = rejected = 0
    while handed_off < limit and examined < scan_limit:
        size = min(limit - handed_off, scan_limit - examined)
        page = run_isolated_web_recovery_page(settings, session_factory,
            after_order_id=cursor, limit=size, test_generate=test_generate)
        if page.examined and page.next_after_order_id <= cursor:
            raise RuntimeError('Recovery cursor did not advance')
        cursor = page.next_after_order_id
        examined += page.examined
        handed_off += page.handed_off
        ineligible += page.no_longer_eligible
        rejected += page.rejected_receipt
        if page.examined < size:
            break
    return RecoveryPage(cursor, examined, handed_off, ineligible, rejected)


def make_isolated_web_recovery_lifespan(settings, session_factory, *, limit: int, test_generate,
                                        scan_limit: int | None = None):
    """Opt-in bounded synthetic startup only, never the default app.

    No default executor, periodic retries, provider access, or spend authorization.
    A failure aborts startup; a new isolated startup revalidates durable claims.
    A backlog beyond the scan budget needs a separate explicit recovery decision.
    """
    import asyncio
    from contextlib import asynccontextmanager
    from ..routers.web_parent_session import (
        _require_isolated_test_executor, _require_separate_parent_issuer,
    )

    _require_separate_parent_issuer(settings)
    _require_isolated_test_executor(settings, test_generate)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('Invalid recovery page')
    if scan_limit is None:
        scan_limit = limit
    if type(scan_limit) is not int or not limit <= scan_limit <= 1000:
        raise ValueError('Invalid recovery budget')

    @asynccontextmanager
    async def lifespan(app):
        app.state.isolated_web_recovery_page = None
        result = await asyncio.to_thread(
            run_isolated_web_recovery_batch, settings, session_factory,
            limit=limit, scan_limit=scan_limit, test_generate=test_generate,
        )
        app.state.isolated_web_recovery_page = result
        yield

    return lifespan
