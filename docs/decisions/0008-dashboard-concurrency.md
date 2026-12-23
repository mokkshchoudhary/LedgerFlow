# Decision 0008: dashboard concurrency and live updates

The synchronous API handlers use an AnyIO thread pool capped at 40 tokens. The SQLAlchemy application pool holds 20 connections and permits 10 overflow connections, with a 5 second checkout timeout. `/health/live` runs on the event loop and needs neither a thread nor a connection, so it answers while every request thread waits.

An application connection waits at most 10 seconds for a row lock. A request that hits this limit, finds no free connection or loses its connection is rolled back and gets HTTP 503 with code `unavailable` and a `Retry-After` header. Sending it again with the same idempotency key is safe.

Server-sent events use asynchronous streaming. Once a second a stream opens a short database session, checks that the login session and the membership are still valid, reads the new audit events and closes the session. A new stream starts at the current time, because the screen has just read its data. An audit event carries the start time of its transaction, so a slow transaction can commit behind newer events. The stream therefore reads the last 15 seconds again on each poll and skips the events that it has already sent. A transaction that stays open for longer than that can be missed; the screen still reads everything again when it reconnects, at most 10 minutes later.

The default cap is 50 streams and the default maximum duration is 10 minutes. A client that leaves frees its place. Heartbeats are comments and carry no business data.

The environment variables of the API process are `SYNC_THREADPOOL_TOKENS`, `DATABASE_POOL_SIZE`, `DATABASE_POOL_OVERFLOW`, `DATABASE_LOCK_TIMEOUT_MS`, `EVENT_STREAM_CAPACITY`, `EVENT_STREAM_MAX_SECONDS` and `EVENT_STREAM_HEARTBEAT_SECONDS`. The defaults suit the local release.
