# Prometheus contract

The local profile scrapes the API at `/metrics`. These names and labels are the
application contract; business identifiers must never appear in metric labels.

| Metric | Type / labels expected | Use |
| --- | --- | --- |
| `ledgerflow_http_requests_total` | counter `{route,method,status_class}` | API error rate |
| `ledgerflow_http_request_duration_seconds` | histogram | API latency |
| `ledgerflow_worker_operations_total` | counter `{kind,outcome}` | Worker throughput and outcomes |
| `ledgerflow_outbox_oldest_unpublished_seconds` | gauge | Relay age and stalled relay alert |
| `ledgerflow_outbox_pending` | gauge | Outbox backlog |
| `ledgerflow_queue_messages` | gauge `{queue}` | Broker backlog |
| `ledgerflow_provider_attempts_total` | counter `{kind,result}` | Provider retry rate |
| `ledgerflow_duplicates_suppressed_total` | counter `{source}` | Duplicate suppression |
| `ledgerflow_operations_unknown` | gauge | Unknown operation count |
| `ledgerflow_operations_unknown_oldest_seconds` | gauge | Aged unknown result alert |
| `ledgerflow_reconciliation_open_exceptions` | gauge `{reason}` | Open statement exceptions |
| `ledgerflow_reconciliation_difference_minor` | gauge | Signed clearing difference in pence |
| `ledgerflow_invariant_violations` | counter | Ledger imbalance alert |
| `ledgerflow_dead_letters_open` | gauge | Dead letter trend and alert |

Alert rules link to the local runbooks: `docs/runbooks/stalled-relay.md`,
`growing-dead-letters.md`, `aged-unknown-result.md`, `imbalance.md`, and
`failed-reconciliation.md`, and `metrics-absent.md`. These metrics become visible when the application
exports them; an absent metric is not treated as a passing signal.

The API exposes this contract at `GET /metrics`; the Next.js proxy rejects paths outside `/v1/...`, so
the scrape endpoint is available only on the API port. HTTP request counters use the matched route
template, a bounded method value and status class. Histogram labels are empty. Business metric labels
are limited to operation kind/outcome, queue name, duplicate source and reconciliation reason. No
merchant, order, request, provider or credential identifier is a label.

The API derives persisted counters and gauges from PostgreSQL and checks RabbitMQ queue depths with
passive declarations. It refreshes snapshots every three seconds. If a dependency check fails, that
dependency's metric families are omitted for that scrape; they are never substituted with zero.
Prometheus includes a dedicated missing-metric alert so an absent series cannot look healthy.
