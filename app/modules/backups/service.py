"""Admin access to backups made by the `backup` service (docker/backup.sh).

A backup zip holds the entire database (incl. password hashes) and customer photos, so:
  - only `backups:manage` can list/request/create links,
  - a download link is a signed token valid for LINK_TTL and usable exactly once,
  - every download is written to the audit log.

On-demand backups: the API drops a request file into /backups/.requests; the backup service
polls that folder and runs a backup within ~30 seconds (the API image has no pg_dump).
"""

import re
import uuid
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import jwt

from app.core.config import get_settings
from app.core.exceptions import AppError, AuthenticationError, NotFoundError
from app.core.redis import get_redis

LINK_TTL = timedelta(minutes=10)
STALE_REQUEST_TTL = timedelta(minutes=2)
TOKEN_TYPE = "backup_download"
KINDS = ("daily", "weekly", "monthly")
NAME_RE = re.compile(r"^(daily|weekly|monthly)/(\d{8}T\d{6}Z)$")
BACKUP_FILES = ("db.dump", "review-images.tgz", "SHA256SUMS")

RESTORE_README = """Bazarify backup {name}

Contents
  db.dump            PostgreSQL custom-format dump (pg_restore)
  review-images.tgz  customer review photos
  SHA256SUMS         checksums (sha256sum -c SHA256SUMS)

Restore on the server (DESTRUCTIVE - replaces current data):
  1. copy the three files to /backups/daily/{stamp}/ on the backups volume
  2. docker compose stop api worker-sync worker-images beat
  3. docker compose run --rm -e CONFIRM=yes backup sh /usr/local/bin/restore.sh daily/{stamp}
  4. docker compose up -d ; then POST /api/v1/admin/search/reindex

Keep this file safe: it contains all customer accounts (hashed passwords) and order data.
"""


@dataclass(frozen=True, slots=True)
class BackupInfo:
    name: str
    kind: str
    created_at: datetime
    size_bytes: int


def _root() -> Path:
    return Path(get_settings().backups_dir).resolve()


def _dir_for(name: str) -> Path:
    if not NAME_RE.fullmatch(name):
        raise NotFoundError("Backup not found")  # also rejects any path tricks ("../", absolute)
    path = (_root() / name).resolve()
    if _root() not in path.parents or not all((path / f).is_file() for f in BACKUP_FILES):
        raise NotFoundError("Backup not found")
    return path


def list_backups() -> list[BackupInfo]:
    out: list[BackupInfo] = []
    deleting = _pending_delete_names()
    for kind in KINDS:
        folder = _root() / kind
        if not folder.is_dir():
            continue
        for entry in folder.iterdir():
            name = f"{kind}/{entry.name}"
            m = NAME_RE.fullmatch(name)
            if name in deleting or not m or not all((entry / f).is_file() for f in BACKUP_FILES):
                continue
            created = datetime.strptime(m.group(2), "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
            size = sum((entry / f).stat().st_size for f in BACKUP_FILES)
            out.append(BackupInfo(name=name, kind=kind, created_at=created, size_bytes=size))
    return sorted(out, key=lambda b: (b.created_at, b.kind), reverse=True)


def _purge_stale(folder_name: str, pattern: str) -> int:
    """Drop request files the backup service never picked up (e.g. local dev without that container)."""
    folder = _root() / folder_name
    if not folder.is_dir():
        return 0
    cutoff = datetime.now(UTC).timestamp() - STALE_REQUEST_TTL.total_seconds()
    removed = 0
    for path in folder.glob(pattern):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)
                removed += 1
        except OSError:
            continue
    return removed


def _purge_stale_requests() -> int:
    return _purge_stale(".requests", "*.req")


def _pending_delete_names() -> set[str]:
    """Backups an admin removed that the backup service hasn't deleted yet: hidden from the list."""
    _purge_stale(".deletes", "*.del")
    folder = _root() / ".deletes"
    if not folder.is_dir():
        return set()
    return {p.stem.replace("__", "/", 1) for p in folder.glob("*.del")}


def request_delete(name: str) -> None:
    """Ask the backup service to delete a backup (the API can't: backups are root-owned, read-only to it)."""
    _dir_for(name)  # must exist (also rejects path tricks)
    folder = _root() / ".deletes"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{name.replace('/', '__')}.del").touch()
    except PermissionError as exc:
        raise AppError("Backup storage isn't writable by the API (is the backup service running?)") from exc


def request_backup() -> int:
    """Ask the backup service for a backup now. Returns the number of pending requests."""
    _purge_stale_requests()
    folder = _root() / ".requests"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{datetime.now(UTC):%Y%m%dT%H%M%S%f}.req").touch()
    except PermissionError as exc:
        raise AppError("Backup storage isn't writable by the API (is the backup service running?)") from exc
    return len(list(folder.glob("*.req")))


def pending_requests() -> int:
    _purge_stale_requests()
    folder = _root() / ".requests"
    return len(list(folder.glob("*.req"))) if folder.is_dir() else 0


def make_download_token(name: str, user_id: uuid.UUID) -> tuple[str, datetime]:
    _dir_for(name)  # must exist
    s = get_settings()
    expires = datetime.now(UTC) + LINK_TTL
    token = jwt.encode(
        {"type": TOKEN_TYPE, "sub": name, "uid": str(user_id), "exp": expires, "jti": uuid.uuid4().hex},
        s.secret_key.get_secret_value(),
        algorithm=s.jwt_algorithm,
    )
    return token, expires


async def consume_download_token(token: str) -> tuple[str, uuid.UUID]:
    """Validates and burns the token (single use). Returns (backup name, user id)."""
    s = get_settings()
    try:
        payload = jwt.decode(token, s.secret_key.get_secret_value(), algorithms=[s.jwt_algorithm])
    except jwt.PyJWTError as exc:
        raise AuthenticationError("Download link is invalid or has expired") from exc
    if payload.get("type") != TOKEN_TYPE:
        raise AuthenticationError("Download link is invalid or has expired")
    try:
        first_use = await get_redis().set(
            f"backup-link:{payload['jti']}", "1", nx=True, ex=int(LINK_TTL.total_seconds()) + 60
        )
    except Exception as exc:  # fail closed: without Redis we can't guarantee single use
        raise AppError("Downloads are temporarily unavailable") from exc
    if not first_use:
        raise AuthenticationError("This download link was already used; create a new one")
    return payload["sub"], uuid.UUID(payload["uid"])


def build_zip(name: str) -> Path:
    """Zip of one backup (cached for reuse; the backup service prunes old zips daily)."""
    source = _dir_for(name)
    out_dir = _root() / ".downloads"
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        out_dir.joinpath(".write-test").touch()
    except PermissionError as exc:
        raise AppError("Backup storage isn't writable by the API (is the backup service running?)") from exc
    target = out_dir / f"bazarify-backup-{name.replace('/', '-')}.zip"
    if target.is_file():
        return target
    tmp = target.with_suffix(".tmp")
    stamp = name.split("/")[1]
    # Contents are already compressed: store them (fast, no wasted CPU).
    with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_STORED) as zf:
        for f in BACKUP_FILES:
            zf.write(source / f, arcname=f)
        zf.writestr("README.txt", RESTORE_README.format(name=name, stamp=stamp))
    tmp.replace(target)  # atomic: a half-written zip is never served
    return target
