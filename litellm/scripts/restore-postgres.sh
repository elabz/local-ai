#!/usr/bin/env bash
# Restore a LiteLLM database dump.
#
#   restore-postgres.sh DUMP                     into a throwaway container
#   restore-postgres.sh --into-production DUMP   into the live database
#
# Without the flag this script starts its own Postgres container (no network, no
# mounts), restores there, prints the key count and one key's grants and cap,
# and removes the container. It does not read the production container names.
#
# With the flag it stops the proxy, restores into a new database beside the live
# one, swaps the two names in one transaction, and starts the proxy again. The
# replaced database is kept as litellm_before_<time>. If anything fails before
# the swap, the live database is unchanged and the proxy is started again.
#
# No password is used or printed; see docs/litellm-backup-runbook.md.
set -euo pipefail
umask 077

die() { echo "restore-postgres: $*" >&2; exit 1; }

usage() {
  echo "usage: restore-postgres.sh [--into-production] DUMP" >&2
  exit 2
}

into_production=no
if [ "${1:-}" = "--into-production" ]; then
  into_production=yes
  shift
fi
[ $# -eq 1 ] || usage
case $1 in -*) usage ;; esac
dump=$1

[ -f "$dump" ] || die "the dump file does not exist"
[ "$(head -c 5 "$dump" | tr -d '\0')" = PGDMP ] || die "the file is not a pg_dump custom-format dump"

wait_seconds=${LITELLM_RESTORE_WAIT_SECONDS:-120}
[[ "$wait_seconds" =~ ^[1-9][0-9]*$ ]] || die "LITELLM_RESTORE_WAIT_SECONDS must be a whole number of at least 1"

# wait_for COMMAND...: retry every 2 seconds until it succeeds or time runs out.
wait_for() {
  local waited=0
  until "$@" >/dev/null 2>&1; do
    waited=$((waited + 2))
    [ "$waited" -le "$wait_seconds" ] || return 1
    sleep 2
  done
}

# load CONTAINER DATABASE: restore the dump into an empty database.
# Postgres errors can quote table rows, so they go to a private file, not here.
load() {
  local errors
  errors=$(mktemp)
  docker exec -i "$1" pg_restore --username=litellm --dbname="$2" --no-password \
    --no-owner --exit-on-error --single-transaction <"$dump" >/dev/null 2>"$errors" \
    || die "pg_restore failed; its output may quote key rows, so it is in $errors (delete it after reading)"
  rm -f "$errors"
}

# report CONTAINER DATABASE: print the key count and one key's grants and cap.
report() {
  local keys
  keys=$(docker exec "$1" psql --username=litellm --dbname="$2" --no-password -XtA -v ON_ERROR_STOP=1 \
    -c 'SELECT count(*) FROM "LiteLLM_VerificationToken"') || die "cannot count the restored keys"
  [[ "$keys" =~ ^[0-9]+$ ]] || die "cannot count the restored keys"
  echo "virtual keys: $keys"
  [ "$keys" -gt 0 ] || die "the restored database holds no virtual keys"
  docker exec "$1" psql --username=litellm --dbname="$2" --no-password -XtA -v ON_ERROR_STOP=1 -c "
    SELECT format('sample key: alias=%s models=%s max_parallel_requests=%s',
                  coalesce(key_alias, '(none)'),
                  coalesce(array_to_string(models, ','), '(none)'),
                  coalesce(max_parallel_requests::text, '(none)'))
    FROM \"LiteLLM_VerificationToken\"
    ORDER BY key_alias NULLS LAST, max_parallel_requests NULLS LAST
    LIMIT 1" || die "cannot read a sample key"
}

