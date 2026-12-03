#!/bin/sh
# Restore a backup made by backup.sh. DESTRUCTIVE: replaces the database and review images.
#
#   docker compose stop api worker-sync worker-images beat
#   docker compose run --rm -e CONFIRM=yes backup sh /usr/local/bin/restore.sh daily/20261203T023000Z
#   docker compose up -d
#
# Afterwards rebuild search (POST /api/v1/admin/search/reindex); the image cache regenerates itself.
set -eu

name="${1:?usage: restore.sh <daily|weekly>/<timestamp>   (see: ls /backups/daily)}"
dir="/backups/$name"
export PGHOST="${PGHOST:-postgres}" PGUSER="$POSTGRES_USER" PGPASSWORD="$POSTGRES_PASSWORD" PGDATABASE="$POSTGRES_DB"

[ -d "$dir" ] || { echo "no such backup: $dir"; exit 1; }
[ "${CONFIRM:-}" = "yes" ] || { echo "Refusing: this REPLACES the database and review images. Re-run with CONFIRM=yes."; exit 1; }

echo "verifying checksums..."
(cd "$dir" && sha256sum -c SHA256SUMS)

echo "restoring database from $name..."
pg_restore --clean --if-exists --no-owner --exit-on-error -d "$PGDATABASE" "$dir/db.dump"

echo "restoring review images..."
find /data/review-images -mindepth 1 -delete
tar -C /data/review-images -xzf "$dir/review-images.tgz"

echo "restore complete: $name"
