# Architecture

## Processes and data stores

LedgerFlow runs as separate API, relay, worker, scheduler, processor simulator, and web processes. The Python processes share the `ledgerflow` package. The simulator has a separate application and data store. Compose uses one PostgreSQL server with separate `ledgerflow` and `processor` databases and owners. Applications communicate with the simulator over HTTP. They do not join across databases.

```mermaid
flowchart LR
  Merchant[Merchant client] --> API[FastAPI API]
  Browser[Next web app] --> API
  API --> AppDB[(Application PostgreSQL)]
  Relay[Outbox relay] --> AppDB
  Relay --> Broker[RabbitMQ]
  Broker --> Worker[Worker]
  Worker --> AppDB
  Worker --> Processor[Processor simulator]
  Processor --> ProcDB[(Processor PostgreSQL)]
  Processor --> Callback[Callback endpoint]
  Callback --> API
  Scheduler[Scheduler] --> AppDB
  Scheduler --> Processor
  Processor --> Statements[Statement HTTP export]
  Scheduler --> Statements
  API --> AppDB
```

The application database stores merchant commands, operations, reservations, journals, delivery state, audit records, statements, reconciliation runs, and exceptions. The processor database stores provider operations and attempts, callback events and deliveries, statement revisions and lines, provider balances, and local fault controls. `apps/web` and `contracts/dashboard-api.md` describe the dashboard surface.

The API, relay, worker, and scheduler are separate CLI process modes in `src/ledgerflow/cli/main.py`. The simulator has separate entry points in `src/processor_sim/main.py` and `src/processor_sim/inspector.py`. Compose services include `api`, `relay`, `worker`, `scheduler`, `processor`, and `web`; optional monitoring services include Prometheus, Grafana, and Jaeger. These are local simulator components.

Normal payment command and capture flow:

```mermaid
sequenceDiagram
  participant M as Merchant
  participant A as API
  participant D as App DB
  participant R as Relay
  participant Q as RabbitMQ
  participant W as Worker
  participant P as Processor
  M->>A: Submit payment
  A->>D: Save command and outbox
  A-->>M: Accepted response
  R->>D: Lease outbox row
  R->>Q: Publish event
  Q-->>R: Confirm publish
  R->>D: Mark published
  Q->>W: Deliver event
  W->>P: Capture by stable reference
  P-->>W: Capture result
  W->>D: Apply result and post journal
  P->>A: Signed callback
  A->>D: Apply same provider fact
  W-->>Q: Acknowledge event
```

In an accepted-then-timeout case, the processor has already committed its capture before the response is lost. A same-key merchant retry replays the original command response. Callback delivery can then repeat the success and include an older processing fact:

```mermaid
sequenceDiagram
  participant M as Merchant
  participant A as API
  participant D as App DB
  participant R as Relay
  participant Q as RabbitMQ
  participant W as Worker
  participant P as Processor
  M->>A: Submit WB-1042 with key K
  A->>D: Commit command and outbox
  A-->>M: Accepted response
  R->>Q: Publish capture request
  Q->>W: Deliver request
  W->>P: Capture with stable reference
  P->>P: Commit one capture and callback events
  P--xW: Response is lost
  W->>D: Mark operation unknown
  P--xA: Hold callback deliveries
  M->>A: Retry WB-1042 with key K
  A->>D: Read stored idempotency result
  A-->>M: Replay original response
  P->>A: Success callback one
  A->>D: Apply success and journal once
  P->>A: Duplicate success callback
  A->>D: Ignore duplicate terminal fact
  P->>A: Stale processing callback
  A->>D: Keep terminal success
```

## Ledger model

Amounts are integer pence in `BIGINT` fields ending in `_minor`. The supported currency is GBP. `provider_clearing` is an asset, `merchant_payable` is a liability, and `platform_fee_revenue` is revenue. Each merchant has its own accounts. Balances are calculated from postings; there is no authoritative mutable balance field.

| Operation | Debit | Credit |
| --- | --- | --- |
| Capture 12,500 pence | Provider clearing 12,500 | Merchant payable 12,250; platform fee revenue 250 |
| Refund 2,500 pence | Merchant payable 2,500 | Provider clearing 2,500 |
| Payout 9,750 pence | Merchant payable 9,750 | Provider clearing 9,750 |

The captured fee is 2 percent, rounded half up by `(amount_minor * 2 + 50) // 100`. The payment stores the applied `fee_rule`. The fee is not refunded. For this example, payable closes at zero, clearing closes at 250 pence, and fee revenue is 250 pence. Each journal balances independently. Journal turnover is not the same as closing account balances.

