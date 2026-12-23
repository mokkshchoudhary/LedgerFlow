# LedgerFlow | Complete build guide for the coding agent

**Build a local, distributed payment processing and reconciliation simulator.** A merchant sends a payment request, the simulated processor accepts it, and the response disappears. The merchant tries again. The processor sends two callbacks. Can the operator prove that the customer was charged once, the books balance and the merchant received the correct payout?

That question drives the entire product. The finished application must let someone cause the failure, see the recovery and independently verify the result. All money, merchants, transactions and statements are fictional. No funds move.

## Start here in VS Code

Open the folder containing this file as the workspace. Use this single prompt in Agent mode.

> Read AGENTS.md completely. Implement the entire LedgerFlow project, Milestones 1–7, in this workspace. Start coding now and continue through every milestone without waiting for my approval between phases. Run the application, test it, repair failures, verify the demo and deliver a reproducible local release. Follow the recovery and completion rules in this file.

### Instructions for the agent

1. Treat this file as one end-to-end implementation assignment. Inspect the working tree, tools and existing progress. Give a short plan, then immediately build. When starting from an empty directory, create the application, tests, configuration and documentation yourself.
2. Each milestone includes executable code, migrations where needed, tests and working user interactions. Verify each increment and move directly to the next one. Do not finish after planning, scaffolding, the first working API or an intermediate review.
3. Maintain docs/progress.md with each requirement, implementation status, commands run, actual results, blockers and next action. Update it at milestone boundaries and before a context reset. On resumption read it, inspect existing changes, reproduce the last important check and continue from unfinished work. Keep this brief intact.
4. Resolve ordinary implementation decisions autonomously. Lock compatible dependencies, explain consequential trade-offs briefly in docs/decisions and preserve user edits. Work only inside this repository. No dependency on TracePilot, resume files, academic work or other local projects.
5. If a command fails, diagnose it, apply a targeted fix and retry. If a local dependency cannot run, continue all independent implementation and offline checks. Return to blocked checks before delivery. Do not replace PostgreSQL, RabbitMQ or the independent processor with in-memory substitutes to claim a passing integration test.
6. Keep everything local. No real payment credentials, cards, bank information, payment networks, external callback destinations, cloud provisioning, purchases, publishing or remote pushes. Bind exposed services to loopback. Keep secrets out of source control, logs, images and the final report. No destructive cleanup of the user's local data or unrelated Docker resources.
7. Finish with one consolidated delivery report. If limitations remain, label them precisely. Treat every number in this specification as a fixture or target until measured. A working simulation does not establish production readiness, regulatory compliance or commercial use.

## Product definition

### Users and jobs

| User | What they need to do |
| --- | --- |
| Merchant developer | Submit an order safely, retry after a timeout and inspect its final result through an API |
| Operations analyst | Trace each step, identify stuck work, compare the ledger with the processor statement and resolve discrepancies |
| Finance reviewer | Inspect balanced journals, verify the available amount and independently approve a simulated payout |
| Engineering interviewer | Start the product locally, trigger a failure and see evidence that retries preserved the books |

### The five-minute demonstration

Use a fictional UK merchant named Willow Books. The seed command creates a fresh isolated run with visible identifiers and no opening balances. Provide a guided dashboard route and an equivalent non-interactive CLI. Both use the same public domain services as ordinary operations.

1. **Charge.** Submit order WB-1042 for £125.00. The simulator commits a capture and drops the response. Hold its callbacks until the timeline shows an unknown result. The UI explains why another charge would be risky.
2. **Retry.** Resubmit the original request with its original key, then deliver the success callback twice and a stale processing event. Display the HTTP responses, processor operation count, deliveries and the single journal that resulted.
3. **Refund.** Issue a partial refund of £25.00. Show the remaining refundable amount of £100.00 and the merchant payable balance of £97.50 after the original £2.50 platform fee.
4. **Reconcile.** Import a synthetic statement with a wrong refund amount of £24.00. Show a £1.00 discrepancy. Investigate it, fetch a corrected statement from the simulator, rerun matching and document the resolution. Preserve both versions.
5. **Pay out.** A first operator requests the available £97.50. A different authorised user approves. The simulated provider completes the payout. Import the final statement and verify the remaining £2.50 in processor clearing equals platform fee revenue.
6. **Prove it.** Show one capture, one refund, one payout, three journals, seven postings, zero unexplained differences on the final statement and zero unbalanced journals. Export a sanitised evidence bundle connecting order, requests, events, journal entries and statement versions.

