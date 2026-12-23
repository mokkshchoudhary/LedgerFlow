# Processor simulator HTTP contract (v1)

The application (`ledgerflow`) and the simulator (`processor_sim`) are separate programs with separate
databases. This file is the only thing they share. Neither imports the other's code.

All amounts are integer pence (`amount_minor`), JSON integers, never floats or booleans. All times are
RFC 3339 UTC with a trailing `Z` and keep full stored precision (up to microseconds, omitted when zero), so a line
never appears to fall outside its statement interval. Currency is always `GBP`. Unknown request fields are rejected with 422.

## Authentication

- Operation and statement routes: `Authorization: Bearer <PROCESSOR_API_TOKEN>`.
- Admin routes: `Authorization: Bearer <PROCESSOR_ADMIN_TOKEN>`, and only when `PROCESSOR_ADMIN_ENABLED=true`
  (otherwise 404).
- Missing or wrong token: 401. Compare in constant time.

Errors: `{"error": {"code": "...", "message": "...", "correlation_id": "..."}}`.

Application requests also carry the W3C `traceparent` header and optional `tracestate`, plus
`X-Correlation-Id`. The simulator extracts the context on its HTTP server span. Its callback worker
forwards W3C context and the same correlation ID to the callback receiver. A callback retry starts a
new trace with a link to the operation trace. Trace headers are not part of the callback HMAC body.

## Operations

`POST /captures`, `POST /refunds`, `POST /payouts`

```json
{
  "reference": "cap_01J...",
  "merchant_id": "mer_...",
  "amount_minor": 12500,
  "currency": "GBP",
  "payment_method": "sim_success",
  "original_reference": null,
  "correlation_id": "cor_..."
}
```

The request's `traceparent` and optional `tracestate` headers preserve the worker span context. The
simulator does not record request fields as span attributes; amount, merchant ID, reference,
credentials and JSON bodies are excluded.

- `reference`: 1-64 chars `[A-Za-z0-9_-]`, generated and persisted by the caller before the first attempt.
- `payment_method`: required for captures (`sim_success` or `sim_decline`), absent or null otherwise.
- `original_reference`: required for refunds (a succeeded capture of the same merchant), absent or null otherwise.

Response 200, for the first call and for every identical retry:

```json
{
  "reference": "cap_01J...",
  "provider_operation_id": "po_...",
  "kind": "capture",
  "status": "succeeded",
  "failure_code": null,
  "merchant_id": "mer_...",
  "amount_minor": 12500,
  "currency": "GBP",
  "original_reference": null,
  "effective_at": "2026-01-15T09:00:00Z",
  "recorded_at": "2026-01-15T09:00:00Z"
}
```

- `kind` is `capture`, `refund` or `payout`. `status` is `succeeded` or `failed`.
- `failure_code`: `declined`, `insufficient_provider_balance` or `original_not_refundable`.
- Same reference with different data: 409 `reference_conflict`. The stored outcome never changes.
- One outcome per reference, enforced by a unique constraint. Every HTTP attempt is recorded separately.

`GET /operations/{reference}`: 200 with the body above, or 404 `unknown_reference`. A 404 is authoritative at the
time of the read: the provider has no record. The caller may resubmit the **same** reference, never a new one.

## Callbacks (simulator to application)

`POST <LEDGERFLOW_CALLBACK_URL>`, default `http://127.0.0.1:8100/internal/processor/callbacks`.

Headers:

- `X-Sim-Timestamp`: unix seconds, fresh on each delivery attempt.
- `X-Sim-Delivery-Id`: unique per delivery attempt.
- `X-Sim-Signature`: `v1=` + hex HMAC-SHA256 with `CALLBACK_SIGNING_SECRET` over the bytes
  `<timestamp> + b"." + <raw body>`.

Body (max 16 KiB):

```json
{
  "schema_version": 1,
  "event_id": "evt_...",
  "type": "operation.succeeded",
  "merchant_id": "mer_...",
  "operation_reference": "cap_01J...",
  "kind": "capture",
  "amount_minor": 12500,
  "currency": "GBP",
  "provider_operation_id": "po_...",
  "failure_code": null,
  "effective_at": "2026-01-15T09:00:00Z",
  "occurred_at": "2026-01-15T09:00:00Z"
}
```

