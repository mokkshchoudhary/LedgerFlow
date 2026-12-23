# Dashboard API contract

The browser screens and the backend are built at the same time against this file. Backend lanes implement these paths and
field names exactly; web lanes use nothing else. `conventions.md` still applies (errors, paging, money, times, CSRF,
idempotency). Fields may be added. Renaming or removing one needs the coordinator.

`M` = `/v1/merchants/{merchant_id}`. `Page<T>` = `{items: T[], next_cursor: string | null}`. `Actor` =
`{type: "user" | "api_key" | "system", id: string, name: string}`. Every `*_minor` is integer pence. Nullable fields are
marked `?`. Filters combine with AND, and a cursor carries its filter: a cursor used with another filter is a 422.

Permission names: `read`, `payments.create`, `refunds.request`, `payouts.request`, `payouts.decide`,
`statements.import`, `exceptions.investigate`, `exceptions.resolve`, `deadletters.redrive`, `members.manage`, `keys.manage`,
`demo.run`. The UI reads them from `/v1/auth/me` and never keeps its own copy of the role table.

## Session

| Route | Result |
| --- | --- |
| `POST /v1/auth/login` | same body as `me`; sets the cookie. 429 has `Retry-After` |
| `GET /v1/auth/me` | `{user: {id, username}, session_kind: "standard" \| "showcase", csrf_token, memberships: [{merchant_id, merchant_name, role, permissions: string[], is_demo_run: boolean}]}` |
| `POST /v1/auth/logout` | 204-equivalent `{status: "logged_out"}` |
| `POST /v1/auth/showcase` | starts a read-only session; 404 when no showcase exists. The server refuses every mutation |

## Overview

`GET M/overview?from=&to=` (half-open UTC interval)

~~~ts
{ period: {from, to}, as_of,
  flows: {gross_captured_minor, refunded_minor, fees_minor, paid_out_minor, capture_count, refund_count, payout_count},
  balances: {payable_minor, reserved_minor, available_minor, clearing_minor, revenue_minor},
  pending: {operations, unknown, awaiting_approval},
  open_exceptions: {count, absolute_minor},
  daily: [{date, captured_minor, refunded_minor, paid_out_minor}],
  next_actions: [{code, severity: "info" | "warning" | "critical", title, detail, count, href}] }
~~~

`href` values are dashboard paths, such as `/payments?status=unknown`.

## Payments and refunds

- `GET M/payments?q=&status=&from=&to=` -> `Page<PaymentSummary>`:
  `{id, order_reference, amount_minor, currency, fee_minor, status, created_at, operation_id, provider_reference,
  refunded_minor, refundable_minor}`. `q` is a prefix of the order, operation or provider reference.
- `POST M/payments` as in Milestone 1: `{order_reference, amount_minor, currency, payment_method}`.
- `GET M/payments/{id}` -> `PaymentSummary` plus

~~~ts
{ fee_rule, journal_id?, retry_risk_reason?,
  refundable: {captured_minor, refunded_minor, pending_minor, refundable_minor, merchant_available_minor,
               max_request_minor, blocked_reason?},
  refunds: Refund[],
  effect: {http_attempts, provider_operations, callbacks_received, duplicates_ignored, journals, explanation},
  timeline: TimelineEntry[] }
~~~

~~~ts
TimelineEntry = { id, at, type: "command" | "publish" | "http_attempt" | "provider_result" | "callback" | "redelivery"
                    | "state" | "journal" | "decision" | "investigation",
                  title, detail?, outcome?: "ok" | "waiting" | "failed" | "ignored",
                  link?: {kind: "payment" | "refund" | "payout" | "journal" | "exception" | "statement", id} }
~~~

- `POST M/payments/{id}/refunds` `{amount_minor}`. `GET M/refunds`, `GET M/refunds/{id}` -> `Refund`:
  `{refund_id, payment_id, order_reference, amount_minor, currency, status, created_at, operation_id?, provider_reference?,
  requested_by: Actor, reservation?: {status, amount_minor, changed_at?}, journal_id?, failure_code?, timeline: TimelineEntry[]}`.

## Payouts and balances

- `GET M/balances` -> `{currency, payable_minor, reserved_minor, available_minor, clearing_minor, revenue_minor, as_of,
  payout_hold: {held: boolean, reason?, open_exceptions}}`.