`journals` has one unique row per operation. `postings` require a positive amount and a debit or credit side. The `ledgerflow_post_journal` database function inserts a draft journal and its postings, then finalises it. Deferred constraint triggers require at least two postings and equal debit and credit totals when the transaction commits. Foreign keys bind postings to accounts and journals for the same merchant and currency. Triggers reject changes to final journals and their postings. The application role receives limited grants and cannot directly edit the ledger history. Zero postings are filtered out before the database function is called.

Merchant available funds are payable credits minus payable debits minus active reservations. A payment's refundable amount is captured gross minus successful refunds minus active refund reservations. Business eligibility is checked in domain services under the account, payment, refund or payout, operation, and reservation locks. These rules are not computed by a database constraint; the database enforces journal shape and immutability.

## Status transitions

The status values below come from the model constraints and transition code. A provider timeout moves an operation to `unknown`; it does not mean the provider declined it. `processing` or `unknown` facts cannot replace terminal `succeeded` or `failed` facts. A conflicting terminal fact records an investigation.

Payment status follows its capture operation: `accepted`, `processing`, `unknown`, `succeeded`, or `failed`.

```mermaid
stateDiagram-v2
  [*] --> accepted
  accepted --> processing
  accepted --> unknown
  accepted --> succeeded
  accepted --> failed
  processing --> unknown
  processing --> succeeded
  processing --> failed
  unknown --> succeeded
  unknown --> failed
```

Refund status uses the same operation states. A refund request creates an active reservation. Success consumes it and posts a journal in the provider-fact transaction. A definitive failure releases it. An unknown result keeps it active.

```mermaid
stateDiagram-v2
  [*] --> accepted
  accepted --> processing
  accepted --> unknown
  accepted --> succeeded
  accepted --> failed
  processing --> unknown
  processing --> succeeded
  processing --> failed
  unknown --> succeeded
  unknown --> failed
```

Payout status starts at `awaiting_approval` and enters provider-operation states only after approval:

```mermaid
stateDiagram-v2
  [*] --> awaiting_approval
  awaiting_approval --> rejected
  awaiting_approval --> expired
  awaiting_approval --> accepted
  accepted --> processing
  accepted --> unknown
  accepted --> succeeded
  accepted --> failed
  processing --> unknown
  processing --> succeeded
  processing --> failed
  unknown --> succeeded
  unknown --> failed
```

A payout request starts at `awaiting_approval`. A different user must approve or reject it. Approval creates an operation and moves the payout to `accepted`; expiry and rejection happen before an operation exists. A successful or failed provider result is reflected on the payout. The scheduler handles payout expiry and provider rechecks.

```mermaid
stateDiagram-v2
  [*] --> open
  open --> investigating
  open --> resolved
  investigating --> resolved
```

Assigning an open exception or adding a note moves it to `investigating` and adds history. Neither can clear it. Resolution requires reviewer permission and a later reconciliation run that proves the referenced movement exact, or proves that a later statement revision removed it. See `exception_resolve` in `src/ledgerflow/domain/reconciliation.py`.

## Lock order

Financial writers lock merchant account rows in ascending account ID order first. They then lock the relevant business row: a payment for a new refund, a refund or payout for its provider fact, or a payout for a decision. They lock the operation next when one exists, then its reservation. The shared provider-fact helper `lock_operation` in `src/ledgerflow/domain/transitions.py` first reads the operation without locking to discover its merchant and business row. It then locks accounts, that row, and the operation. `apply_provider_fact` locks the reservation after that. Refund and payout request/decision paths in `src/ledgerflow/domain/financial.py` follow the same account-first order.

This order keeps a writer from holding an operation lock while it waits for accounts, which could deadlock against a writer that already holds accounts. Locked ORM reads use `populate_existing=True` where the transition code needs current row contents.

`tests/integration/test_lock_order.py` parameterises provider facts, callbacks, unknown marking, resolver, and scheduler paths. It holds the account lock, starts each path, confirms a backend waits, and uses a `NOWAIT` operation lock probe to verify the waiting path has not locked the operation first. It also checks that unknown provider facts reach refund and payout records.

## Consistency boundaries

The payment command transaction writes the payment, capture operation, idempotency response, audit record, and outbox event together. A command can therefore survive a broker outage as unpublished outbox work.

The relay leases outbox rows in a short database transaction, commits that lease, and publishes outside the database transaction. It waits for RabbitMQ to confirm each message and then marks the confirmed rows of the batch (at most 25) published in one transaction. A crash before that commit publishes those events again after the lease expires, and consumers ignore the repeats.

The worker calls the processor outside its application transaction. It later applies a provider fact in an application transaction that updates operation and parent status, posts a journal on success, consumes or releases a reservation, writes audit history, and writes a downstream outbox event. A unique journal per operation and the operation lock make repeated facts converge to one journal. The processor independently enforces a stable provider reference, so a retry of a request after an uncertain response refers to the same provider operation.

