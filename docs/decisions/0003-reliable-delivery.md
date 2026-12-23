# Decision 0003: reliable provider delivery and convergence

## Decision

Keep the database outbox authoritative and publish it at least once. A relay leases a small batch under row locks, commits before RabbitMQ I/O, uses persistent mandatory publisher-confirmed messages, and marks rows published only after confirmation. Expired leases are eligible for another publish.

The worker claims each logical event in a unique inbox row with a recoverable lease. It calls the independent simulator outside a database transaction and applies provider response, callback, and lookup facts through the same operation-locked transition service. Provider references are generated before the first attempt and are reused for retries. Duplicate facts are harmless; stale progress does not reverse a terminal state; conflicting terminal facts become investigations.

Unknown outcomes remain unknown while lookup or same-reference resubmission is retried with a bounded exponential delay. A delivery failure is never interpreted as a provider decline. Successful captures create their journal only in the same transaction as the terminal state, audit event, and downstream outbox event.

## Trade-offs

- At-least-once transport can duplicate broker deliveries, but inbox identity, provider reference idempotency, operation row locks, and unique journal ownership make the business effect converge once.
- Worker HTTP attempts and callback deliveries are stored separately so operator timelines distinguish calls from callback delivery attempts.
- Retry is delayed by RabbitMQ TTL and dead-letter routing. Unknown operations remain visible for later scheduler lookup after the per-message retry budget is spent.
- Internal dead-letter routes use the configured processor admin token and reject merchant API keys. They are loopback deployment controls and must not be exposed outside the local simulator environment.