- `POST M/payouts` `{amount_minor}`. `GET M/payouts?status=`, `GET M/payouts/{id}` -> `Payout`:
  `{payout_id, amount_minor, currency, status, created_at, expires_at?, operation_id?, provider_reference?, requested_by: Actor,
  decided_by?: Actor, decided_at?, decision_reason?, reservation?, journal_id?, failure_code?,
  can_decide: boolean, decide_blocked_reason?, timeline: TimelineEntry[]}`. `can_decide` is computed for the caller.
- `POST M/payouts/{id}/approve` with no body, `POST M/payouts/{id}/reject` `{reason}`.

## Ledger

- `GET M/accounts` -> `{as_of, items: [{id, code, account_type, currency, debit_minor, credit_minor, balance_minor}]}`.
- `GET M/accounts/{id}/postings?from=&to=` -> `Page<{posting_id, journal_id, event_reference, kind, side, amount_minor,
  running_balance_minor, created_at}>`, oldest first; the running balance is correct on every page.
- `GET M/journals?from=&to=&kind=` -> `Page<{id, operation_id, event_reference, kind, currency, total_minor, created_at,
  source: {kind: "payment" | "refund" | "payout", id}}>`. `GET M/journals/{id}` adds
  `postings: [{account_id, account_code, account_type, side, amount_minor}]`.
- `GET M/trial-balance?as_of=` -> `{as_of, rows: [{code, account_type, debit_minor, credit_minor, balance_minor}],
  total_debit_minor, total_credit_minor, balanced, journal_count, posting_count}`.
- `GET M/journals/export?format=csv|json&from=&to=` -> attachment with `Content-Disposition`.

## Reconciliation

- `POST M/statements/import[?dry_run=true]`, body one of
  `{source: "simulator", period_start, period_end, revision?}` or `{source: "csv", statement_identifier, revision, currency,
  opening_balance_minor, closing_balance_minor, period_start, period_end, csv}` (CSV text, at most 1 MiB).
  Dry run -> 200 `{valid, errors: [{row?, code, message}], summary?: {line_count, opening_balance_minor,
  closing_balance_minor, lines_total_minor}}` and stores nothing. Otherwise 202 `ImportJob`: `{import_id, status: "queued" |
  "running" | "imported" | "rejected" | "failed", existing: boolean, statement_id?, errors: [{row?, code, message}], created_at,
  completed_at?}`. `GET M/statement-imports/{id}` -> `ImportJob`. `existing` is true when the same content was already imported;
  a changed file at a known revision ends as `rejected` with code `statement_revision_conflict`.
- `GET M/statements`, `GET M/statements/{id}` -> `Statement`: `{id, statement_identifier, revision, status: "imported", source, currency, opening_balance_minor, closing_balance_minor, period_start, period_end, checksum,
  line_count, imported_by: Actor, created_at, superseded_by?, latest_run_id?}`.
- `GET M/statements/{id}/lines` -> `Page<{row, line_id, operation_reference, kind, amount_minor, currency, effective_at}>`.
- `GET M/statements/compare?left=&right=` -> `{left: Statement, right: Statement, rows: [{operation_reference, kind,
  left_amount_minor?, right_amount_minor?, change: "same" | "changed" | "added" | "removed"}]}`.
- `POST M/reconciliation-runs` `{statement_id}` -> 202 `{run_id, status, existing: boolean}`; it
  returns the latest run when nothing it would compare has changed, and 409 `statement_superseded` for an outdated revision. `GET M/reconciliation-runs`,
  `GET M/reconciliation-runs/{id}` -> `Run`: `{id, statement_id, statement_identifier, statement_revision, status: "queued" |
  "running" | "clean" | "pending" | "exceptions" | "failed", created_at, completed_at?, cutoff_at, grace_seconds, counts: {exact,
  amount_mismatch, missing_at_provider, missing_locally, duplicate, timing_pending, conflicting_identity},
  provider_closing_minor, application_closing_minor, difference_minor, unmatched_provider_minor, unmatched_application_minor,
  open_material_exceptions, superseded: boolean}`. `difference_minor` = provider - application. The unmatched totals add up the
  absolute amounts of every line that is not `exact`, per side. `pending` means only timing differences are left inside the grace
  window. A finished run never changes except for `open_material_exceptions`; a recheck is a new run.
- `GET M/reconciliation-runs/{id}/matches?reason=` -> `Page<{operation_reference, kind, provider_amount_minor?,
  application_amount_minor?, difference_minor, reason, line_id?, journal_id?, exception_id?}>`.