Delivery is at least once. Message deliveries, HTTP attempts, callbacks, and provider operation records are separate evidence. Repeated delivery or a command retry is possible even when the economic effect remains one capture and one journal. Callback receipts are verified over the raw body with timestamped HMAC-SHA256 as configured in `src/ledgerflow/api/callbacks.py` and `src/processor_sim/callbacks.py`.

## Message schemas

The envelope has `event_id`, `type`, `schema_version`, `merchant_id`, `operation_id`, `correlation_id`, `causation_id`, `occurred_at`, and `payload`. `event_id` identifies the logical event; a broker delivery or HTTP attempt is separate. See [contracts/events.md](../contracts/events.md) for the v1 envelope and complete routing table.

The relay publishes persistent mandatory messages to `ledgerflow.events.v1`; `ledgerflow.work.v1` is the provider work queue. `ledgerflow.activity.v1` is a bounded notification queue. Retries route through `ledgerflow.retry.v1` and the fixed delay queues `ledgerflow.delay.5s.v1`, `ledgerflow.delay.15s.v1`, `ledgerflow.delay.30s.v1`, and `ledgerflow.delay.60s.v1`, which dead-letter back to work. Poison delivery can route to `ledgerflow.dead.v1`; application poison events are also persisted in `dead_letters` with a safe reason. The worker uses bounded prefetch and manual acknowledgements. A recoverable inbox lease prevents an expired `started` record from suppressing recovery.

## Reconciliation

Reconciliation compares two independently persisted sources. Provider lines are imported from the simulator HTTP statement export or a bounded CSV upload. Application movements are derived from finalised journal postings in provider clearing. The application does not read processor tables, and reconciliation does not write or change journals.

Statement metadata gives a merchant, revision, currency, opening and closing balances, and a half-open UTC interval. The CSV validator checks line identity, reference, kind, signed integer amount, currency, timestamp, row limit, and `opening + sum(lines) = closing`. Imports are jobs; accepted statement versions and lines are inserted transactionally and then treated as immutable. Duplicate content reuses the imported statement; changed content at an existing revision conflicts.

Matching uses merchant, operation reference, kind, and currency, then compares signed amounts. Reasons include `exact`, `amount_mismatch`, `missing_at_provider`, `missing_locally`, `duplicate`, `timing_pending`, and `conflicting_identity`. Duplicate source lines stay visible. Missing movements inside the five-minute default grace period can remain timing-pending; the scheduler creates a later run.

The run difference is provider closing balance minus application closing balance. It always equals the difference between the opening balances plus the differences of all matches; an opening difference becomes an exception of its own. The run also records match counts, absolute unmatched totals and open exceptions. A net zero difference can still contain offsetting unmatched lines. A run is not clean while material exceptions remain. Finished runs and matches are immutable; a new comparison creates a new run. An open or investigating material exception blocks payout request, approval, and dispatch. Exception history records assignment, notes, and resolution evidence.

## Migrations

There are two independent Alembic trees: `migrations/application` and `migrations/processor`. The application history is linear from `0001` through `0005`; the processor tree starts at `0001_processor_records`. Each tree has its own `alembic.ini` and environment. Migration commands use the matching owner role: `ledgerflow_owner` for application tables and `processor_owner` for processor tables. Runtime roles are `ledgerflow_app` and `processor_app`; they receive limited grants and do not own the tables.

Add a new numbered revision to the correct tree, set `down_revision` to that tree's current head, and grant the runtime role only the access it needs. Do not edit a revision already used by a later migration. Application migration settings and role names are defined in the migration environment and `contracts/conventions.md`.

## Recovery

| Failure point | Existing recovery behavior |
| --- | --- |
| API disconnect after command commit | The payment, operation, idempotency record, and outbox row remain committed. Repeating the same key and canonical payload replays the stored response. |
| Relay crash after publish confirmation | The outbox row has no published mark. Its lease expires and it can be published again. The inbox and operation uniqueness protect the business effect. |
| Worker crash after provider acceptance | The stable provider reference is persisted before the call. Re-delivery or the scheduler can look up or resubmit that same reference, then apply the provider fact. |
| Lost callback | The operation can remain unknown. The scheduler rechecks the provider by reference; a later verified callback can also apply the fact. |
| Broker outage | Commands remain in PostgreSQL outbox. Relay publish failures set a retry time and release the lease. |
| Late statement | A statement import or later reconciliation run can add newly visible lines. A late movement may first be timing-pending; the scheduler rechecks after the grace interval. Prior statement revisions and finished runs remain inspectable. |

Tests for these rows are in `tests/integration/test_milestone_two_failure_lab.py` and `tests/integration/test_lock_order.py`. [Progress](progress.md) records which runs passed.
