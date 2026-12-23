# Failed reconciliation

## Meaning

The latest statement comparison has an open material exception or a nonzero signed provider-minus-application clearing difference. A payout can be blocked while an exception remains open.

## First checks

```powershell
docker compose ps api scheduler processor
docker compose exec -T scheduler ledgerflow health scheduler
docker compose logs --tail=100 api
docker compose logs --tail=100 scheduler
```

Inspect runs and open exceptions without changing them:

```powershell
docker compose exec -T db psql -U ledgerflow_app -d ledgerflow -c "BEGIN TRANSACTION READ ONLY; SELECT id, merchant_id, statement_version_id, status, difference_minor, open_material_exceptions, created_at FROM reconciliation_runs ORDER BY created_at DESC LIMIT 25; SELECT id, run_id, reason, difference_minor, status, created_at FROM reconciliation_exceptions WHERE material AND status IN ('open', 'investigating') ORDER BY created_at DESC LIMIT 50; COMMIT;"
```

## Safe recovery

Compare the immutable statement revision with the corresponding provider export and internal journal references in the Reconciliation screen. If the provider statement is wrong, import its corrected revision, run matching, and have an authorised reviewer resolve the original exception with that clean run as evidence. If an import job is stalled, restore the scheduler and let its bounded retry process continue.

## Never

Never edit a statement revision, silently remove an exception, or alter a journal or balance to match a CSV. A note alone does not resolve a difference.

## Confirm recovery

```powershell
(Invoke-RestMethod -Uri http://127.0.0.1:8100/metrics) -split "`n" | Select-String 'ledgerflow_reconciliation_(open_exceptions|difference_minor)'
docker compose exec -T api ledgerflow verify --json
```

The corrected run should be clean, the original history should remain visible, and the relevant exception should be resolved only with reviewer evidence.