The browser must make this understandable without reading source code. The CLI must assert the expected values and return a nonzero exit code on a mismatch. Use event-based waits with deadlines. Never simulate completion with sleep calls or hard-coded chart totals.

## Architecture and tooling

~~~text
Merchant CLI / Next.js dashboard
                │
                ▼
        FastAPI application ──────► PostgreSQL: application database
                ▲                  commands, journal, outbox, inbox, audit
                │                                   │
           callbacks                          outbox relay
                │                                   ▼
     Independent fake processor ◄────── worker ◄── RabbitMQ
                │                          │
      separate processor database          └── retries, reconciliation, notifications
                │
     versioned settlement statements ──► importer and matching engine

     OpenTelemetry → local trace viewer
     Prometheus → Grafana
~~~

- **Backend.** Python 3.11+, uv with a committed lockfile, FastAPI, Pydantic, SQLAlchemy 2, psycopg 3 and Alembic. Use typed domain services and explicit transaction boundaries. Keep the API, relay and worker as separately runnable processes sharing one domain package. Avoid a service per table.
- **Persistence.** PostgreSQL is authoritative for commands, postings and business state. Give the processor its own database, credentials and migrations. A single PostgreSQL server hosting two isolated databases is sufficient. No cross-database reads, writes or joins by the applications. Communicate with the simulator over HTTP and statement files.
- **Messaging.** RabbitMQ with durable queues, persistent messages, publisher confirmations, bounded prefetch, manual acknowledgements, delayed retries and dead-letter handling. Use a maintained Python client. Consumers must tolerate duplicate messages and reordered events.
- **Frontend.** Next.js App Router, TypeScript, Tailwind CSS, accessible components and a charting library. Commit the npm lockfile. Use real API data. Generate or validate API types against OpenAPI.
- **Testing and delivery.** pytest, Hypothesis, Ruff, a Python type checker, Playwright, a frontend test runner, Locust or k6, Docker Compose and GitHub Actions. Use PowerShell-compatible commands and cross-platform Python automation. No dependency on Bash or Make for Windows users.
- **Local isolation.** Use Compose project name ledgerflow. Suggested host ports are 3100 for web, 8100 for API, 8101 for the optional simulator inspector, 5544 for development PostgreSQL and 3101 for Grafana. Keep internal ports private unless needed. Make bindings configurable and document conflicts. Never stop another project to free a port.

### Suggested repository layout

~~~text
AGENTS.md
README.md
.env.example
.gitignore
pyproject.toml
uv.lock
compose.yaml
src/
  ledgerflow/
    api/  domain/  ledger/  messaging/  reconciliation/
    persistence/  workers/  auth/  observability/  cli/
  processor_sim/
apps/web/
migrations/application/
migrations/processor/
contracts/
fixtures/
tests/
  unit/  property/  integration/  contract/  end_to_end/
benchmarks/
infrastructure/
  docker/  prometheus/  grafana/  tracing/
docs/
  decisions/  runbooks/  evidence/
.github/workflows/
~~~

Adapt file boundaries where useful. Do not leave empty placeholder modules, nonfunctional controls, fake live activity or unresolved TODOs for required flows.

## Non-negotiable simulation rules

These are deliberately simplified product rules for this fictional system. Explain them in the UI and README.

