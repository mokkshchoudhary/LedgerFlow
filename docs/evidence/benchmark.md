# Load test: 10,000 orders

Measured on 22 December 2026. These numbers describe one laptop and one local simulator. They say nothing about a
production system.

## Result

With the final code, 10,000 different orders from 100 virtual clients were accepted, settled and fully delivered, once
without and once with injected faults. In both runs every order had exactly one provider operation, every successful
capture had exactly one journal, and `ledgerflow verify` found no broken rule.

| Measure | No faults | With faults |
| --- | ---: | ---: |
| Orders accepted | 10,000 | 10,000 |
| HTTP requests, including 20% deliberate repeats | 11,987 | 12,004 |
| Successful captures / journals | 9,509 / 9,509 | 9,489 / 9,489 |
| Failed (all planned declines) | 491 | 511 |
| Unresolved orders, undelivered messages | 0, 0 | 0, 0 |
| Orders with a lost reply and a lost callback | 0 | 355 |
| Repeated messages after a lost reply | 0 | 355 |
| Time to accept an order, p50 / p95 / p99 | 2.4 / 2.7 / 2.9 s | 2.4 / 3.0 / 3.4 s |
| Time from acceptance to the final result, p50 / p95 / p99 | 200 / 319 / 329 s | 204 / 318 / 328 s |
| Sending all orders | 292 s | 298 s |
| Emptying the queues afterwards | 571 s | 547 s |
| Orders per second over the whole run | 11.6 | 11.8 |

The clients send as fast as they can, so orders arrive about three times faster than they settle. Most of the
200 seconds is time in the queue. In the small run (200 orders, 10 clients, 2 workers) an order was accepted in 0.2 s
and settled after 13 s, median values.

## What limited it, and what changed

All three runs below used the same workload, seed and computer.

| Run | Undelivered after 10 minutes | Final result p50 / p95 | Rows read by full scans of `postings` | Verdict |
| --- | ---: | ---: | ---: | --- |
| 1. Before | 6,085 | 263 / 446 s | 1,356 million | FAIL |
| 2. Relay marks a batch in one transaction | 2,833 | 269 / 472 s | 1,356 million | FAIL |
| 3. Index on journal and account postings | 0 | 200 / 319 s | 9 million | PASS |

1. **The relay fell behind.** It sorted the whole backlog for each batch and used one transaction per event. Run 2 kept
   the backlog near zero, but orders did not settle faster: the median was 2% slower and p95 6% slower. The queue had
   only moved to the workers.
2. **Every commit scanned the `postings` table.** The database checks that each journal balances, and no index
   supported that check. In samples taken while the queues emptied, commits that were busy on the CPU fell from
   288 of 400 samples to 15 of 300. Run 3 settled orders 24% faster at the median and 29% faster at p95 than run 1.

What limits it now:

- The test runs the Python processes on Windows and PostgreSQL in Docker. One query there and back takes 2.2 ms, and an
  order needs dozens of them. The worker spends most of its time waiting for replies.
- The simulator is one process and delivers four callbacks at a time.
- The API is one process. It accepted about 34 orders per second, which explains the 2.4 seconds with 100 clients.

Money was correct in all four runs, including the two that failed the delivery limit.

## Conditions

- AMD laptop with 8 cores and 16 threads, 32 GB of memory, Windows 11, Docker Desktop. It was not idle: a browser
  and other containers were running.
- Python 3.13.7, PostgreSQL 17.10, FastAPI 0.168.4, SQLAlchemy 2.1.10, Locust 2.48.0.
- One API, one simulator, one relay, one scheduler and eight workers. Temporary databases and queues, removed afterwards.
- Seed 1042. 400 merchants, £125.00 per order, 5% declines, 20% repeats with the same key. The fault run also lost 4% of
  the replies together with their callback, and sent 5% of the callbacks twice.
- Limits: 20 minutes to send, 10 minutes to empty the queues, at least 400 MB of free memory and at most 2 GB of test
  data. No limit was reached except the 10 minutes in runs 1 and 2.

Raw results: [1-baseline](benchmark/1-baseline.json), [2-relay-batches](benchmark/2-relay-batches.json),
[3-posting-indexes](benchmark/3-posting-indexes.json), [4-with-faults](benchmark/4-with-faults.json).

## Repeat it

The databases and the broker must be running (`docker compose up -d --wait db rabbitmq`).

```powershell
uv run python benchmarks/run.py --profile smoke --impairment none --seed 1042 --out benchmark-results
uv run python benchmarks/run.py --profile scale --impairment none --seed 1042 --workers 8 --out benchmark-results
uv run python benchmarks/run.py --profile scale --impairment faults --seed 1042 --workers 8 --out benchmark-results
```

The small run takes about two minutes, a large one about 17. Exit code 1 means that a check failed.
