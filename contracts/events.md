# LedgerFlow message envelope and RabbitMQ topology

## Envelope v1

All application messages are UTF-8 JSON with this outer envelope. `event_id` is the stable logical event identity; RabbitMQ's delivery tag and `delivery_attempts` rows identify individual deliveries/HTTP attempts.

```json
{
  "event_id": "evt_01J...",
  "type": "payment.capture.requested",
  "schema_version": 1,
  "merchant_id": "mer_01J...",
  "operation_id": "op_01J...",
  "correlation_id": "cor_01J...",
  "trace_context": {
    "traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
    "tracestate": "vendor=value"
  },
  "causation_id": null,
  "occurred_at": "2026-01-15T09:00:00Z",
  "payload": {
    "payment_id": "pay_01J...",
    "provider_reference": "cap_01J...",
    "amount_minor": 12500,
    "currency": "GBP",
    "payment_method": "sim_success"
  }
}
```

`trace_context` is the W3C Trace Context carrier captured with the command. The relay starts a producer
span under that context and publishes a fresh `traceparent` and optional `tracestate` in RabbitMQ
message headers, with `correlation_id` alongside them. The worker consumes those headers and forwards
W3C context and the same correlation ID to the simulator. Message JSON and headers contain no
credentials. Trace attributes contain no amounts, order references, tokens, or request bodies.

Retries start a new trace with a span link to the original operation context. Redrives also start a
new linked trace and preserve the original event as `causation_id`. The durable envelope remains the
source of the originating context after an application restart.

Consumers reject unknown versions and malformed required fields. Publishing is persistent, mandatory and publisher-confirmed. The relay claims outbox rows with `FOR UPDATE SKIP LOCKED`, stores a short lease, commits before network I/O, and marks published only after confirmation. A lease without `published_at` is reclaimed after expiry, so a crash after publish can duplicate a message.

## Durable topology

| Name | Type | Durability | Purpose |
| --- | --- | --- | --- |
| `ledgerflow.events.v1` | direct exchange | durable | Confirmed normal work publication |
| `ledgerflow.work.v1` | queue | durable | Bounded prefetch (8), manual ack consumer |
| `ledgerflow.activity.v1` | queue | durable, max 10,000 messages, 24-hour TTL | Transition notifications, separated from provider command work; overflow and expired notifications are intentionally discarded because the database remains authoritative |
| `ledgerflow.retry.v1` | direct exchange | durable | Retry handoff |
| `ledgerflow.delay.5s.v1` | queue | durable, 5-second queue TTL | Short retry delay, dead-letter back to work |
| `ledgerflow.delay.15s.v1` | queue | durable, 15-second queue TTL | Retry delay selected by attempt number |
| `ledgerflow.delay.30s.v1` | queue | durable, 30-second queue TTL | Retry delay selected by attempt number |
| `ledgerflow.delay.60s.v1` | queue | durable, 60-second queue TTL | Long retry delay selected by attempt number |
| `ledgerflow.dead.v1` | direct exchange and queue | durable | Broker dead-letter destination for unroutable/poison delivery failures |

Retry delays use these fixed queue-level TTLs; messages do not carry individual expiration values. The worker selects a
level from the bounded attempt number and adds jitter by choosing a neighboring level. This prevents a long-delay
message at the head of a shared retry queue from delaying a shorter retry. The activity queue is an expendable
notification stream with an explicit length and age bound; authoritative state and audit history stay in PostgreSQL.

Application poison events are also persisted in `dead_letters` with a fixed safe reason, and acknowledged only after that record commits. Worker inbox rows are unique by consumer and logical `event_id`; a `started` lease can be retried when expired. Terminal operation facts and journals are protected by the operation row lock and journal uniqueness constraint.

The delivery guarantee is at least once. The simulator has its own database and is contacted only over its versioned HTTP contract. Its stable provider reference makes a repeated HTTP request idempotent. Callbacks use the exact received bytes and a timestamped HMAC-SHA256 signature; a callback receipt is distinct from the provider event identity.
