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
