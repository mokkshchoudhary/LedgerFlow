#!/bin/sh
set -eu
for name in POSTGRES_PASSWORD LEDGERFLOW_DB_OWNER_PASSWORD LEDGERFLOW_DB_APP_PASSWORD PROCESSOR_DB_OWNER_PASSWORD PROCESSOR_DB_APP_PASSWORD; do
  eval "value=\${$name:-}"
  if [ -z "$value" ]; then
    echo "LedgerFlow startup blocked: required secret $name is empty. Run setup." >&2
    exit 78
  fi
done
exec /usr/local/bin/docker-entrypoint.sh "$@"
