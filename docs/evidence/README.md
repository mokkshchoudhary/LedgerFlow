# Evidence

Everything here comes from real runs on one laptop on 22 December 2026. All merchants, orders and amounts are fictional.
The files contain no passwords, keys, session tokens or callback signatures.

## One demonstration run

[demo-report.json](demo-report.json) links the order, the requests, the processor's own records, the callbacks, the
journals and the three statement versions of one lost-response run.

| Statement version | Refund line | Closing balance | Difference to the ledger |
| --- | ---: | ---: | ---: |
| 1, wrong on purpose | −£24.00 | £101.00 | +£1.00, payouts blocked |
| 2, corrected | −£25.00 | £100.00 | £0.00 |
| 3, after the payout | −£25.00 | £2.50 | £0.00 |

Final trial balance ([trial-balance.json](trial-balance.json)): three journals, seven postings.

| Account | Debit | Credit | Balance |
| --- | ---: | ---: | ---: |
| Processor clearing | £125.00 | £122.50 | £2.50 |
| Merchant payable | £122.50 | £122.50 | £0.00 |
| Platform fee revenue | £0.00 | £2.50 | £2.50 |
| **Total** | **£247.50** | **£247.50** | |

[trace.json](trace.json) is one trace of a capture from another run: API, relay, worker, processor and both callbacks.

## Failures and load

- [fault-matrix.json](fault-matrix.json): eight failures caused on purpose, with the records found afterwards. Repeat it
  with `$env:LEDGERFLOW_LAB_ENABLED = "true"; uv run ledgerflow lab run --scenario all --json`.
- [benchmark.md](benchmark.md): 10,000 orders, what slowed them down and what changed.

## Screens

| Picture | Shows |
| --- | --- |
| [overview.png](overview.png), [mobile-overview.png](mobile-overview.png) | Balances and open work, on a wide and a narrow screen |
| [payment-unknown.png](payment-unknown.png) | The result is unknown, and why a new charge would be risky |
| [payment-timeline.png](payment-timeline.png) | Repeated requests and callbacks with one journal |
| [reconciliation-mismatch.png](reconciliation-mismatch.png), [reconciliation-clean.png](reconciliation-clean.png) | The £1.00 difference, then the clean result |
| [payout-approval.png](payout-approval.png) | A second person approves the payout |
| [payments.png](payments.png), [ledger.png](ledger.png), [activity.png](activity.png), [settings.png](settings.png), [demo-lab.png](demo-lab.png) | The other screens |
| [grafana.png](grafana.png) | The monitoring dashboard after several demonstration runs |

`uv run python scripts/capture.py` makes the pictures again from the running release, except the Grafana one. It also records
the walkthrough as `docs/evidence/generated/walkthrough.webm`, which Git ignores because of its size.
