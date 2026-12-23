# 0010: Traces, metrics and health checks

Status: accepted, 2026-12-22.

## Metrics come from the API and from stored rows

Only the API serves `/metrics`. Counts such as terminal operations, provider attempts and suppressed duplicates are read from
PostgreSQL at scrape time, not counted in memory. They stay correct when a worker is killed, and several workers need no
extra scrape targets. The price is a few aggregate queries for each scrape. They have a 1.5 second limit and a
three-second cache.

When a source fails, its metrics are left out of the response. A zero would look healthy. An alert on missing metrics covers this case.

Labels contain the operation kind, outcome, queue, reason and route template. They never contain merchant, order or request identifiers.

## A trace follows the operation, not the request

The trace context is stored in the outbox row with the command. The relay continues that trace, and so do the worker, the processor and
its callbacks. A retry, a redrive and a scheduled recheck start a new trace with a link to the original one, because they can happen
much later.

Every process always sends traces to `jaeger:4318`. Jaeger belongs to the optional monitoring profile. Without it, the
exporter drops the traces in its own thread and logs nothing. So `--profile monitoring` needs no restart of the application.

## Health means progress

The relay, worker and scheduler write a small file after each loop. The container health check fails when that file is older than 30
seconds. A process that still exists but no longer works is therefore reported as unhealthy.

## Limits

- Request latency is measured up to the first byte, because an event stream stays open for minutes.
- Jaeger keeps traces in memory and loses them on restart.
- `ledgerflow_reconciliation_difference_minor` shows the newest run of any merchant. The open exceptions are the signal to act on.
