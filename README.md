# LedgerFlow

LedgerFlow is a local simulator for payment processing and reconciliation. A merchant sends a payment request, the
processor accepts it, and the reply disappears. The merchant tries again. The processor then sends two callbacks. Was
the customer charged once? Do the books balance? Did the merchant receive the correct payout? LedgerFlow lets you cause
that failure, watch the recovery and check the result yourself.

**Everything here is fictional.** The merchants, orders, statements and payouts are synthetic. No money moves, and
nothing connects to a bank, a card network or any other external service.

![Overview screen of the operator dashboard](docs/evidence/overview.png)

## Start it

You need Docker Desktop with Compose and about 3 GB of free memory. Run these commands in PowerShell from this folder.

```powershell
# Write .env with random local secrets. An existing file keeps its values.
docker compose run --rm --no-deps setup

# Build the images, run the migrations and start everything.
docker compose up --build -d --wait

# Create the fictional merchant Willow Books and four test users.
docker compose exec -T api ledgerflow bootstrap --demo

# Show the sign-in names and passwords. They exist only on this computer.
docker compose exec -T api ledgerflow demo credentials
```

Open <http://127.0.0.1:3100> and sign in as `willow-operator`.

| Address | What it is |
| --- | --- |
| <http://127.0.0.1:3100> | Operator dashboard |
| <http://127.0.0.1:8100/docs> | API with OpenAPI documentation |
| `http://127.0.0.1:8101/inspector?merchant_id=<id>` | What the processor recorded for one merchant, read from its own database |
| <http://127.0.0.1:3101> | Grafana, only with the monitoring profile |
| <http://127.0.0.1:16686> | Jaeger traces, only with the monitoring profile |

All ports listen on `127.0.0.1` only. You can change them in `.env`.

```powershell
docker compose ps                                   # status
docker compose stop                                 # stop, keep the data
docker compose --profile monitoring up -d --wait    # add Prometheus, Grafana and Jaeger
docker compose --profile monitoring stop            # stop everything, monitoring included
```

## The five-minute demonstration

Open **Demo lab** in the dashboard and select **Start a new demo run**. Each run creates its own merchant, so earlier
runs stay as they were. For the two steps that need a second person, sign in as `willow-reviewer` in a private window.

| Step | What happens | What it shows |
| --- | --- | --- |
| 1. Charge | Order WB-1042 for £125.00. The processor captures the money and the reply is lost. | The result is *unknown*, not *failed*. The screen explains why a second charge would be risky. |
| 2. Retry | The same request goes out with its original key. Then the processor delivers the success twice and one stale event. | One capture at the processor and one journal, although there were several requests and callbacks. |
| 3. Refund | £25.00 goes back to the customer. | £100.00 can still be refunded. The merchant is owed £97.50, because the £2.50 fee is not returned. |
| 4. Reconcile | A statement arrives with a refund of £24.00. A corrected one follows. | A difference of £1.00 blocks payouts. The correction changes no journal, and both versions stay visible. |
| 5. Pay out | The operator requests £97.50 and the reviewer approves. | Nobody can approve their own request. The £2.50 that remains at the processor is the platform's fee. |
| 6. Prove | The totals are read again from the ledger and from the processor. | Three journals, seven postings, £247.50 on each side and no unexplained difference. |

The same demonstration runs from the command line. It exits with an error when any number differs:

```powershell
docker compose exec -T api ledgerflow demo run --scenario lost-response --json
docker compose exec -T api ledgerflow verify --demo --json
```

## How it works

```mermaid
flowchart LR
  M[Merchant or dashboard] --> A[API]
  A --> D[(Application database)]
  D --> R[Outbox relay] --> Q[RabbitMQ] --> W[Worker]
  W --> D
  W -- HTTP --> P[Processor simulator]
  P --> PD[(Processor database)]
  P -- signed callbacks --> A
  P -- statements --> S[Scheduler and matching]
  S --> D
```

The processor is a separate program with its own database. The application never reads that database. It learns what
happened from HTTP answers, signed callbacks and statements, as it would with a real provider.

What happens in the lost-reply case:

```mermaid
sequenceDiagram
  participant M as Merchant
  participant A as LedgerFlow
  participant P as Processor
  M->>A: Charge £125.00 (key K)
  A-->>M: 202 accepted
  A->>P: Capture, reference R
  Note over P: Money captured
  P--xA: Reply lost
  Note over A: Status: unknown. Nothing is posted.
  M->>A: Same request, same key K
  A-->>M: The original 202 answer
  P->>A: Success for R
  Note over A: One journal posted
  P->>A: Success for R again
  Note over A: Recorded and ignored
```

Four rules keep the books right:

- **The command and its message are saved together.** The payment and the message that starts it are written in one
  database transaction (an *outbox*). A broker outage delays a payment but cannot lose it.
- **Every attempt uses the same reference.** The reference is stored before the first attempt. The processor keeps one
  result per reference, so a retry cannot charge twice.
- **One operation has at most one journal.** The database enforces this. Messages and callbacks can arrive several
  times, but only the first success posts.
- **Unknown is a status.** A timeout never becomes a failure by itself. LedgerFlow asks the processor about the same
  reference and keeps the funds reserved until it has an answer.

