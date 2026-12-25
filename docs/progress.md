# Progress

Maintained by the coordinator. Status words: `todo`, `running`, `built` (code exists, not independently checked),
`verified` (checked by the coordinator, evidence below), `blocked`.

## How the work is split

Codex agents (model `gpt-6-luna`, through gaffer) write code in parallel lanes with separate file lists.
Shared interfaces: `contracts/conventions.md` and `contracts/processor-http.md`. Task briefs and verdicts are local
under `.gaffer/`.

| Milestone | Requirement | Lane | Status |
| --- | --- | --- | --- |
| 0 | Git, dependency locks, dev PostgreSQL (two isolated databases) and RabbitMQ | coordinator | verified |
| 1 | Payment command, idempotency, ledger enforcement, first API, CLI bootstrap | m1-core, m1-fix | verified |
| 2 | Independent processor simulator | sim-core, sim-fix | verified |
| 2 | Outbox relay, worker, callbacks, convergence, dead letters | m2-messaging, m2-fix | verified, 12 crash and fault cases |
| 3 | Refunds, reservations, users and sessions, maker-checker payouts | m3-payouts, m3-fix | verified, 48 named tests |
| 4 | Statement import, matching, exceptions, exports | m4-recon, m4-fix, coordinator | verified, 64 named tests |
| 5 | Web foundation: shell, proxy, components, login | web-shell | verified |
| 5 | Dashboard screens against `contracts/dashboard-api.md` | web-core, web-ops, web-jobs | verified: 84 browser tests with intercepted responses, and the live run below |
| 5 | Dashboard API, live updates | m5-api | verified |
| 5 | `ledgerflow verify` | m5-verify | verified, also with `--demo` on the release |
| 5 | Demo lab, evidence export, showcase | m5-demo | verified by tests and on the running release |
| 5 | Browser run against the live API, screenshots, recording | web-live, web-live2, coordinator | verified: 16 tests against the running release |
| 6 | Metrics, traces, alerts, runbooks | m6-observe, coordinator | verified on the running release; all read-only runbook commands ran in PowerShell |
| 6 | Failure lab, wider property tests, load tests, report | m6-lab, coordinator | verified: eight of eight failures, 10,000 orders without and with faults |
| 7 | Compose release, setup, monitoring profile | infra-stack | verified: all ten services start healthy; capture, refund and payout settled through the containers |
| 7 | CI workflow and local check script | ci, coordinator | the same steps pass locally; GitHub runs since 2026-12-23, see "GitHub runs" |
| 7 | Backup and restore | m7-backup, rewritten by the coordinator | verified: round trip, damaged dump, changed balance, open work, documented restore |
| 7 | README, architecture, API examples, evidence | docs, coordinator | verified against the running release |
| 7 | Clean start | coordinator | verified in a separate Compose project from Git-tracked files only |

## Commands run and results

| Date | Command | Result |
| --- | --- | --- |
| 2026-12-22 | `uv lock` and `uv sync --python 3.13` | 98 packages resolved |
| 2026-12-22 | `docker compose up -d --wait db rabbitmq` | both healthy; databases `ledgerflow` and `processor` have separate owners |
| 2026-12-22 | `npm install` in `apps/web` | 0 vulnerabilities; `@types/node` raised to 24 to satisfy vitest |
| 2026-12-22 | `uv run pytest tests/unit tests/property tests/integration tests/contract` | 38 passed, rerun by the coordinator |
| 2026-12-22 | `ruff check`, `ruff format --check`, `mypy` on `src/ledgerflow` | pass |
| 2026-12-22 | `npm run lint`, `typecheck`, `test`, `build` in `apps/web` | pass, 12 tests |
| 2026-12-22 | `uv run pytest tests/processor_sim` plus 11 separate HTTP probes | 25 passed, 11 of 11 |
| 2026-12-22 | `uv run pytest tests/unit tests/property tests/integration tests/contract` after milestone 2 | 59 passed, includes real process kills |
| 2026-12-22 | `uv run pytest tests/release` | 8 passed |
| 2026-12-22 | `python .gaffer/gate.py .gaffer/tasks/m3-required.txt` (named tests, ruff, mypy, full suite) | 115 passed |
| 2026-12-22 | `node .gaffer/web-gate.mjs` (format, lint, types, unit, build, browser) | 15 unit, 71 browser tests passed |
| 2026-12-22 | `docker compose up --build -d --wait`, `bootstrap --demo`, one capture, refund and payout over HTTP | all healthy; self-approval 403, reviewer approval 200, payout succeeded |
| 2026-12-22 | `node .gaffer/web-gate.mjs` after the import-job screens | 15 unit, 84 browser tests passed |
| 2026-12-22 | `python .gaffer/gate.py .gaffer/tasks/m4-all-required.txt` | 188 passed |
| 2026-12-22 | `python .gaffer/gate.py .gaffer/tasks/m5-demo-required.txt` | 278 passed, three runs |
| 2026-12-22 | `uv run pytest tests/processor_sim` after the callback lease fix | 26 passed |
| 2026-12-22 | `node .gaffer/web-gate.mjs` after the types were tied to OpenAPI | 15 unit, 84 browser tests passed |
| 2026-12-22 | `docker compose exec -T api ledgerflow demo run --scenario lost-response --json` on the release | exit 0 twice, about 7 s each; one earlier run failed because fault controls were off in the local `.env` |
| 2026-12-22 | `docker compose exec -T api ledgerflow verify --demo --json` on the release | exit 0 |
| 2026-12-22 | All PowerShell blocks of `docs/api-examples.md` in Windows PowerShell 5.1 against the release | ran to the end; replay 202 with the same IDs, changed body 409 |