- Accept GBP only. Store amounts as signed 64-bit integer **pence** with explicit bounds. Require strictly positive transaction amounts, never accept floats or booleans, and format pounds only at display boundaries. Use UTC timestamps with time zones and stable opaque IDs. Separate effective time, provider occurrence time and local receipt time.
- Each payment has one full capture, zero or more partial refunds and no separate authorisation phase. The platform fee is 2% of the capture, rounded half up to a penny using integer arithmetic, for example (amount_minor * 2 + 50) // 100. Avoid intermediate overflow. Snapshot the applied fee rule. Never refund this fee in this simulation. Do not write zero-value postings.
- The simulated provider holds the gross money and pays the merchant directly from that balance on the platform's instruction. Track a provider clearing asset, a merchant payable liability and a platform fee revenue account per merchant and currency. Default balances are zero.
- A refund must fit both the payment's unused refundable amount and the merchant's available funds. A full refund after a fee may require proceeds from other captures. Explain insufficient funds explicitly. No credit, hidden overdraft or implicit fee reversal.
- A reservation reduces availability while a refund or payout is pending. It creates no journal. The operation owns its reservation. On success consume it atomically with posting. On a definitive failure release it. On an ambiguous result retain it until resolved. Never allow another operation to spend reserved funds.
- Merchant available = payable credits minus payable debits minus active reservations. Payment refundable = captured gross minus successful refunds minus pending refund reservations. Enforce both in the writing transaction using deterministic lock ordering. Recheck payout eligibility at approval and dispatch. Block new payouts for unresolved material reconciliation exceptions.
- A journal and its postings are immutable. Corrections use linked compensating entries only for a verified business reversal. No manual balance editing or automatic journal patching from a CSV. Statement corrections alone create no journal.

### Canonical accounting example

| Event | Debit | Credit | Payable after | Clearing after |
| --- | --- | --- | ---: | ---: |
| Capture 12500 | Clearing 12500 | Merchant payable 12250, fee revenue 250 | 12250 | 12500 |
| Refund 2500 | Merchant payable 2500 | Clearing 2500 | 9750 | 10000 |
| Payout 9750 | Merchant payable 9750 | Clearing 9750 | 0 | 250 |

Each journal's debit sum equals its credit sum in one currency. Across the complete example the debit and credit totals are each 24750 pence. Report the closing asset of 250 pence separately from journal turnover. Reservations must be zero at the end.

## Milestone 1 | Persist a payment command and prove the ledger

### Set up the foundation

Create the repository structure, dependency locks, local configuration validation, health endpoints, application database and migrations. Start with a real API and PostgreSQL. Build a project CLI entry point named ledgerflow. Add a bootstrap command to create a synthetic organisation, merchant and scoped API key. Display a new key once, store only a digest and support revocation. Keep tests in disposable databases with an explicit destructive-operation guard.

| Data group | Required records and constraints |
| --- | --- |
| Identity | Organisations, memberships, merchants, API keys and sessions. Tenant and merchant ownership must be enforceable by foreign keys |
| Commands | Payment, refund, payout, reservation, operation and idempotency record. Unique merchant order reference and unique operation reference |
| Accounting | Accounts, journals and postings with tenant, currency, event reference and immutable timestamps. One journal per successful operation |
| Delivery | Outbox, consumer inbox, callback receipts, delivery attempts and failed messages. Unique logical event per consumer |
| Reconciliation | Statement versions, source lines, matching runs, matches, exceptions, notes and resolutions |
| Audit | Actor, action, reason, object, time and correlation ID with redacted details |

Introduce tables in the milestones that first use them. Use migrations for actual schema creation. Protect posted journals against modification or deletion by the application role. Enforce positive amounts, account ownership, one currency, at least two postings and equality of totals at commit in PostgreSQL, for example with a controlled posting function and deferred constraint checks. Prevent later insertion into a final journal. Derive balances from postings. Any cached projection must be rebuildable and verifiable.

### First API contract

~~~http
POST /v1/merchants/{merchant_id}/payments
Authorization: Bearer <merchant-key>
Idempotency-Key: willow-WB-1042-capture-1
Content-Type: application/json
~~~

~~~json
{
  "order_reference": "WB-1042",
  "amount_minor": 12500,
  "currency": "GBP",
  "payment_method": "sim_success"
}
~~~

Accept only documented simulator tokens such as sim_success and sim_decline. Reject unknown fields, raw card or bank data, unbounded labels and invalid currency. Inject faults through a separate local administrative control. The first valid command returns HTTP 202 with payment ID, operation ID, accepted state and a status URL. Persist the payment, operation, idempotent response and outbox record in one transaction. The worker in Milestone 2 consumes that event.

