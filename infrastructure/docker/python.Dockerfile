FROM ghcr.io/astral-sh/uv:0.8.15 AS uv-bin

FROM python:3.13.5-slim-bookworm AS build
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/opt/venv
COPY --from=uv-bin /uv /uvx /bin/
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY src ./src
RUN uv sync --frozen --no-dev

FROM python:3.13.5-slim-bookworm AS runtime
ENV PATH="/opt/venv/bin:$PATH" PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
RUN groupadd --system --gid 10001 ledgerflow && useradd --system --uid 10001 --gid ledgerflow --no-create-home ledgerflow
COPY --from=build --chown=10001:10001 /opt/venv /opt/venv
COPY --chown=10001:10001 src ./src
COPY --chown=10001:10001 migrations ./migrations
COPY --chown=10001:10001 contracts ./contracts
COPY --chown=10001:10001 infrastructure/docker/runtime-fixtures ./fixtures
COPY --chown=10001:10001 infrastructure/docker/require-env.py /usr/local/bin/require-env
RUN chmod 0555 /usr/local/bin/require-env && install -d -o 10001 -g 10001 -m 0700 /var/lib/ledgerflow/secrets
USER 10001:10001
EXPOSE 8100 8101
CMD ["ledgerflow", "api"]