| 2026-12-22 | `uv run python scripts/capture.py` | 16 live browser tests passed, 12 pictures and one recording |
| 2026-12-22 | `ledgerflow lab run --scenario all --json` | first run 7 of 8: one test expected no callback while the API could deliver one. Fixed in the test, then 8 of 8 |
| 2026-12-22 | `benchmarks/run.py --profile scale`, four runs of 10,000 orders | 2 failed the ten-minute delivery limit, then 2 passed after two fixes; money was correct in all four. `docs/evidence/benchmark.md` |
| 2026-12-22 | `docker compose up --build -d --wait` over existing data | migrations 0007 and 0008 applied, `verify` clean |
| 2026-12-22 | README commands in a separate Compose project, from Git-tracked files | setup, start (47 s with cached image layers), bootstrap twice, demo, verify, stop and start with the data kept, monitoring profile: all exit 0 |
| 2026-12-22 | `scripts/backup.py`, `scripts/restore_check.py`, documented restore into the separate project | 472 operations and 672 account balances identical |
| 2026-12-22 | `uv run pytest tests/release/test_backup_restore.py` | 7 passed |
| 2026-12-22 | Final code: ruff, format, mypy, `pytest tests/unit tests/property tests/integration tests/contract` | first run 319 passed, 2 failed; after the fixes 321 passed in 14 minutes |
| 2026-12-22 | Final code: `pytest tests/processor_sim tests/release` | 41 passed |
| 2026-12-22 | Final code: web format, lint, types, unit tests, build, browser tests | 17 unit and 84 browser tests passed |
| 2026-12-22 | Final code: `scripts/capture.py` | 16 live browser tests passed |

## Review findings already fixed

- Milestone 7: the documented restore did nothing, because the database container has a read-only file system. `bootstrap --demo`
  reported success although the restored demo users had other passwords and could not sign in. The first backup lane delivered a restore check that could not run.
- Milestone 6: the relay fell behind under load and every commit scanned the whole `postings` table (decision 0012).
- Milestone 5: while a result was unknown, the payment page said "Gross captured £125.00" and "the independent processor
  recorded 0 operations". The application cannot know either.
- Milestone 5: operators could not start the demo in the real application, because the permission was missing from the role
  table. The payment timeline showed each refund request twice.
- Milestone 5: the live event stream could miss late commits and leak connection slots; lock waits ended as HTTP 500; the first
  partial refund was shown as blocked. `tests/integration/test_dashboard_review.py`.
- Milestone 5: an abandoned demo run blocked every later one, and the evidence export failed while the simulator was down.
  `tests/integration/test_demo_review.py` failed in five of six cases before the fix.
- The simulator sent a "deliver twice" callback up to 15 times. Every browser CSV import would have been refused, because the
  revision went out as text. The web types are now compared with the OpenAPI document at compile time.
- Milestone 4: ten defects that the passing suite did not show, each with a test that failed first
  (`tests/integration/test_reconciliation_review.py`). The worst: finished rechecks stayed due for ever, so after 25 of them no new
  run was processed; and a line that a corrected statement removed left an exception that nobody could clear, which blocked payouts.
