# Aged unknown provider result

## Meaning

An operation's provider response was ambiguous and no authoritative success or failure has been recorded within the five-minute threshold. Its reservation, if any, remains held.

## First checks

```powershell
docker compose ps scheduler worker processor rabbitmq
docker compose exec -T scheduler ledgerflow health scheduler
docker compose exec -T worker ledgerflow health worker
docker compose logs --tail=100 scheduler
docker compose logs --tail=100 worker
```

List old unknown operations read-only:

```powershell
docker compose exec -T db psql -U ledgerflow_app -d ledgerflow -c "BEGIN TRANSACTION READ ONLY; SELECT id, kind, status, provider_reference, updated_at, next_check_at, recheck_attempts, needs_attention FROM operations WHERE status = 'unknown' ORDER BY updated_at LIMIT 50; COMMIT;"
```

## Safe recovery

Check the independent simulator's readiness with `Invoke-RestMethod -Uri http://127.0.0.1:8101/health/ready`. If it is healthy and the scheduler heartbeat is stale, restart only the scheduler:

```powershell
docker compose restart scheduler
```

Allow the scheduled provider lookup to resolve the persisted reference. If it reaches the retry budget, use the operation investigation flow and verify the provider facts before further action.

## Never

Never create a replacement capture, refund, or payout under a new reference. Never release an ambiguous reservation, mark an operation failed without provider evidence, or patch its journal.

## Confirm recovery

```powershell
(Invoke-RestMethod -Uri http://127.0.0.1:8100/metrics) -split "`n" | Select-String 'ledgerflow_operations_unknown'
docker compose exec -T api ledgerflow verify --json
```

The operation should become succeeded or failed from a verified provider fact, its reservation should be consumed or released by the domain transition, and unknown count should fall.