More detail: [architecture and ledger model](docs/architecture.md), [API examples](docs/api-examples.md),
[design decisions](docs/decisions/), [runbooks](docs/runbooks/).

## Call the API

```powershell
$login = docker compose exec -T api ledgerflow demo credentials | ConvertFrom-Json
$headers = @{ Authorization = "Bearer $($login.api_key)"; 'Idempotency-Key' = 'readme-1' }
$body = @{ order_reference = 'README-1'; amount_minor = 12500; currency = 'GBP'; payment_method = 'sim_success' } | ConvertTo-Json

Invoke-RestMethod -Method Post -Headers $headers -ContentType 'application/json' -Body $body `
    -Uri "http://127.0.0.1:8100/v1/merchants/$($login.merchant_id)/payments"
```

Amounts are whole pence. Send the same request again and you get the same answer. Change the amount but keep the key, and
you get HTTP 409. `sim_decline` instead of `sim_success` gives a declined payment. [More examples](docs/api-examples.md)
cover refunds, payouts, approval and statements.

## Rules of this simulation

These rules are simplified on purpose. They are not advice about how a real provider works.

- GBP only. Each payment has one full capture and any number of partial refunds.
- The platform fee is 2% of the capture, rounded half up to a penny. It is never returned, so refunding everything
  needs funds from other payments.
- A refund or payout reserves the money first. Available money = owed to the merchant − reserved.
- Only a different signed-in person can approve a payout. An API key cannot.
- Journals cannot be edited or deleted. A corrected statement changes no journal.

## Check it yourself

| Command | What it checks |
| --- | --- |
| `docker compose exec -T api ledgerflow verify --json` | Recomputes every balance and invariant without writing. Exit code 1 means a violation. |
| `uv run python scripts/check.py` | Lint, types, unit, property, integration, contract, release and browser tests, and the web build |
| `uv run python scripts/check.py --only web-live` | Browser tests against the running release |
| `uv run python scripts/check.py --list` | All check names |
| `$env:LEDGERFLOW_LAB_ENABLED = "true"; uv run ledgerflow lab run --scenario all --json` | Eight failures, with real process kills, each followed by proof of recovery |
| `uv run python scripts/capture.py` | Browser tests against the running release, and new screenshots and recording |
| `uv run python scripts/check.py --only scale-benchmark` | 10,000 orders from 100 clients, about 17 minutes |
| `uv run python scripts/backup.py --out backups` | Pauses new work, waits for open work, saves both databases |
| `uv run python scripts/restore_check.py --from backups/<time>` | Restores a backup into a separate, temporary database and compares every balance and operation |

The checks outside the containers need Python 3.11 or later with [uv](https://docs.astral.sh/uv/) and Node.js 24. Run
`uv sync` once, and `npm ci` and `npx playwright install chromium` in `apps/web`. The database tests create and drop
their own databases, whose names start with `lftest_`.

Results of real runs, all listed in [docs/evidence](docs/evidence/README.md):

- [Load test](docs/evidence/benchmark.md): 10,000 orders on one laptop, without and with injected faults. Every
  successful capture had exactly one journal.
- [Failure matrix](docs/evidence/fault-matrix.json): what was broken on purpose and what was found afterwards.
- [Runbooks](docs/runbooks/) for a stalled relay, dead letters, unknown results, an imbalance and failed reconciliation.

## How this was built

The repository owner wrote the specification in [AGENTS.md](AGENTS.md) and directed the work: the architecture, the
ledger rules, the failure cases and the acceptance checks. AI coding agents (OpenAI Codex and Claude Code) wrote most of
the code, tests and documentation from it. [docs/progress.md](docs/progress.md) lists each requirement with its check
and result. GitHub Actions runs the tests on
every push, with real PostgreSQL and RabbitMQ for the integration tests.

## Limits

LedgerFlow is a demonstration. It has not been reviewed for production, for regulatory compliance or for commercial use.

- Everything runs on one computer. There is no failover for PostgreSQL or RabbitMQ.
- Messages are delivered *at least once*. Retries and duplicates are normal and stay visible; only their financial
  effect is unique.
- The two databases are separate, but one PostgreSQL server holds both.
- Measured speed applies to the computer that is named in the benchmark report.

## Problems

| What you see | What to do |
| --- | --- |
| `port is already allocated` | Another program uses the port. Change `WEB_PORT`, `API_PORT` or another port in `.env` and start again. |
| `startup blocked: required secret … is empty` | `.env` is missing or incomplete. Run the `setup` command again; it only fills in what is missing. |
| "The simulator's fault controls are switched off" | Set `PROCESSOR_ADMIN_ENABLED=true` in `.env` and run `docker compose up -d --wait`. |
| Password authentication fails after `.env` was replaced | The database keeps the passwords from its first start. Restore the old `.env`. |
| A payment stays *unknown* | Open **System activity**. The scheduler asks the processor again by itself. |
| A payout cannot be requested | Read the reason next to the button. An open reconciliation exception holds payouts. |
| `docker compose up` stops with an unhealthy service | `docker compose logs --tail 50 <service>` shows why. Low memory is the most common cause. |
