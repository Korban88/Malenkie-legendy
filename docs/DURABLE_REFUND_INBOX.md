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

This patch is limited to durable receipt intake and replay. It does NOT yet
coordinate pending refunds with automatic or manual PDF delivery, nor protect
successful-payment events against the same outage, nor initiate real refunds.
Do not treat this draft as commercial readiness. Verify delivery gating,
multi-process behavior, end-to-end orders and recovery before release.