restore_scratch() {
  # Same image as production, read from the compose file so the two cannot drift.
  # Override it to test a new Postgres image against the dump before a bump.
  local image=${LITELLM_RESTORE_IMAGE:-} compose
  compose="$(dirname "${BASH_SOURCE[0]}")/../docker-compose.yml"
  if [ -z "$image" ]; then
    image=$(awk '$1 == "image:" && $2 ~ /^postgres:/ { print $2; exit }' "$compose") || true
    [ -n "$image" ] || die "no postgres image found in the compose file; set LITELLM_RESTORE_IMAGE"
  fi

  scratch="litellm-restore-scratch-$(date -u +%Y%m%d%H%M%S)-$$"
  trap 'docker rm --force --volumes "$scratch" >/dev/null 2>&1 || echo "restore-postgres: check that container $scratch is gone" >&2' EXIT
  # Trust is safe here: with no network, only docker exec can reach the server.
  docker run --detach --name "$scratch" --network none \
    --env POSTGRES_USER=litellm --env POSTGRES_DB=litellm --env POSTGRES_HOST_AUTH_METHOD=trust \
    "$image" >/dev/null || die "cannot start the scratch container"
  # Ask over TCP: the image's first-boot server listens on the socket only and
  # is about to restart.
  wait_for docker exec "$scratch" pg_isready --host=127.0.0.1 --username=litellm --dbname=litellm \
    || die "the scratch database did not become ready"
  load "$scratch" litellm
  report "$scratch" litellm
  echo "scratch restore passed; production was not touched"
}

production_cleanup() {
  # A second Ctrl-C must not end the cleanup before the proxy is started again.
  trap '' INT TERM HUP
  if [ "$swapped" = no ] && [ "$created" = yes ]; then
    docker exec "$db" dropdb --username=litellm --no-password --if-exists "$new" >/dev/null \
      || echo "restore-postgres: could not drop the unfinished database $new" >&2
  fi
  if [ "$stopped" = yes ]; then
    docker start "$proxy" >/dev/null \
      || echo "restore-postgres: THE PROXY IS DOWN: could not start $proxy" >&2
  fi
}

restore_production() {
  [ -n "${LITELLM_DB_CONTAINER:-}" ] || die "LITELLM_DB_CONTAINER is not set"
  [ -n "${LITELLM_PROXY_CONTAINER:-}" ] || die "LITELLM_PROXY_CONTAINER is not set"
  db=$LITELLM_DB_CONTAINER
  proxy=$LITELLM_PROXY_CONTAINER
  local health=${LITELLM_HEALTH_URL:-http://localhost:4000/health/readiness} stamp
  stamp=$(date -u +%Y%m%d%H%M%S)
  new="litellm_restore_$stamp"
  local old="litellm_before_$stamp"
  stopped=no created=no swapped=no
  trap production_cleanup EXIT

  # Set before the call: a stop that reports failure may still have stopped it.
  stopped=yes
  docker stop "$proxy" >/dev/null || die "cannot stop the proxy; the database was not touched"
  created=yes
  docker exec "$db" createdb --username=litellm --no-password --template=template0 "$new" \
    || die "cannot create a database to restore into; the live database is unchanged"
  load "$db" "$new"
  report "$db" "$new"
  # One transaction: the proxy finds either the old database or the new one.
  docker exec "$db" psql --username=litellm --dbname=postgres --no-password -Xq -v ON_ERROR_STOP=1 \
    --single-transaction \
    -c "ALTER DATABASE litellm RENAME TO $old" \
    -c "ALTER DATABASE $new RENAME TO litellm" \
    || die "the swap failed; is something else connected to the database?"
  swapped=yes
  echo "restored; the replaced database is kept as $old"

  docker start "$proxy" >/dev/null || die "restored, but the proxy did not start"
  stopped=no
  wait_for curl -fsS --max-time 10 "$health" || die "restored, but the proxy is not ready"
  echo "production restore finished; the proxy is ready"
}

# Run the EXIT traps on a signal too.
trap 'exit 130' INT
trap 'exit 143' TERM HUP

if [ "$into_production" = yes ]; then
  restore_production
else
  restore_scratch
fi
