# 0002: Independent processor simulator

## Decision

The simulator owns a separate PostgreSQL database and exposes only the agreed HTTP contract to LedgerFlow. Provider balances are derived from succeeded operation records; a per-merchant lock row serializes new operations so payouts cannot overdraw and refunds cannot exceed their capture. A stable provider reference is unique and immutable, while each HTTP attempt is recorded separately.

Operation outcomes and callback events commit in one transaction. A lifespan worker leases callback events with `SKIP LOCKED`, performs HTTP outside the transaction, and records every delivery attempt for restart-safe retry. Statements are immutable revisions; their checksum covers the exact CSV bytes, and a revision is reused only when both the line content and opening/closing balances are unchanged.

For accepted-then-timeout, the local Uvicorn h11 protocol exposes its transport abort hook to the ASGI scope. The operation transaction commits before the hook closes the socket, so a real HTTP client gets a transport error and can retrieve the original outcome by reference.

## Contract interpretation

`hold_callbacks` is not consumed by its configured count, as specified. `POST /admin/callbacks/release` releases held rows and removes the active hold control for that merchant; otherwise later callbacks would remain held even after the explicit release. Fault controls expire by timestamp and are consumed in the same transaction as the operation or statement effect.

The callback `X-Sim-Timestamp` is freshly computed for every outbound attempt. It can have the same integer second for rapid duplicate deliveries because the contract timestamp format is Unix seconds; each attempt still has its own delivery ID and signature over that timestamp plus the exact body bytes.
