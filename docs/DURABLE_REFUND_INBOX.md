# Durable confirmed-refund intake

Draft-only configuration: `LEGENDKIDS_REFUND_INBOX_PATH` must be an absolute
path in a dedicated private persistent directory (0700; SQLite file 0600).
A missing or invalid path stops polling at startup. No deployment configuration
is changed by this patch. Use a single polling process and persistent volume.
No real payment or refund is initiated by this code.

The aiogram 3.15.0 polling iterator is wrapped before the next offset can
acknowledge an incoming refund. The worker retries the protected refund receipt
API. The SQLite record is scrubbed after the authenticated positive receipt.
The existing backend owns order and amount validation; idempotency is still
required on the backend. A storage failure stops the polling iterator instead
of consuming the update. A supervisor must restart the process after repair.

Pending local refunds pause both automatic and manual PDF transport for the
affected recipient, including while a retry is in backoff. The check is made
before download, before automatic reservation and immediately before sending.
Other recipients can still receive their books. A process-local per-recipient
ticket is captured before delivery I/O and invalidated by a new durable receipt,
even if that receipt has already been reconciled by the time I/O completes.
A manual send reauthorizes the exact book through the protected library after
download, within the ticket. An automatic reservation consumed before a
refund is not retried; later authorized manual retrieval remains possible.
An unreadable inbox fails closed; a failed enqueue latches delivery closed in
that process until restart. Backend authorization and refund state remain
authoritative.

This is a single-process delivery gate, not a way to recall a document whose
transport has already started. It does not guard other independent processes,
initiate real refunds, or protect successful-payment events against outages.
Do not treat this draft as commercial readiness. Verify full orders and
recovery before release.


## Successful-payment reconciliation (draft)

The same persistent SQLite file now includes a paid receipt table. A private
successful-payment update is committed before the polling iterator yields it.
A bounded reconciliation loop retries the existing authenticated receipts
endpoint after a timeout or restart; it does not initiate a payment, invoke a
model, or send a book. A response must match the invoice order, child, payer,
and charge. Registration without a ready story retains the minimal receipt for
recovery. A ready story response retires the receipt payload, not the delivery
obligation. A confirmed exact refund also retires the payload; an unresolved
refund does not prevent registering the original charge. Completed digests
prevent replay from resurrecting an event.

The existing successful-payment handler still starts generation on live
updates. This change does not yet restart generation when the process stopped
after receipt registration but before generation. A subsequent recovery
worker must use the authoritative paid snapshot, enforce generation budgets and
refund eligibility, and avoid reissuing provider work after a partial failure.
Unsupported legacy invoices and rejected receipts still need operator
reconciliation. Do not equate this local SQLite test or backend receipt status
with a complete, delivered family order.
