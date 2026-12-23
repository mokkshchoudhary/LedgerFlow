# Ledger invariant violation

## Meaning

The API observed a journal with fewer than two postings or debit and credit totals that differ. Any positive counter value is a critical incident.

## First checks

```powershell
docker compose ps api db
docker compose exec -T api ledgerflow verify --json
```

Inspect journal totals read-only:

```powershell
docker compose exec -T db psql -U ledgerflow_app -d ledgerflow -c "BEGIN TRANSACTION READ ONLY; SELECT j.id, j.operation_id, count(p.id) AS posting_count, coalesce(sum(CASE WHEN p.side = 'debit' THEN p.amount_minor ELSE 0 END), 0) AS debits, coalesce(sum(CASE WHEN p.side = 'credit' THEN p.amount_minor ELSE 0 END), 0) AS credits FROM journals j LEFT JOIN postings p ON p.journal_id = j.id GROUP BY j.id HAVING count(p.id) < 2 OR coalesce(sum(CASE WHEN p.side = 'debit' THEN p.amount_minor ELSE 0 END), 0) <> coalesce(sum(CASE WHEN p.side = 'credit' THEN p.amount_minor ELSE 0 END), 0); COMMIT;"
```

## Safe recovery

Preserve the report and affected IDs. Stop any operator workflow that depends on the affected merchant until engineering has identified a verified business reversal or code defect. Use supported correction flows only after the cause and evidence are reviewed.

## Never

Never update, delete, insert, or rebalance journal rows manually. Never edit account balances or clear the alert by resetting the counter. A reconciliation import cannot repair ledger history.

## Confirm recovery

```powershell
docker compose exec -T api ledgerflow verify --json
(Invoke-RestMethod -Uri http://127.0.0.1:8100/metrics) -split "`n" | Select-String 'ledgerflow_invariant_violations'
```

The verifier must report all checks passing. Investigate any remaining alert even if the current SQL query is clean; the counter is a high-water incident signal.
