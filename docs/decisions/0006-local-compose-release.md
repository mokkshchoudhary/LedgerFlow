# Decision 0006: Local Compose release boundaries

## Status

Accepted for the local simulator release.

## Decision

Use one PostgreSQL 17 server with separately owned `ledgerflow` and `processor`
databases, one RabbitMQ broker, and separate API, relay, worker, scheduler,
processor and web containers. The Python image is built once from the frozen uv
lockfile and serves both Python packages. The Next.js image uses `npm ci` and a
standalone runtime. App and monitoring services are loopback published only;
the browser network has no route to PostgreSQL or RabbitMQ.

The `setup` utility is opt-in and runs without the application stack. It adds
only missing `.env` keys and never prints generated values. Startup wrappers
reject empty secrets. The database receives its owner-role passwords because
the mounted first-volume initialization script must create those login roles;
application migration jobs also receive their matching owner password. The
PostgreSQL superuser password is limited to the database container.

Monitoring is an optional profile: Prometheus scrapes the API, Grafana loads a
provisioned Prometheus data source and dashboard, and Jaeger 2 provides local
OTLP ingestion and trace browsing. It has no dependency on external storage or
services.

## Consequences

- `docker compose run --rm --no-deps setup` remains usable before `.env` exists.
- A normal Compose start cannot silently fall back to a shared development
  password. The application roles are separate from the database superuser.
- PostgreSQL role passwords appear in the database container's initial setup
  environment for first-volume bootstrap. They are not passed to API, relay,
  worker, scheduler, processor or web containers.
- Broker messages may be published more than once after a relay crash; consumer
  inbox and domain uniqueness remain responsible for idempotent effects.
- Prometheus alert annotations point to the five named runbooks under
  `docs/runbooks/`; those runbooks must be supplied by the operations-documentation
  owner.
