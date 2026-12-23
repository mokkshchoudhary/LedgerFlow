#!/bin/sh
# Runs once on a fresh volume. Two isolated databases on one server: the
# application and the processor never share a login or read each other's data.
set -eu

create_database() {
  db="$1"; owner="$2"; owner_password="$3"; app="$4"; app_password="$5"
  psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres \
    -v db="$db" -v owner="$owner" -v owner_password="$owner_password" \
    -v app="$app" -v app_password="$app_password" <<'SQL'
CREATE ROLE :"owner" LOGIN PASSWORD :'owner_password';
CREATE ROLE :"app" LOGIN PASSWORD :'app_password';
CREATE DATABASE :"db" OWNER :"owner";
REVOKE ALL ON DATABASE :"db" FROM PUBLIC;
GRANT CONNECT ON DATABASE :"db" TO :"app";
SQL
}

create_database ledgerflow ledgerflow_owner "$LEDGERFLOW_DB_OWNER_PASSWORD" ledgerflow_app "$LEDGERFLOW_DB_APP_PASSWORD"
create_database processor processor_owner "$PROCESSOR_DB_OWNER_PASSWORD" processor_app "$PROCESSOR_DB_APP_PASSWORD"
