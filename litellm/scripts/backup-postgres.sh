#!/usr/bin/env bash
# Back up the LiteLLM key database: dump, check, keep N copies here, copy to a
# second host, keep M copies there, then publish the freshness metric.
#
# Any failure exits non-zero. A dump is only given its final name, and old dumps
# are only pruned, after the new one has been read back and found to hold keys.
# A dump with less than half the keys of the last good one is kept aside as
# *.suspect.dump and also counts as a failure.
# The metric is written last, so it is only ever as new as the last full success.
#
# No password is used: pg_dump runs inside the Postgres container over its local
# socket, which the official image trusts.
#
# Settings come from the environment (litellm/scripts/litellm-backup.env.example);
# see docs/litellm-backup-runbook.md.
set -euo pipefail
umask 077

die() { echo "backup-postgres: $*" >&2; exit 1; }

need() {
  [ -n "${!1:-}" ] || die "$1 is not set (see litellm/scripts/litellm-backup.env.example)"
}

# These values become part of a remote shell command, so allow plain paths only.
need_path() {
  need "$1"
  [[ "${!1}" =~ ^/[A-Za-z0-9._/-]+$ ]] || die "$1 must be an absolute path of letters, digits and . _ / -"
}

need LITELLM_DB_CONTAINER
need_path LITELLM_BACKUP_DIR
need LITELLM_BACKUP_REMOTE_HOST
need_path LITELLM_BACKUP_REMOTE_DIR
need_path LITELLM_BACKUP_REMOTE_METRICS_DIR
[[ "$LITELLM_BACKUP_REMOTE_HOST" =~ ^[A-Za-z0-9_][A-Za-z0-9._@-]*$ ]] \
  || die "LITELLM_BACKUP_REMOTE_HOST must look like user@host"

keep_local=${LITELLM_BACKUP_KEEP_LOCAL:-14}
keep_remote=${LITELLM_BACKUP_KEEP_REMOTE:-30}
[[ "$keep_local" =~ ^[1-9][0-9]*$ ]] || die "LITELLM_BACKUP_KEEP_LOCAL must be a whole number of at least 1"
[[ "$keep_remote" =~ ^[1-9][0-9]*$ ]] || die "LITELLM_BACKUP_KEEP_REMOTE must be a whole number of at least 1"

# BatchMode: fail instead of waiting for a password nobody will type.
ssh_command=(ssh -o BatchMode=yes -o ConnectTimeout=15)
if [ -n "${LITELLM_BACKUP_SSH_KEY:-}" ]; then
  need_path LITELLM_BACKUP_SSH_KEY
  ssh_command+=(-i "$LITELLM_BACKUP_SSH_KEY" -o IdentitiesOnly=yes)
fi

container=$LITELLM_DB_CONTAINER
dir=$LITELLM_BACKUP_DIR
remote_host=$LITELLM_BACKUP_REMOTE_HOST
remote_dir=$LITELLM_BACKUP_REMOTE_DIR

mkdir -p "$dir"
chmod 700 "$dir"

exec 9>"$dir/.lock"
flock -n 9 || die "another backup is running"

name="litellm-$(date -u +%Y%m%dT%H%M%SZ).dump"
partial="$dir/.dump.partial"
metrics="$dir/.metrics.partial"
# Key count of the last good dump. A suspect dump never changes it, so the next
# run is compared with the same count. Deleting the file accepts a lower count.
baseline="$dir/.last-good-keys"
trap 'rm -f "$partial" "$metrics" "$baseline.partial"' EXIT

# --- Dump, and check it before it counts as a backup ---
docker exec "$container" pg_dump --username=litellm --dbname=litellm \
  --no-password --format=custom >"$partial" || die "pg_dump failed; existing dumps are unchanged"
[ -s "$partial" ] || die "pg_dump wrote an empty file; existing dumps are unchanged"

# Reading the whole dump back proves it is complete. Counting the key rows
# catches a valid dump of a recreated, empty database, which would otherwise
# push the good dumps out one night at a time. Only the count leaves the pipe:
# error output is dropped because it could quote dump contents.
keys=$(docker exec -i "$container" pg_restore --file=- <"$partial" 2>/dev/null | awk '
  /^COPY public\."LiteLLM_VerificationToken" / { rows = 1; next }
  rows && /^\\\.$/ { rows = 0 }
  rows { count++ }
  END { print count + 0 }') || die "the new dump cannot be read back; existing dumps are unchanged"
[ "$keys" -gt 0 ] || die "the new dump holds no virtual keys; existing dumps are unchanged"

if [ -e "$baseline" ]; then
  last_keys=$(cat "$baseline")
  [[ "$last_keys" =~ ^[1-9][0-9]*$ ]] || die "$baseline does not hold a key count; existing dumps are unchanged"
  if [ $((keys * 2)) -lt "$last_keys" ]; then
    # Not matched by the pruning below, so it can never push out a good dump.
    suspect="${name%.dump}.suspect.dump"
    mv "$partial" "$dir/$suspect"
    die "virtual keys fell from $last_keys to $keys; the new dump is kept as $suspect, nothing was pruned or copied. If the drop is intended, delete $baseline and run again"
  fi
fi

[ ! -e "$dir/$name" ] || die "$name already exists"
mv "$partial" "$dir/$name"
echo "$keys" >"$baseline.partial"
mv "$baseline.partial" "$baseline"
bytes=$(wc -c <"$dir/$name")
bytes=${bytes//[[:space:]]/}

# Names are fixed-width UTC times, so the glob lists the oldest first.
dumps=("$dir"/litellm-*Z.dump)
excess=$((${#dumps[@]} - keep_local))
if [ "$excess" -gt 0 ]; then
  rm -f -- "${dumps[@]:0:excess}"
fi

# --- Second host ---
"${ssh_command[@]}" "$remote_host" "umask 077 && mkdir -p '$remote_dir' && chmod 700 '$remote_dir'" \
  || die "cannot prepare the directory on the second host; the local dump $name is kept"
# rsync writes a temporary file and renames it, so a broken copy never looks whole.
rsync --times --perms --chmod=F600 -e "${ssh_command[*]}" "$dir/$name" "$remote_host:$remote_dir/$name" \
  || die "copy to the second host failed; the local dump $name is kept"
"${ssh_command[@]}" "$remote_host" "cd '$remote_dir' && test -s '$name' && ls -1 | grep '^litellm-.*Z\.dump\$' | sort -r | tail -n +$((keep_remote + 1)) | while read -r old; do rm -f -- \"\$old\" || exit 1; done" \
  || die "pruning on the second host failed"

# --- Freshness metric, last ---
cat >"$metrics" <<PROM
# HELP litellm_backup_last_success_timestamp_seconds Unix time of the last complete LiteLLM database backup.
# TYPE litellm_backup_last_success_timestamp_seconds gauge
litellm_backup_last_success_timestamp_seconds $(date +%s)
# HELP litellm_backup_bytes Size of the last complete LiteLLM database backup.
# TYPE litellm_backup_bytes gauge
litellm_backup_bytes $bytes
PROM
# World-readable: node-exporter runs as another user. It holds no secret.
rsync --perms --chmod=F644 -e "${ssh_command[*]}" "$metrics" \
  "$remote_host:$LITELLM_BACKUP_REMOTE_METRICS_DIR/litellm_backup.prom" \
  || die "the backup is complete but its freshness metric could not be written"

echo "backup-postgres: $name, $bytes bytes, $keys virtual keys, copied to the second host"