- Scope an idempotency key to merchant, method and concrete action path. Fingerprint the validated canonical request. Same key and payload return the original status and body, including under concurrent requests. Same key with changed payload returns 409. A different key cannot create a second capture of the same merchant order. Keep records for the life of the demo.
- Use 401 for missing or invalid credentials, 403 for lack of permitted action, 404 for missing or foreign resources, 409 for conflicts, 422 for validation, 429 for rate limits and 503 for temporary unavailability. Return a stable error code, safe message and correlation ID. Never echo credentials or arbitrary inputs.
- Implement GET /health/live, GET /health/ready, payment list and detail, operation status, account balances, journal list and journal detail. Use bounded cursor pagination and OpenAPI examples. Test the internal posting service directly before wiring real provider outcomes. Never expose a public "mark successful" endpoint.

**Verify and continue.** Migrate a clean database. Race at least 20 equal requests for one order. Assert a single payment, command and logical outbound event. Test conflicting keys, fee rounding, rejected unbalanced journals, insertion into a finalised journal, rollback on mid-write failure and isolation between merchants. Post the canonical example in a disposable integration test and reconcile every penny.

## Milestone 2 | Process payments through an independent simulator

### Build the provider

Create a separate HTTP application with its own operation journal, callback delivery queue, statement source and deterministic fault controls. Support POST /captures, POST /refunds, POST /payouts, GET /operations/{reference} and a bounded statement export. Authenticate internal service requests. The caller generates and persists a stable provider reference before the first attempt. Enforce one outcome per provider reference and validate that retries carry the same operation data.

Commit the provider result and scheduled callback before simulating a dropped reply. A lost response must be reproducible without rolling back the provider transaction. Host an inspector that reports provider operations independently of application journals. Support success, decline, delayed response, unavailable service, duplicate callbacks, out-of-order events, lost callbacks and accepted-then-timeout. Faults are scoped to a particular demo run and expire automatically.

### Reliable messaging and convergence

1. Publish committed outbox events to RabbitMQ. Claim short leases using row locks, release database locks before network I/O, handle unroutable messages and mark published only after confirmation. Recover abandoned leases. Duplicate publication after a crash is expected.
2. Use a versioned envelope with event_id, type, schema_version, merchant_id, operation_id, correlation_id, causation_id and occurred_at. Validate payloads at the consumer. Keep delivery attempt identity separate from logical event identity.
3. Claim work durably, call the provider outside the database transaction and persist the outcome using a shared state transition service. Acknowledge the message only after durable completion or durable scheduling of follow-up work. An inbox entry that says "started" cannot suppress recovery after a crash.
4. Verify incoming simulator callbacks over the exact raw request bytes using a maintained HMAC implementation, timestamp, constant-time comparison and a dedicated local secret. Bound body size and delivery age. Sign fresh delivery timestamps on retries. Keep the semantic provider event ID stable across duplicate deliveries. Match reference, merchant, currency, amount and operation type before applying anything. Store redacted receipt metadata for duplicates and rejected mismatches.
5. Model accepted → processing → succeeded or failed. A timeout leads to unknown. Resolve unknown via provider lookup, verified callback or idempotent resubmission of the same reference when appropriate. Stale progress cannot undo a terminal result. Conflicting terminal facts open an investigation. Do not manufacture a failure when only delivery failed.
6. Persist one successful state change, reservation consumption if relevant, journal, audit entry and downstream event in the same application transaction. Use database uniqueness and locking to converge response, callback, redelivery and polling races. A declined operation creates no journal.
7. Use bounded exponential backoff with jitter and a retry budget. Route poison messages to a dead-letter queue with a sanitised explanation. Provide authorised inspection and audited redrive of the original operation. Keep unresolved money movement distinct from message status. Document delivery as at least once with idempotent effects.

**Verify and continue.** Use real RabbitMQ and both databases. Kill a worker after provider acceptance but before local commit. Restart and prove there is one provider capture and one journal. Repeat with the relay interrupted after publish, a lost callback, duplicate success, bad signature, stale event, conflicting amount and a definitive decline. Record the observed timeline and counts.

