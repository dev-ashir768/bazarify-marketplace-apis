#!/bin/sh
# Database + review-image backups (SRS 21). Runs in the `backup` compose service (postgres image).
#
#   backup.sh          run forever: one backup a day at the time set in the portal
#                      (also deletes backups an admin removed in the portal)
#   backup.sh now      run a single backup and exit
#
# Schedule and retention come from the portal (System > Backups > Schedule, stored in
# system_settings key "backups"); read again every 30 s. The BACKUP_* env vars below are only
# the fallback when nothing is saved yet (or the database can't be reached). Times are UTC.
# Layout: /backups/daily/<UTC timestamp>/{db.dump, review-images.tgz, SHA256SUMS}
#         /backups/weekly/<timestamp>  (Sunday backups, hard-linked: no extra space)
#         /backups/monthly/<timestamp> (backups made on the 1st, hard-linked: no extra space)
# Each backup is verified (pg_restore --list, checksums) before it is published, written to a
# temp dir and renamed atomically, so a crash never leaves a half backup that looks complete.
# Copy /backups off the VPS (rclone/rsync to another machine) for real disaster recovery.
set -eu

BACKUP_DIR=/backups
AT="${BACKUP_AT:-02:30}"
KEEP_DAILY="${BACKUP_KEEP_DAILY:-7}"
WEEKLY_DAY=7
KEEP_WEEKLY="${BACKUP_KEEP_WEEKLY:-4}"
MONTHLY_DAY=1
KEEP_MONTHLY="${BACKUP_KEEP_MONTHLY:-6}"
export PGHOST="${PGHOST:-postgres}" PGUSER="$POSTGRES_USER" PGPASSWORD="$POSTGRES_PASSWORD" PGDATABASE="$POSTGRES_DB"

log() { echo "$(date -u +%FT%TZ) backup: $*"; }

prune() {  # keep the newest $2 entries of $1
    ls -1 "$1" 2>/dev/null | sort -r | tail -n +"$(($2 + 1))" | while read -r old; do
        rm -rf "${1:?}/$old"
        log "pruned $1/$old"
    done
}

record() {  # status visible in GET /admin/system/health (jobs.last_runs.backup)
    psql -q -v ON_ERROR_STOP=1 -c "INSERT INTO model_versions (id, kind, version, params, rows, status, started_at, finished_at)
        VALUES (gen_random_uuid(), 'backup', 'pg_dump-v1', '{\"name\": \"$1\", \"bytes\": $2}', 0, '$3', now(), now())" \
        || log "could not record status (database down?)"
}

load_settings() {  # admin-edited schedule from the database; keeps the last good values on any problem
    row=$(psql -qtAF ' ' -c "SELECT value->>'daily_time', value->>'keep_daily', value->>'weekly_day', value->>'keep_weekly', value->>'monthly_day', value->>'keep_monthly' FROM system_settings WHERE key = 'backups'" 2>/dev/null) || return 0
    [ -n "$row" ] || return 0
    set -- $row
    case "$1" in [01][0-9]:[0-5][0-9]|2[0-3]:[0-5][0-9]) AT=$1 ;; esac
    case "$2" in ''|*[!0-9]*) ;; *) KEEP_DAILY=$2 ;; esac
    case "$3" in [1-7]) WEEKLY_DAY=$3 ;; esac
    case "$4" in ''|*[!0-9]*) ;; *) KEEP_WEEKLY=$4 ;; esac
    case "$5" in [0-9]|[12][0-9]) MONTHLY_DAY=$5 ;; esac
    case "$6" in ''|*[!0-9]*) ;; *) KEEP_MONTHLY=$6 ;; esac
}

