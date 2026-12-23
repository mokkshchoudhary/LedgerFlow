# 0011. Isolate reliability scenarios and measured workloads

Status: accepted

## Decision

The failure-lab CLI runs the same named integration scenarios collected by pytest. Each
scenario uses the existing disposable database fixture, creates a unique `lftest_` queue
prefix, and stops its own local processes. A structured pytest result becomes the JSON
fault matrix. The CLI refuses to run without `LEDGERFLOW_LAB_ENABLED=true`, loopback
database and broker hosts, and test-prefixed names.

Broker loss is a loopback TCP proxy that accepts a connection and closes it while
disabled, then forwards bytes to the existing RabbitMQ endpoint after recovery. It does
not stop or reconfigure the broker container. Process-crash cases exit the real worker
or relay at the named boundary and restart that process.

The load runner creates separate application and processor databases and runs the normal
API, processor, relay, workers and scheduler against them. Locust submits a seeded plan
with distinct merchants and orders. Results derive only from observed HTTP events and
persisted application/provider records. The harness reports actual completion and stops
submission when time, free memory, or temporary database-size limits are reached.

## Consequences

The fault suite reuses trusted database and process helpers and can run from pytest or
the CLI without maintaining two scenario implementations. The CLI requires a working
local PostgreSQL and RabbitMQ service but never targets the normal Compose databases or
queues. Benchmark throughput includes the measured load and drain interval, not setup;
setup time is reported separately. Results from a stopped or incomplete workload are
marked with actual counts and are never projected to the requested target.