## Milestone 3 | Refunds, reservations and maker-checker payouts

Implement merchant-scoped endpoints under /v1/merchants/{merchant_id}. All financial POST requests require idempotency keys. Authenticate human approval actions separately from merchant API keys.

| Route suffix | Behaviour |
| --- | --- |
| POST /payments/{id}/refunds | Validate the requested amount and reserve both refundable capacity and merchant funds in one transaction |
| GET /refunds/{id} | Show reservation, provider status, event history and resulting journal |
| POST /payouts | Create a request in awaiting_approval and reserve available funds |
| POST /payouts/{id}/approve | Require a distinct authorised reviewer, recheck holds and enqueue exactly one provider operation |
| POST /payouts/{id}/reject | Require a reason, release the pending reservation and audit the decision |
| GET /payouts/{id} | Return request, decision, reservation history and provider result |
| GET /balances | Return payable, reserved, available, clearing, revenue and an as-of time in pence |

Implement local users and scoped sessions here so review separation works before the UI is built. Use a maintained password hashing library, expiring server sessions, HttpOnly SameSite cookies, secure cookies under HTTPS, CSRF controls for mutations, restricted origins and login rate limiting. Enforce permissions at every route and job boundary.

| Role | Allowed actions |
| --- | --- |
| Owner | Manage members, credentials and local demo settings. Cannot bypass two-person approval |
| Operator | Create payments, request refunds or payouts, import statements and investigate exceptions |
| Reviewer | Approve or reject another user's payout and resolve eligible investigations with evidence |
| Viewer | Inspect redacted data in the assigned merchants only |

Scope API keys to permitted merchant actions. Keys cannot approve payouts or change roles. Provide an offline seed with distinct test identities and a secure way to obtain local sign-in instructions. The CLI demo must use two independently authenticated identities. Prevent reusing a session or changing roles to approve one's own request.

Use deterministic locking for concurrent refunds, payout requests, approval and reservation release. Expire abandoned unapproved payouts with a scheduled task. Never expire an in-flight reservation solely because the network timed out. Show gross, fee, successful refunds, pending holds and effective available balance separately. Retain successful capture history when later refunds change the displayed payment summary.

**Verify and continue.** Race two £70 refunds against a single £125 payment. Exactly one can reserve. Race a refund against a payout for the same funds. Prove availability never goes negative, a repeated refusal cannot double-release, and a timed-out payout cannot be requested again against held funds. Test a full refund using two funded captures, self-approval, unauthorised actions, cross-tenant lookups and audit history.

## Milestone 4 | Reconcile independent statements

Build a versioned statement pipeline that compares two independently persisted views of the same simulated activity. Statements come from the processor's records. Expected movements come from posted application clearing entries. Never generate both sides from a shared query.

### Import and match

- Support a direct simulator export and bounded UTF-8 CSV uploads. Require merchant, statement identifier, revision, currency, opening balance, closing balance and a half-open UTC interval [start, end) as metadata. Use the provider's effective timestamp for matching. Define an explicit cut-off and a grace window for in-flight operations. Persist source checksum, source row numbers, import actor and time.
- Each line represents one external clearing movement. Positive amounts increase clearing. Refunds and payouts are negative. The internal fee allocation has no separate provider line. Use stable external references, never amount alone. The illustrative final export for the demo is below.

~~~csv
line_id,operation_reference,kind,amount_minor,currency,effective_at
L1,cap_WB1042,capture,12500,GBP,2026-01-15T09:00:00Z
L2,ref_WB1042,refund,-2500,GBP,2026-01-15T09:05:00Z
L3,pay_WB1042,payout,-9750,GBP,2026-01-15T09:30:00Z
~~~

