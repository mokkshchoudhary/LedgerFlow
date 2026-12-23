# Decision 0009: Durable demo runs and read-only showcase

Demo runs and their six step rows are stored in the application database. A database lease and
row lock claim each advance, so an API restart or a competing browser can resume without repeating
an already claimed action. Step work runs in a three-thread executor owned by the API process;
transactions close before provider, broker, or reconciliation work starts. PostgreSQL notifications
wake operation, callback, and CLI progress waits with bounded deadlines.

Each run owns a new merchant and three zero-balance accounts. It uses the ordinary payment,
refund, payout, posting, and reconciliation domain services. Faults are set through the processor's
local admin HTTP API, scoped to the run merchant, and deleted when the callback step completes or
any step fails. The processor's own inspector supplies provider operation counts.

Showcase sessions have a persisted `showcase` kind. The shared actor dependency rejects every
non-read HTTP method for that session kind, including future merchant routes that use the dependency.
Only memberships attached to completed demo-run merchants are returned to the showcase user.

The processor admin token is required by the API configuration only when the demo feature flag is
enabled. Demo evidence excludes credentials, session tokens, API keys, idempotency keys, callback
signatures, and the processor admin token.
