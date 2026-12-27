#!/bin/sh
# Runs once, when the PostgreSQL volume is created. Creates the two runtime roles with their real passwords.
set -eu
psql -v ON_ERROR_STOP=1 -v app="$OMNIQA_APP_DB_PASSWORD" -v sys="$OMNIQA_SYSTEM_DB_PASSWORD" \
  -U "$POSTGRES_USER" -d "$POSTGRES_DB" <<'SQL'
create role omniqa_app login password :'app' nosuperuser nobypassrls;
create role omniqa_system login password :'sys' nosuperuser bypassrls;
SQL