- Validate required fields, file size, row limit, integer ranges, timestamps, currencies and opening + sum(lines) = closing. Reject malformed files atomically with row-specific diagnostics. A structurally valid statement can still disagree with the application. For the incorrect first fixture, use a refund of -2400 and a closing balance of 10100 before payout. The corrected pre-payout version closes at 10000. The final post-payout statement closes at 250.
- Deduplicate repeated imports for the same merchant, coverage and checksum. Treat changed content at the same revision as a conflict. Store corrected versions immutably. A new version supersedes the old one for current reporting without double-counting overlapping periods. Keep historical runs inspectable.
- Match on merchant, reference, kind and currency, then compare signed amounts. Classify exact, amount mismatch, missing at provider, missing locally, duplicate, timing pending and conflicting identity. Surface duplicate source references without silently collapsing them. Keep timing-pending cases out of final missing totals until the grace interval expires. Schedule rechecks using a controllable clock.
- Record matched counts, both closing balances, signed difference defined as provider minus application, absolute unmatched totals and issue counts by reason. A net zero difference can hide offsetting exceptions. Require every material exception to be cleared before marking a run clean.
- Implement POST /statements/import, GET /statements/{id}, POST /reconciliation-runs, GET /reconciliation-runs/{id}, GET /exceptions, POST /exceptions/{id}/assign, POST /exceptions/{id}/notes and POST /exceptions/{id}/resolve under the merchant prefix. Give investigations owned, auditable transitions and evidence links. A free-text note alone cannot make an unmatched amount disappear. A reviewer may resolve the original exception after the corrected run proves the match.
- Provide safe CSV and JSON exports. Escape spreadsheet formula prefixes in untrusted text fields while preserving numeric types. Include source revision, filter scope and run ID. Run imports and matching as idempotent background jobs visible through a status endpoint.

**Verify and continue.** Exercise exact, missing, wrong amount, duplicate, late arrival, malformed file, corrected revision and two offsetting discrepancies. Show the first demo discrepancy is +100 pence, payout is blocked, reconciliation alone changes zero journal rows and the corrected final run has zero unresolved exceptions. Confirm a second import creates no duplicate match.

## Milestone 5 | Build the operator dashboard

Design a focused operations console called LedgerFlow. Keep a persistent **Simulation · GBP** indicator and merchant selector. Use precise typography, right-aligned tabular numbers, signed movements, readable timestamps, visible focus states and text labels alongside status colours. Show the reason for unavailable actions. Prioritise the operator's next decision over decorative charts.

| Screen | Required interactions |
| --- | --- |
| Overview | Select merchant and time interval. View gross captured, refunds, earned fees, payable, reserved, available, pending operations and open discrepancies. Distinguish period flows from point-in-time balances. Drill into contributing records |
| Payments | Search by order, operation and provider reference. Filter by status and date. Submit synthetic payment, inspect timeline and request refund with a preview of remaining capacity |
| Payment details | Align business events, HTTP attempts, provider outcomes, message redeliveries and journal links on one timeline. Explain why several attempts produced one financial effect |
| Ledger | Browse accounts, inspect journal debit and credit columns, running balances and trial balance. Open the linked payment, refund or payout. Export a selected range |
| Payouts | Request an amount, preview holds, see pending approval and switch to a separately authenticated reviewer session for approval or rejection |
| Reconciliation | Preview import validation, compare statement revisions, show external and internal values side by side, filter exceptions, assign work, add notes and verify corrections |
| System activity | Inspect queue depth, pending outbox, unknown outcomes, failures and retries. Link a dead letter to a safe redrive action and its audit trail |
| Demo lab | Launch the five-minute walkthrough, step through response loss, duplicate delivery, mismatch and correction, then inspect the generated evidence |
| Settings | Manage membership, scopes, key rotation, revocation and audit history. Display newly generated secrets once |

Build the pages against the live API. Use a same-origin backend proxy for browser sessions. Avoid embedding operator credentials or long-lived API keys in client code. Provide accessible forms, confirmation summaries for consequential actions, helpful empty and error states, debounced search, deep links, stable pagination and mobile layouts. Format dates with explicit time zones. Update the timeline through authenticated SSE with reconnect and polling fallback. Enforce access control on event streams, downloads and all direct API calls.

Provide an isolated read-only showcase with precomputed synthetic history from real demo executions. Enforce read-only permissions on the server. Keep fault controls restricted to local sandbox runs. Replaying the demonstration creates a new isolated run and leaves earlier evidence untouched.