- Sign-out was never committed, so a signed-out cookie kept working. `tests/integration/test_session_revocation.py`.
- Import screen: a corrected file reused the rejected job's idempotency key, and Back returned to a finished job and bounced forward.

- Milestone 3: four code paths locked an operation before the accounts while others did the reverse, so a callback and a retry could
  deadlock. `tests/integration/test_lock_order.py` fails on the old code in all four and passes now.
- Milestone 3: a provider success without a reservation left a succeeded operation without a journal. Checks now run first.
- Milestone 3: the database accepted an approved payout with no requester or approver. A CHECK now requires both, and that they differ.

- Milestone 2: a stale object read under a row lock let a late event overwrite a settled operation. Reproduced by a test, fixed.
- Milestone 2: endless requeue on unexpected errors, payments stuck in `processing`, and retry-queue head blocking.
- Simulator: refunds skipped the provider balance check, so the provider balance could go negative.
- Compose: databases published ports on an internal network, which Docker silently drops.

- Migration `0001` was generated from live models and would have broken every later clean install. It is now frozen SQL.
- The request body cap could be bypassed with a chunked upload. Lists were unbounded and unstable.
- Two first journals for one merchant raced on account creation.

## Blockers

None. Twice, background agent runs were killed from outside with exit code 127 and no verdict (01:58 and 02:18). The cause is
not proven. The machine was short of memory both times, so at most two heavy lanes run together, and free memory is
logged in `.gaffer/logs/memory.log`.

## Final acceptance checklist

| Requirement | State | Evidence |
| --- | --- | --- |
| Fresh setup from the documented commands, health checks, one-time migrations, data survives a restart, repeatable bootstrap | done | Separate Compose project from Git-tracked files. Image layers came from the build cache |
| Dashboard and CLI complete the lost-response scenario with two people, one capture | done | 16 live browser tests; `ledgerflow demo run` exit 0 |
| Canonical amounts: 12500, 2500, 9750, 250, 250, 0, 0; three journals, seven postings, 24750 on each side | done | `docs/evidence/demo-report.json`, `docs/evidence/trial-balance.json` |
| Wrong statement shows +100, correction and reviewer stay in the history, nothing unresolved at the end | done | `test_demo_discrepancy_plus_100_then_corrected_and_resolved`, `test_resolve_needs_reviewer_and_later_proving_run` |
| Concurrency, duplicates, restricted access, callback checks, worker recovery, broker outage, late statements have tests | done | `test_two_concurrent_refunds_only_one_reserves`, `test_refund_races_payout_for_same_funds`, `test_cross_tenant_lookups_are_404`, `test_bad_signature_expired_and_mismatched_callback_are_rejected_and_recorded`, `test_late_arrival_after_grace_is_missing`, `docs/evidence/fault-matrix.json` |
| Roles enforced in API, screens, event streams and exports; no secret in artefacts | done | `test_role_matrix_every_route`, `test_every_merchant_route_is_in_role_matrix`, `test_sse_ends_when_membership_is_removed`; 15 local secret values searched in 278 tracked files, the container logs and the image histories: no match |
| CI-equivalent checks, browser tests, backup, restore, benchmark and integrity checks have results | done | Table above, and "GitHub runs" below |
| No fixed numbers posing as live data, no unreachable page, no fake button; pictures show the running build | done | Pictures taken again after the last screen change |

## GitHub runs

The repository was pushed on 2026-12-23. The newest result is on the [Actions page](https://github.com/mokkshchoudhary/LedgerFlow/actions).

| Run | Result | Cause and fix |
| --- | --- | --- |
| [51210789044](https://github.com/mokkshchoudhary/LedgerFlow/actions/runs/51210789044) | all four jobs failed | On Linux the setup container could not write into a folder owned by another user (fixed in `compose.yaml` and `setup.py`). With Linux fonts the overview's daily table was 1 pixel wider than a phone screen (it now scrolls in its own box). One unit test needed PostgreSQL (moved to the integration tests). One callback test counted callbacks of earlier tests (fixed) |
| [51213718964](https://github.com/mokkshchoudhary/LedgerFlow/actions/runs/51213718964) | python, web and browser-smoke passed; integration 307 passed, 1 failed | A demo test copied the first run's evidence before that run's last callback had arrived. The test now waits for it |
| [51215867181](https://github.com/mokkshchoudhary/LedgerFlow/actions/runs/51215867181) | all four jobs passed | 308 integration, 47 unit and release, 17 web unit, 84 browser, 16 live browser and 7 backup tests |

## Next action

None open in this brief.