- `GET M/reconciliation-runs/{id}/export?format=csv|json` -> attachment.
- `GET M/exceptions?status=&reason=&assigned_to=`, `GET M/exceptions/{id}` -> `Exception`: `{id, run_id, statement_id,
  operation_reference, kind, reason, material, provider_amount_minor?, application_amount_minor?, difference_minor, status:
  "open" | "investigating" | "resolved", assigned_to?: Actor, created_at, resolved_at?, resolved_by?: Actor, resolution?:
  {reason, evidence_run_id}, evidence_run_id?, can_resolve, resolve_blocked_reason?, history: [{at, actor: Actor, action,
  note?, run_id?}]}`. `evidence_run_id` at the top level is the run that proves the problem is gone, as soon as there is one: a later run of
  a current statement in which the reference matches exactly, or a later revision of the same statement that no longer
  mentions it on either side. The screen sends it back to resolve. A problem that several runs find is one exception; its history
  says which runs saw it. `resolve_blocked_reason` is a plain sentence.
- `POST M/exceptions/{id}/assign` `{user_id}`, `/notes` `{text}`, `/resolve` `{reason, evidence_run_id}`.

## System activity

- `GET M/activity` -> `{as_of, outbox: {pending, oldest_seconds?}, queues: [{name, purpose, messages?, available}],
  operations: {processing, unknown, needs_attention}, items: [{operation_id, kind, status, provider_reference, amount_minor,
  age_seconds, attempts, next_check_at?, reason?, href}], invariants: {checked_at, ok, failures: [{code, detail}]}}`.
- `GET M/dead-letters` -> `Page<{id, event_id, operation_id?, reason, attempts, created_at, redriven_at?, redriven_by?: Actor,
  redrive_blocked_reason?}>`. `POST M/dead-letters/{id}/redrive` `{reason}`.

## Settings

- `GET M/members` -> `Page<{user_id, username, role, created_at}>` (everyone with `read`, needed for assignment).
  `POST M/members` `{username, role}` -> adds an existing user, or creates one and returns `initial_password` once.
  `PATCH M/members/{user_id}` `{role}`. `DELETE M/members/{user_id}`. The last owner cannot be removed or demoted: 409.
- `GET M/api-keys` -> `Page<{id, label, prefix, scopes, created_at, created_by?: Actor, revoked_at?}>`. `POST M/api-keys`
  `{label, scopes}` and `POST M/api-keys/{id}/rotate` return the same shape plus `secret`, shown once.
  `POST M/api-keys/{id}/revoke`.
- `GET M/audit?actor=&action=&object_id=&from=&to=` -> `Page<{id, at, actor: Actor, action, object_type, object_id, reason?,
  correlation_id, details}>`.

## Live updates

`GET M/events` is `text/event-stream`. Events: `change` with data `{type, object_type, object_id, at}` and an `id` that
`Last-Event-ID` resumes from; `closed` with data `{reason: "session" | "membership" | "duration" | "capacity"}` before the server ends the
stream; comment heartbeats. A `change` carries no amounts: the screen fetches again. Without a stream the screen polls every 5 s.

## Demo lab

Only when `LEDGERFLOW_DEMO_ENABLED=true`; otherwise 404. A run has its own new merchant.

- `demo.run` belongs to owner, operator and reviewer: all take part in a run. Starting one needs owner or operator. The new
  merchant gets memberships for the demo operator and reviewer, so `/v1/auth/me` changes and the browser reads it again.
- `POST /v1/demo/runs` `{scenario: "lost-response"}` -> 201 `DemoRun`. `GET /v1/demo/runs` -> `Page<DemoRun>` of the caller's
  runs. `GET /v1/demo/runs/{id}`.
- `POST /v1/demo/runs/{id}/advance` performs the next action and returns `DemoRun` at once; progress arrives by polling or SSE.
  403 with code `wrong_role` when the next action needs another person.
- `GET /v1/demo/runs/{id}/evidence` -> attachment, sanitised JSON.

~~~ts
DemoRun = { id, scenario, merchant_id, merchant_name, created_at, status: "in_progress" | "passed" | "failed",
  next_action?: {step, label, detail, required_role: "operator" | "reviewer",
                can_act: boolean, blocked_reason?},          // computed for the caller
  steps: [{ number: 1..6, key: "charge" | "retry" | "refund" | "reconcile" | "payout" | "prove", title, why,
            status: "locked" | "ready" | "running" | "waiting" | "passed" | "failed",
            checks: [{name, expected, actual, ok}],          // strings or numbers, never both sides from one query
            events: [{at, title, detail?}], evidence: [{label, href}] }] }
~~~