**Verify and continue.** Use Playwright with separate operator and reviewer browser contexts. Complete the demonstration through the UI, reload a detail URL, compare dashboard totals with ledger queries and verify no unauthorised mutation succeeds. Check keyboard navigation, narrow screens, long references, empty merchants, revoked sessions and disconnected live updates. Capture screenshots using only synthetic data.

## Milestone 6 | Reliability, observability and measured performance

### Failure laboratory

Provide repeatable CLI and automated integration scenarios. Prefer deterministic fault injection at named boundaries and observable checkpoints. Exercise at least one real process kill and restart in an isolated test stack. Keep the control plane unavailable outside local test mode. Never target another Compose project, database or service.

| Injected condition | Evidence required after recovery |
| --- | --- |
| API disconnect after committing the command | Identical retry returns the original operation |
| Broker unavailable during submission | Command remains in the outbox and is published after recovery |
| Relay crash after publisher confirmation | Duplicate delivery produces one operation |
| Worker exit after simulated capture | Provider lookup converges to one journal |
| Delayed or duplicate callbacks | Status does not regress and all delivery attempts remain visible |
| Two refunds compete with a payout | No negative available balance and no overspending |
| Poison message followed by audited redrive | Bounded attempts, visible dead letter, no duplicate posting |
| Corrupted statement followed by a correction | Preserved discrepancy history, eventual clean result, unchanged journals |

### Operational evidence

Propagate correlation IDs and OpenTelemetry trace context through HTTP and message headers. Link a retry to its originating operation. Emit redacted structured logs. Add a local trace viewer and provision Prometheus and Grafana with dashboards for API error rates, latency, worker throughput, oldest unpublished event, queue backlog, retry rate, duplicate suppression, ageing unknown operations, reconciliation differences and invariant violations. Never put merchant, order or request identifiers in metric labels.

Add local alert rules and runbooks for a stalled relay, growing dead-letter queue, unknown result past threshold, imbalance and failed reconciliation. Include diagnostic queries and safe recovery steps. Never auto-repair accounting history. Implement a read-only ledgerflow verify command that recomputes journal equality, reference uniqueness, clearing movements, merchant availability, reservation ownership and projection consistency. Return nonzero on invariant failure and emit a machine-readable report.

### Load and correctness testing

- Use Hypothesis to generate bounded sequences of captures, partial refunds, failures, duplicate events and payout decisions. Compare against a small independent integer reference model. Include rounding boundaries, cross-merchant isolation and concurrent histories. Save reproducible failure seeds.
- Provide smoke and scale profiles. Start small, then target 10,000 distinct synthetic orders at up to 100 virtual clients with a reproducible distribution of matching retries, declines and timeouts. Use explicit time, memory and disk limits, isolated merchants and separate clean and impaired runs. Do not apply these loads to external services.
- Measure HTTP acceptance latency separately from time to terminal result. Record attempted requests, unique operations, provider successes, settled journals, failures, duplicate deliveries, backlog, drain time and unresolved outcomes. Report throughput and p50/p95/p99 with hardware, versions, duration, worker count and workload seed. Reconcile all accepted orders after a bounded drain.
- Require zero duplicate economic effects, zero unbalanced journals and zero unexplained lost operations. Explain unknown or failed results individually. Report any broken invariant as a failure regardless of throughput. Profile one bottleneck, implement one justified improvement and rerun the same workload. Report actual differences even when performance regresses.

**Verify and continue.** Run the fault matrix, property tests, integrity verifier and a bounded benchmark. Export raw redacted results and a short engineering report. If host capacity prevents the target scale, record the actual achieved workload and limiting factor. Never extrapolate measured throughput.

## Milestone 7 | Package the finished product and prove a clean start

### Local delivery contract

Provide a working Docker Compose release with the application and processor databases, RabbitMQ, one-shot migrations, API, independent processor, outbox relay, worker, scheduler and web dashboard. Use health checks, bounded readiness waits, restart-safe bootstrap, persistent volumes and a separate monitoring profile. Install the ledgerflow CLI inside the API image. Bundle migrations and runtime assets. Avoid relying on undeclared files from the development machine.

Implement the following commands so a new developer with Docker Compose can run the product from the root in PowerShell. These are required entry points for the agent to create and verify. Document actual equivalents if a platform limitation forces a change.

