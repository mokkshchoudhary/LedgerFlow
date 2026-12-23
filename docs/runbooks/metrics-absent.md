# Expected metric absent

## Meaning

Prometheus did not receive one or more metric families required for operational visibility. HTTP request metrics can be absent briefly before the first API request; dependency-backed families should appear when their source is healthy.

## First checks

```powershell
docker compose ps api prometheus db rabbitmq
Invoke-RestMethod -Uri http://127.0.0.1:8100/health/ready
(Invoke-RestMethod -Uri http://127.0.0.1:8100/metrics) -split "`n" | Select-String '^# (HELP|TYPE) ledgerflow_'
docker compose logs --tail=100 api
docker compose logs --tail=100 prometheus
```

Read-only database availability check:

```powershell
docker compose exec -T db psql -U ledgerflow_app -d ledgerflow -c "BEGIN TRANSACTION READ ONLY; SELECT now() AS database_time, current_database() AS database_name; COMMIT;"
```

## Safe recovery

If database-backed families are absent, restore PostgreSQL connectivity and API readiness. If only queue depth is absent, verify RabbitMQ health and credentials, then restart only the API after the underlying connection issue is fixed so its short scrape cache clears:

```powershell
docker compose restart api
```

If Prometheus is not scraping, fix the local Prometheus target configuration and confirm that `ledgerflow-api` is up. Prometheus has no port on the host:

```powershell
docker compose exec -T prometheus wget -qO- http://127.0.0.1:9090/api/v1/targets
```

## Never

Never treat a missing series as zero, disable the alert, expose `/metrics` through the browser proxy, or edit ledger rows to make a metric return. Do not restart containers before checking service logs and dependencies.

## Confirm recovery

```powershell
(Invoke-RestMethod -Uri http://127.0.0.1:8100/metrics) -split "`n" | Select-String '^ledgerflow_'
docker compose ps api prometheus
```

Prometheus should show the API target as healthy and the affected metric families should be present. Confirm that the scrape does not contain merchant, order, operation, or credential values.