run_backup() {
    load_settings
    ts=$(date -u +%Y%m%dT%H%M%SZ)
    tmp="$BACKUP_DIR/.tmp-$ts"
    mkdir -p "$tmp" "$BACKUP_DIR/daily" "$BACKUP_DIR/weekly" "$BACKUP_DIR/monthly"
    trap 'rm -rf "$tmp"; record "$ts" 0 failed' EXIT

    log "starting $ts"
    pg_dump -Fc -Z 6 -f "$tmp/db.dump"
    pg_restore --list "$tmp/db.dump" >/dev/null  # proves the archive is readable
    tar -C /data/review-images -czf "$tmp/review-images.tgz" .
    (cd "$tmp" && sha256sum db.dump review-images.tgz >SHA256SUMS)

    mv "$tmp" "$BACKUP_DIR/daily/$ts"
    trap - EXIT
    if [ "$KEEP_WEEKLY" -gt 0 ] && [ "$(date -u +%u)" = "$WEEKLY_DAY" ]; then
        cp -al "$BACKUP_DIR/daily/$ts" "$BACKUP_DIR/weekly/$ts"
    fi
    if [ "$KEEP_MONTHLY" -gt 0 ] && [ "$(date -u +%-d)" = "$MONTHLY_DAY" ]; then
        cp -al "$BACKUP_DIR/daily/$ts" "$BACKUP_DIR/monthly/$ts"
    fi
    # 0 = that kind is off: nothing new is made, and what already exists is left for the admin to delete.
    prune "$BACKUP_DIR/daily" "$KEEP_DAILY"
    [ "$KEEP_WEEKLY" -gt 0 ] && prune "$BACKUP_DIR/weekly" "$KEEP_WEEKLY"
    [ "$KEEP_MONTHLY" -gt 0 ] && prune "$BACKUP_DIR/monthly" "$KEEP_MONTHLY"
    bytes=$(du -sk "$BACKUP_DIR/daily/$ts" | cut -f1)
    record "$ts" "$((bytes * 1024))" succeeded
    log "done $ts ($(du -sh "$BACKUP_DIR/daily/$ts" | cut -f1))"
}

# Admin deleted a backup in the portal (DELETE /api/v1/admin/backups/<kind>/<stamp> drops a
# /backups/.deletes/<kind>__<stamp>.del marker; the API itself can't remove root-owned files).
# The name is validated again here: only <daily|weekly|monthly>/<timestamp> is ever removed.
process_deletes() {
    for marker in "$BACKUP_DIR"/.deletes/*.del; do
        [ -e "$marker" ] || continue
        id=$(basename "$marker" .del)
        kind=${id%%__*}
        stamp=${id#*__}
        case "$kind" in daily|weekly|monthly) ;; *) rm -f "$marker"; continue ;; esac
        case "$stamp" in [0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]T[0-9][0-9][0-9][0-9][0-9][0-9]Z) ;; *) rm -f "$marker"; continue ;; esac
        rm -rf "${BACKUP_DIR:?}/$kind/$stamp" "$BACKUP_DIR/.downloads/bazarify-backup-$kind-$stamp.zip"
        rm -f "$marker"
        log "deleted $kind/$stamp (asked in the portal)"
    done
}

if [ "${1:-}" = "now" ]; then
    run_backup
    exit 0
fi

# The daily backup is due once the clock passes $AT and none has been made on schedule today.
# (Comparing against a state file, not the clock alone, means a change of time in the portal takes
# effect immediately and a backup missed while this service was down still runs.)
due() {
    [ "$(date -u +%H:%M)" \> "$AT" ] || [ "$(date -u +%H:%M)" = "$AT" ] || return 1
    [ "$(cat "$BACKUP_DIR/.last-scheduled" 2>/dev/null)" != "$(date -u +%F)" ]
}

# Every 30 s: run when the daily time arrives, or when an admin asked for a backup
# (POST /api/v1/admin/backups drops a file into /backups/.requests).
log "schedule is read from the portal every 30s; on-demand requests and deletes are polled too"
mkdir -p "$BACKUP_DIR/.requests" "$BACKUP_DIR/.downloads" "$BACKUP_DIR/.deletes"
# The API runs as a non-root user (uid 1001 in docker/Dockerfile): it writes backup requests and
# builds download zips here. Backups themselves stay root-owned and read-only to it.
chown "${APP_UID:-1001}" "$BACKUP_DIR/.requests" "$BACKUP_DIR/.downloads" "$BACKUP_DIR/.deletes"
while true; do
    load_settings
    requested=$(find "$BACKUP_DIR/.requests" -name '*.req' | head -n 1)
    if due; then date -u +%F >"$BACKUP_DIR/.last-scheduled"; scheduled=1; else scheduled=; fi
    if [ -n "$requested" ] || [ -n "$scheduled" ]; then
        find "$BACKUP_DIR/.requests" -name '*.req' -delete  # one backup serves all pending requests
        [ -z "$requested" ] || log "on-demand backup requested"
        run_backup || log "FAILED (will retry at next schedule or request)"
    fi
    process_deletes
    # Download zips are a convenience copy: drop them after a day.
    find "$BACKUP_DIR/.downloads" -name '*.zip' -mmin +1440 -delete
    sleep 30
done