~~~powershell
# Create ignored local configuration and secrets without overwriting existing files
docker compose run --rm --no-deps setup

# Build, migrate and start the local application
docker compose up --build -d --wait
docker compose exec -T api ledgerflow bootstrap --demo
docker compose exec -T api ledgerflow demo run --scenario lost-response --json
docker compose exec -T api ledgerflow verify --demo --json

# Optional local monitoring stack
docker compose --profile monitoring up -d --wait

# Inspect service status and stop without deleting data
docker compose ps
docker compose --profile monitoring stop
~~~

Make setup a self-contained, explicitly invoked utility service that can run before .env exists. Ensure Compose configuration parses with safe defaults, setup has no dependency on the full stack and normal startup cannot silently use shared default credentials. Document the printed local URLs and the secure local retrieval of demo credentials. Keep JSON output free of secrets.

Supply commands for seeding, verification, separate smoke and failure suites, screenshot capture, benchmarking, backup and restore. Demonstrate a coordinated backup of both fictional data stores after quiescing writes and draining pending work. Restore into a separate disposable environment. Recompute balances and reconcile operation references before claiming success. Document any broker recovery limitations.

### CI, documentation and portfolio evidence

- Add a least-privilege GitHub Actions workflow for pull requests and pushes. Install from lockfiles. Run Python lint, formatting, type checks, unit and property tests, real database and broker tests, contract tests, frontend lint, type checks, component tests, production build and a headless browser smoke run. Use test-only secrets. Keep scale benchmarks separately invocable. Run the equivalent commands locally. Distinguish workflow creation from a verified remote run.
- Write a README with a concise product explanation, five-minute demo, exact Windows commands, architecture diagram, screenshot, example API requests, failure walkthrough, simulation limitations, verification commands and troubleshooting. Document the ledger model, status transitions, lock order, consistency boundaries, migrations, message schemas and recovery procedures.
- Include diagrams for a normal payment and the accepted-then-timeout case. Record design decisions for the outbox, idempotency, separation of processor records, reservation logic and settlement matching. Explain the limits of the demonstration and why retries can occur even when journals remain unique.
- Produce a sanitised evidence bundle from actual executions. Include a machine-readable demo report, final trial balance, statement comparison, correlated trace, fault matrix, benchmark commands and results, screenshots and a short local Playwright walkthrough recording. Keep large generated artefacts out of Git and link their local paths in the final handoff.

### Final acceptance checklist

Run the complete matrix against the integrated product. Fix regressions and rerun the affected checks. Record the evidence in docs/progress.md.

- [ ] A fresh isolated setup works from the documented commands. Health checks pass, migrations run once, data survives a restart and bootstrap is repeatable.
- [ ] The dashboard and CLI complete the lost-response scenario using two distinct people for payout review. There is a single successful capture despite retries.
- [ ] The canonical check shows 12500 captured, 2500 refunded, 9750 paid out, 250 in clearing, 250 in fee revenue, zero payable and zero active reservations. Three journals contain seven postings with 24750 on each side.
- [ ] The incorrect statement shows a +100 difference. The history preserves the correction and identifies the reviewer. No unresolved issue remains on the final statement.
- [ ] Concurrency, duplicate handling, restricted access, callback verification, worker recovery, broker outage and late statement scenarios all have executable tests.
- [ ] The role matrix is enforced in APIs, UI, event streams and exports. No secrets, real payment data or external requests appear in demo artefacts.
- [ ] CI-equivalent checks, browser tests, backups, restore verification, benchmark and read-only integrity checks have recorded results. Every blocked check has an exact reason and retry command.
- [ ] No hard-coded live metrics, unreachable pages or fake success buttons remain. Demo assets reflect the actual running build. Local startup and shutdown instructions match the release.

## Final response from the coding agent

Give one concise report with the delivered features, local URLs, start and stop commands, demo steps, tests passed and failed, actual benchmark results, evidence paths and any unresolved risks. Separate implemented work from verified behaviour. If a genuine dependency remains blocked, identify the affected checks and give the precise recovery step after finishing everything else. Do not finish by asking whether to start the next milestone.
