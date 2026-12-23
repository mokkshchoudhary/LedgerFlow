# Shared conventions

Every lane builds against this file and `processor-http.md`. AGENTS.md holds the product rules.

## Runtime

- Python 3.13 locally, code must stay valid on 3.11+. Run everything through `uv run`. Synchronous code
  throughout: SQLAlchemy 2 sync sessions, psycopg 3, `pika` for RabbitMQ, `httpx.Client`. FastAPI routes are plain
  `def` unless they need the raw request body or streaming.
- Standard library first. No new dependencies: if one seems necessary, say so in the final summary.
- Windows is a supported host. No Bash or Make in developer commands.

## Environment

Settings come from environment variables, then `.env` in the repository root. No secret has a default: a missing
one is a startup error that names the variable and never prints a value.

| Variable | Notes |
| --- | --- |
| `DB_HOST`, `DB_PORT` | default `127.0.0.1`, `5544` |
| `POSTGRES_PASSWORD` | superuser `postgres`; only tests and setup use it |
| `LEDGERFLOW_DB_OWNER_PASSWORD` | role `ledgerflow_owner`, database `ledgerflow`; migrations only |
| `LEDGERFLOW_DB_APP_PASSWORD` | role `ledgerflow_app`; every running application process |
| `PROCESSOR_DB_OWNER_PASSWORD` | role `processor_owner`, database `processor`; migrations only |
| `PROCESSOR_DB_APP_PASSWORD` | role `processor_app`; the running simulator |
| `LEDGERFLOW_DB_NAME`, `PROCESSOR_DB_NAME` | default `ledgerflow`, `processor`; tests override |
| `RABBITMQ_HOST`, `RABBITMQ_PORT`, `RABBITMQ_PASSWORD` | user `ledgerflow`; default `127.0.0.1`, `5673` |
| `RABBITMQ_VHOST` | default `/`; tests override |
| `PROCESSOR_BASE_URL` | default `http://127.0.0.1:8101` |
| `PROCESSOR_API_TOKEN`, `PROCESSOR_ADMIN_TOKEN` | see the processor contract |
| `PROCESSOR_ADMIN_ENABLED` | default `false` |
| `CALLBACK_SIGNING_SECRET` | HMAC key |
| `LEDGERFLOW_CALLBACK_URL` | default `http://127.0.0.1:8100/internal/processor/callbacks` |
| `LEDGERFLOW_ALLOWED_ORIGINS` | default `http://127.0.0.1:3100,http://localhost:3100` |

## Migrations

- Alembic. `alembic -c migrations/application/alembic.ini upgrade head` and
  `alembic -c migrations/processor/alembic.ini upgrade head`, each run as its owner role.
- One linear history per database. File names start with a sequence number: `0001_...py`, `0002_...py`.
- Migrations grant the app role only what it needs. The app role never owns tables.
- Never edit a migration that a later one builds on. Add a new one.

## Tests

- `tests/unit`, `tests/property`: no services. `tests/integration`: real PostgreSQL and RabbitMQ from
  `docker compose up -d db rabbitmq`, marked `integration`. `tests/processor_sim`: simulator tests.
- Integration tests create their own databases named `lftest_<random>` with the superuser, run the real migrations,
  and drop them afterwards. The helper refuses to drop any database whose name lacks the `lftest_` prefix.
  They never touch the `ledgerflow` or `processor` databases. RabbitMQ tests use their own vhost or
  uniquely prefixed queue names and delete them.
- Wait on observable conditions with a deadline. No bare sleeps to "let things settle".

## Identifiers and values

- Opaque IDs: prefix + `_` + 26-character ULID-style or UUID-hex token. Prefixes: `org_ usr_ mer_ key_ ses_ pay_
  op_ rfd_ pyo_ rsv_ jrn_ pst_ evt_ stm_ run_ exc_ cor_`.
- Provider references: `cap_`, `ref_`, `pay_` followed by a token. Generated and persisted by the application
  before the first provider attempt.
- Money: integer pence, `BIGINT`, columns and fields named `*_minor`. Transaction amounts 1 to 100_000_000_00.
- Times: `TIMESTAMPTZ`, UTC, serialised with `Z`.

## API

- Error body: `{"error": {"code": "snake_case", "message": "...", "correlation_id": "cor_...", "details": [...]}}`.
  `details` is optional and never echoes submitted values. Every response carries `X-Correlation-Id`.
- Lists: `?limit=` (1-100, default 25) and `?cursor=`, response `{"items": [...], "next_cursor": null}`.
- API keys: `Authorization: Bearer lfk_...`. Browser sessions: HttpOnly SameSite=Strict cookie `lf_session`, and
  `X-CSRF-Token` on every mutation.
- `POST /v1/auth/login` `{"username","password"}` returns `{"user": {...}, "csrf_token": "..."}` and sets the cookie.
  `POST /v1/auth/logout`. `GET /v1/auth/me` returns the user, memberships, merchants and `csrf_token`.
- Operation status values: `accepted`, `processing`, `unknown`, `succeeded`, `failed`. Payouts add
  `awaiting_approval`, `rejected` and `expired` before an operation exists.

## Working in parallel

- Several agents work in this repository at the same time. Files outside your allowed list may change or be
  half-written while you run. Leave them alone, and do not "fix" them.
- `docs/progress.md` belongs to the coordinator. Put what it should say in your final summary.
- Do not stop, restart or recreate containers. `db` and `rabbitmq` are already running.
