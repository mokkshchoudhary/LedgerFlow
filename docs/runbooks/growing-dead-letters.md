# Open dead letters

## Meaning

At least one poison or exhausted operation message needs an operator to inspect its safe stored reason. Dead letters are separate from financial outcome state.

## First checks

```powershell
docker compose ps worker rabbitmq api
docker compose exec -T worker ledgerflow health worker
docker compose logs --tail=100 worker
docker compose exec -T api ledgerflow dead-letters list
```

Read recent dead-letter metadata:

```powershell
docker compose exec -T db psql -U ledgerflow_app -d ledgerflow -c "BEGIN TRANSACTION READ ONLY; SELECT id, event_id, operation_id, reason, redriven_at, created_at FROM dead_letters ORDER BY created_at DESC LIMIT 25; COMMIT;"
```

## Safe recovery

Confirm the provider and database are healthy, then inspect the referenced operation. Redrive only after the stored reason is understood and the operation remains unresolved. The CLI preserves the original operation reference and writes an audit event:

```powershell
$deadLetterId = 'dl_replace_with_inspected_id'
docker compose exec -T api ledgerflow dead-letters redrive $deadLetterId
```

## Never

Never edit or delete a dead-letter row, create a new payment to replace it, change balances, or modify journals. Never redrive a terminal operation to try to create another financial effect.

## Confirm recovery

```powershell
docker compose exec -T api ledgerflow dead-letters list
docker compose exec -T api ledgerflow verify --json
```

The inspected row should show as redriven when applicable. Verify must report no broken accounting invariant; operation status must converge through ordinary provider processing.
