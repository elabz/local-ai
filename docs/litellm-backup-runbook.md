# LiteLLM key database: backup and restore

The LiteLLM Postgres database on Prod holds every issued key (hashed), its model
grants, its `max_parallel_requests` cap and the spend logs. If it is lost, every
consumer needs a new key.

> **Not installed yet.** Items marked **[open]** depend on tasks in
> `openspec/changes/backup-litellm-postgres/tasks.md` (1.x, 3.x and 4.x). Until
> those are done, no backup is taken. The alert rule (3.2) comes last: it also
> fires when no backup has ever run.

Dumps hold hashed keys and spend logs. Keep them in the 0700 directories the
script makes, and never commit them or attach them to a ticket.

## What runs

| What | Where |
|------|-------|
| Schedule | `litellm-backup.timer` on Prod, daily 03:30 local time, and at boot if a run was missed |
| Script | `litellm/scripts/backup-postgres.sh` |
| Settings | `/etc/litellm-backup.env`, from `litellm/scripts/litellm-backup.env.example` |
| Copies on Prod | `LITELLM_BACKUP_DIR`, newest 14 — path **[open]** |
| Copies on the second host | `LITELLM_BACKUP_REMOTE_DIR`, newest 30 — host and path **[open: 1.2]** |
| Freshness metric | `litellm_backup.prom` in `LITELLM_BACKUP_REMOTE_METRICS_DIR` on PEA — **[open: 1.3, 3.1]** |
| Alert | `LiteLLMBackupStale` to Slack `#hardware-alerts` — **[open: 3.2]** |

Files are named `litellm-<UTC time>.dump` (`pg_dump` custom format). The script
reads each new dump back and counts its keys before it keeps it. A dump that is
empty, unreadable or without keys is thrown away, and nothing older is pruned.

If the key count is below half of the last good dump's, the run also fails: the
new dump is kept on Prod as `litellm-<UTC time>.suspect.dump`, nothing is pruned
or copied, and the metric is not updated. Every later run fails the same way until
the keys are back or the drop is accepted. A slow decline does not trip this.

The script writes dumps and the metric to one `LITELLM_BACKUP_REMOTE_HOST`. The
metric must reach PEA, where node-exporter runs. If task 1.2 picks the NAS for
the dumps, the script needs a separate metrics host first.

No password is needed: the scripts work inside the Postgres container over its
local socket.

## Install on Prod **[open: 4.1]**

`rsync` must be installed on both hosts, and `flock` (util-linux) on Prod. The
deploy user must be in the `docker` group.

1. As the deploy user, create an SSH key without a passphrase and add its public
   half to the second host's user. Connect once by hand to accept the host key;
   the script never answers a prompt.
2. Install the settings and fill in every empty value:
   ```bash
   sudo install -m 0644 litellm/scripts/litellm-backup.env.example /etc/litellm-backup.env
   sudoedit /etc/litellm-backup.env
   ```
3. Install the units and set the user. The service refuses to run until this
   drop-in exists:
   ```bash
   sudo install -m 0644 litellm/scripts/litellm-backup*.service litellm/scripts/litellm-backup.timer /etc/systemd/system/
   sudo mkdir -p /etc/systemd/system/litellm-backup.service.d
   printf '[Service]\nUser=%s\n' "$USER" | sudo tee /etc/systemd/system/litellm-backup.service.d/user.conf
   sudo systemctl daemon-reload
   ```
4. Run it once, check both hosts and the metric, then turn on the timer:
   ```bash
   sudo systemctl start litellm-backup.service
   journalctl -u litellm-backup.service -n 20
   sudo systemctl enable --now litellm-backup.timer
   systemctl list-timers litellm-backup.timer
   ```

## Test a dump (scratch restore)

Run this at rollout **[open: 4.3]** and before every change of the Postgres image:

```bash
litellm/scripts/restore-postgres.sh /path/to/litellm-<time>.dump
```

It starts its own Postgres container with no network and no mounts, restores the
dump, prints the key count and one key's alias, models and cap, and removes the
container. It never uses the production container names.

Compare with the live database (read-only). Keys issued after the dump explain a
difference in the count:

```bash
set -a; . /etc/litellm-backup.env; set +a
docker exec "$LITELLM_DB_CONTAINER" psql -U litellm -d litellm -c \
  'SELECT count(*) FROM "LiteLLM_VerificationToken"'
docker exec "$LITELLM_DB_CONTAINER" psql -U litellm -d litellm -c \
  'SELECT key_alias, models, max_parallel_requests FROM "LiteLLM_VerificationToken" ORDER BY 1'
```

The scratch container uses the Postgres image named in
`litellm/docker-compose.yml`. To test a newer one before the bump:

```bash
LITELLM_RESTORE_IMAGE=postgres:<new tag> litellm/scripts/restore-postgres.sh /path/to/dump
```

## Restore into production

This stops the proxy, so every consumer gets errors until it is back. Changes
made after the dump (new keys, changed caps, spend) are not in the result.

1. Run the scratch restore on the same dump first.
2. Then:
   ```bash
   set -a; . /etc/litellm-backup.env; set +a
   litellm/scripts/restore-postgres.sh --into-production /path/to/litellm-<time>.dump
   ```

The script stops the proxy, restores into a new database next to the live one,
checks that it holds keys, swaps the names, starts the proxy and waits for its
readiness check. If a step before the swap fails, the live database is unchanged
and the proxy is started again.

The replaced database is kept as `litellm_before_<time>`. To go back to it:

```bash
docker stop "$LITELLM_PROXY_CONTAINER"
docker exec "$LITELLM_DB_CONTAINER" psql -U litellm -d postgres --single-transaction \
  -c 'ALTER DATABASE litellm RENAME TO litellm_undone' \
  -c 'ALTER DATABASE litellm_before_<time> RENAME TO litellm'
docker start "$LITELLM_PROXY_CONTAINER"
```

Once the restored database is known to be good, drop the old one:
`docker exec "$LITELLM_DB_CONTAINER" dropdb -U litellm litellm_before_<time>`.

**If the volume is lost**: run `docker compose up -d` in `litellm/` to create an
empty database, copy the newest dump back from the second host, then follow the
steps above.

## When `LiteLLMBackupStale` fires **[open: 3.2]**

It means one of: no full success for 48 hours, a size of 0, or no metric at all.

1. On Prod, read the last run: `journalctl -u litellm-backup.service -n 50`. The
   line starting with `backup-postgres:` names the step that failed.
2. No recent run: `systemctl list-timers litellm-backup.timer`. If it is missing,
   enable it again (install step 4).
3. Act on the message:
   - `... is not set`: fill it in in `/etc/litellm-backup.env`.
   - `pg_dump failed`: is the Postgres container up? `docker ps`
   - `holds no virtual keys`: the live database may have been recreated empty.
     Check it now; the older dumps are still there. Stop the timer until it is clear.
   - `virtual keys fell from`: find out why before anything else. If keys were
     lost, restore from a dump that is not marked `suspect`. If the drop was
     intended, delete `.last-good-keys` in the dump directory and run the backup
     again. Suspect dumps are never pruned; delete them by hand afterwards.
   - `second host`: check SSH from Prod as the deploy user, and disk space there.
     The local dump was kept.
   - `freshness metric could not be written`: the metrics directory is missing
     or not writable on PEA.
4. The last run succeeded but the alert stays: check that
   `curl -s http://192.168.70.144:9100/metrics | grep litellm_backup` shows both
   series. If not, node-exporter is not reading the textfile directory
   **[open: 3.1]**.
5. Run `sudo systemctl start litellm-backup.service`. The alert clears after the
   next scrape.
