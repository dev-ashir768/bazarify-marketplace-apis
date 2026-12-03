#!/bin/sh
# Database + review-image backups (SRS 21). Runs in the `backup` compose service (postgres image).
#
#   backup.sh          run forever: one backup daily at $BACKUP_AT (UTC, default 02:30)
#   backup.sh now      run a single backup and exit
#
# Layout: /backups/daily/<UTC timestamp>/{db.dump, review-images.tgz, SHA256SUMS}
#         /backups/weekly/<timestamp>  (Sunday backups, hard-linked: no extra space)
# Each backup is verified (pg_restore --list, checksums) before it is published, written to a
# temp dir and renamed atomically, so a crash never leaves a half backup that looks complete.
# Copy /backups off the VPS (rclone/rsync to another machine) for real disaster recovery.
set -eu

BACKUP_DIR=/backups
KEEP_DAILY="${BACKUP_KEEP_DAILY:-7}"
KEEP_WEEKLY="${BACKUP_KEEP_WEEKLY:-4}"
AT="${BACKUP_AT:-02:30}"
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

run_backup() {
    ts=$(date -u +%Y%m%dT%H%M%SZ)
    tmp="$BACKUP_DIR/.tmp-$ts"
    mkdir -p "$tmp" "$BACKUP_DIR/daily" "$BACKUP_DIR/weekly"
    trap 'rm -rf "$tmp"; record "$ts" 0 failed' EXIT

    log "starting $ts"
    pg_dump -Fc -Z 6 -f "$tmp/db.dump"
    pg_restore --list "$tmp/db.dump" >/dev/null  # proves the archive is readable
    tar -C /data/review-images -czf "$tmp/review-images.tgz" .
    (cd "$tmp" && sha256sum db.dump review-images.tgz >SHA256SUMS)

    mv "$tmp" "$BACKUP_DIR/daily/$ts"
    trap - EXIT
    if [ "$(date -u +%u)" = "7" ]; then
        cp -al "$BACKUP_DIR/daily/$ts" "$BACKUP_DIR/weekly/$ts"
    fi
    prune "$BACKUP_DIR/daily" "$KEEP_DAILY"
    prune "$BACKUP_DIR/weekly" "$KEEP_WEEKLY"
    bytes=$(du -sk "$BACKUP_DIR/daily/$ts" | cut -f1)
    record "$ts" "$((bytes * 1024))" succeeded
    log "done $ts ($(du -sh "$BACKUP_DIR/daily/$ts" | cut -f1))"
}

if [ "${1:-}" = "now" ]; then
    run_backup
    exit 0
fi

next_run() {
    n=$(date -u -d "today $AT" +%s)
    [ "$n" -le "$(date -u +%s)" ] && n=$(date -u -d "tomorrow $AT" +%s)
    echo "$n"
}

# Every 30 s: run when the daily time arrives, or when an admin asked for a backup
# (POST /api/v1/admin/backups drops a file into /backups/.requests).
log "scheduled daily at $AT UTC (keep $KEEP_DAILY daily, $KEEP_WEEKLY weekly); on-demand requests polled every 30s"
mkdir -p "$BACKUP_DIR/.requests" "$BACKUP_DIR/.downloads"
# The API runs as a non-root user (uid 1001 in docker/Dockerfile): it writes backup requests and
# builds download zips here. Backups themselves stay root-owned and read-only to it.
chown "${APP_UID:-1001}" "$BACKUP_DIR/.requests" "$BACKUP_DIR/.downloads"
next=$(next_run)
while true; do
    requested=$(find "$BACKUP_DIR/.requests" -name '*.req' | head -n 1)
    if [ -n "$requested" ] || [ "$(date -u +%s)" -ge "$next" ]; then
        find "$BACKUP_DIR/.requests" -name '*.req' -delete  # one backup serves all pending requests
        [ -n "$requested" ] && log "on-demand backup requested"
        run_backup || log "FAILED (will retry at next schedule or request)"
        next=$(next_run)
    fi
    # Download zips are a convenience copy: drop them after a day.
    find "$BACKUP_DIR/.downloads" -name '*.zip' -mmin +1440 -delete
    sleep 30
done