- `type`: `operation.processing`, `operation.succeeded` or `operation.failed`.
- `event_id` is stable across every delivery of the same event. `amount_minor` is always positive.
- Receiver replies 202 for accepted, duplicate and stale events; 401 for a bad signature or a timestamp more than
  300 seconds from now; 413 for an oversized body; 422 for a malformed body or a mismatch with the stored operation.
- The simulator retries on connection failure, 5xx and 429 with bounded exponential backoff and jitter, at most
  8 attempts. It does not retry other 4xx.

The operation result and its scheduled callback commit in one simulator transaction, before any response is sent.

## Statements

`POST /statements` body `{"merchant_id", "start", "end", "currency"}`. Half-open UTC interval `[start, end)`.
Issues an immutable revision for that coverage. If the content equals the latest revision, returns the latest one.

`GET /statements/{statement_id}/revisions/{revision}?format=json|csv`

```json
{
  "statement_id": "stmt_...",
  "revision": 1,
  "merchant_id": "mer_...",
  "currency": "GBP",
  "start": "2026-01-15T00:00:00Z",
  "end": "2026-01-16T00:00:00Z",
  "opening_balance_minor": 0,
  "closing_balance_minor": 10000,
  "issued_at": "2026-01-15T10:00:00Z",
  "checksum": "sha256 hex of the CSV bytes",
  "lines": [
    {"line_id": "L1", "operation_reference": "cap_01J...", "kind": "capture", "amount_minor": 12500,
     "currency": "GBP", "effective_at": "2026-01-15T09:00:00Z"}
  ]
}
```

- Lines are succeeded operations only, ordered by `effective_at` then reference. Capture lines are positive, refund
  and payout lines negative. `opening + sum(lines) = closing` always holds, including on a faulty revision.
- CSV has exactly this header: `line_id,operation_reference,kind,amount_minor,currency,effective_at`. Metadata
  travels in the JSON form and in `X-Statement-*` response headers (`Id`, `Revision`, `Opening`, `Closing`,
  `Start`, `End`, `Currency`).
- `statement_id` is stable for a merchant, currency and coverage. At most 10000 lines, otherwise 422.

## Admin fault control (local sandbox only)

`POST /admin/faults` body `{"merchant_id", "fault", "count", "params", "expires_in_seconds"}`, returns 201 with
`fault_id`. Every demo run has its own merchant, so scoping by merchant scopes to a run. `count` 1-100 (default 1) is
consumed per use. `expires_in_seconds` 1-3600 (default 600).

| fault | params | effect |
| --- | --- | --- |
| `accept_then_drop_response` | | commits result and callback, then closes the connection without a response |
| `delay_response` | `delay_ms` (max 30000) | commits, then waits before replying |
| `unavailable` | | 503 `unavailable`, nothing recorded except the attempt |
| `decline` | `kind` | the next new operation of that kind fails with `declined` |
| `hold_callbacks` | | new callbacks stay `held` until released; not consumed by count |
| `lose_callback` | | the callback is marked `lost` and never sent |
| `duplicate_callback` | `copies` (2-5) | the same event is delivered this many times |
| `stale_processing_after_final` | | also sends `operation.processing` after the final event |
| `callback_bad_signature` | | one delivery with an invalid signature, then a valid one |
| `callback_amount_mismatch` | `amount_delta_minor` | callback carries a wrong amount |
| `statement_amount_error` | `kind`, `amount_delta_minor` | next issued revision alters the first line of that kind by the delta |

- `GET /admin/faults?merchant_id=`, `DELETE /admin/faults/{fault_id}`.
- `POST /admin/callbacks/release` body `{"merchant_id"}`: releases held callbacks. Returns the count.

## Inspector (read-only)

- `GET /inspector?merchant_id=`: a plain HTML page.
- `GET /inspector/operations?merchant_id=`: JSON list of operations with `attempt_count` and
  `callbacks: [{event_id, type, state, deliveries: [{delivery_id, at, status_code, error}]}]`.
  Requires the operations token.

## Health

`GET /health/live`, `GET /health/ready` (checks the database and migration revision). No authentication.
