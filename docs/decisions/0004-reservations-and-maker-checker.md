# Decision 0004: reservations and maker-checker payouts

## Decision

Refunds and payouts reserve merchant payable funds before provider work is scheduled. Reservations are owned by exactly one operation request and transition once from active to consumed or released. Successful provider facts consume the reservation and post the journal in the same transaction; definitive failures release it. Unknown outcomes retain the hold.

All financial writers use one lock order: merchant account rows, payment row, refund or payout row, operation row, reservation row. Locked selects use `populate_existing` so the in-memory state reflects the lock acquisition. Merchant availability is payable credits less payable debits less active reservations. Refund capacity is captured gross less successful refunds less active refund holds.

Payout request and approval are separate actions. Approval requires a current reviewer membership and a user id distinct from the requester, even when the requester later changes role or session. API-key requests retain the key creator identity when known. A single reconciliation hold function gates payout approval and dispatch until statement reconciliation is available.

Payout dispatch uses the same provider resolver as worker delivery and scheduler recovery. The first provider attempt checks the active hold, available funds and reconciliation hold while holding the standard rows. A held dispatch stays accepted and is scheduled for another check. Once an HTTP attempt has been persisted, recovery always continues against the stable provider reference.

Browser sessions and API keys share one route authorization dependency. Session activity reads do not lock the session row. `last_seen_at` is touched in a short independent transaction no more than once per minute, and an active session keeps its 30-minute idle window while the 12-hour absolute expiry remains fixed. Login counters use separate PostgreSQL account and client buckets.

The API only trusts `X-Forwarded-For` when the immediate client address matches `LEDGERFLOW_TRUSTED_PROXY`. Set that variable to the exact address of a trusted local reverse proxy. Leave it empty when clients connect directly; forwarded headers are then ignored.

## Trade-offs

- A reservation is not accounting activity and therefore creates no journal. Its history is retained for audit.
- PostgreSQL uniqueness protects reservation ownership for the full lifetime of each refund or payout, while row locks serialize balance calculations.
- A database trigger allows only active-to-consumed or active-to-released reservation transitions.
- The app role receives column-level updates for state transitions. `accounts.lock_version` exists only to grant the row-lock privilege required by `SELECT FOR UPDATE`; a check constraint fixes it to zero.
- The reconciliation hold currently returns no hold because Milestone 4 has not yet introduced reconciliation exceptions; the single function is the integration point.
