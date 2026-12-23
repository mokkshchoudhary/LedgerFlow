# Stalled outbox relay

## Meaning

The oldest committed event has waited over two minutes to publish. Commands may be accepted while their provider operation has not started.

## First checks

Run these from the repository root in PowerShell:

```powershell
docker compose ps relay rabbitmq api
docker compose exec -T relay ledgerflow health relay
docker compose logs --tail=100 relay
```

Inspect pending rows without changing them:

```powershell
docker compose exec -T db psql -U ledgerflow_app -d ledgerflow -c "BEGIN TRANSACTION READ ONLY; SELECT id, event_type, attempt_count, last_error, created_at, lease_until, next_attempt_at FROM outbox_events WHERE published_at IS NULL ORDER BY created_at LIMIT 25; COMMIT;"
```

## Safe recovery

If RabbitMQ is unhealthy, restore RabbitMQ first and confirm it is healthy. If RabbitMQ is healthy but relay heartbeat is stale, restart only the relay service:

```powershell
docker compose restart relay
```

Wait for the oldest event gauge to fall and confirm each intended operation through the payment or operation API.

## Never

Never mark outbox rows published by hand, delete events, edit a journal, or change a balance. Do not restart the database or unrelated Compose services to clear a relay alert.

## Confirm recovery

```powershell
docker compose exec -T relay ledgerflow health relay
(Invoke-RestMethod -Uri http://127.0.0.1:8100/metrics) -split "`n" | Select-String 'ledgerflow_outbox_(oldest_unpublished_seconds|pending)'
```

The health command should report a recent loop. The outbox age should decrease and pending count should drain.
