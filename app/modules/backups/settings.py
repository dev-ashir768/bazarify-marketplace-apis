"""When backups run and how many are kept: edited by admins, read by the `backup` service.

Stored in `system_settings` (key "backups"). docker/backup.sh reads the same row with psql every
30 seconds, so a change applies without restarting anything. Times are UTC (the server's clock).
"""

from typing import Annotated

from pydantic import BaseModel, Field
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.system.models import SystemSetting

SETTINGS_KEY = "backups"
Time = Annotated[str, Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")]


class BackupSettings(BaseModel):
    daily_time: Time = "02:30"  # HH:MM, UTC
    keep_daily: int = Field(default=7, ge=1, le=90)
    # A copy of that day's backup is kept longer. keep_* = 0 stops making that kind.
    weekly_day: int = Field(default=7, ge=1, le=7)  # 1 = Monday ... 7 = Sunday
    keep_weekly: int = Field(default=4, ge=0, le=52)
    monthly_day: int = Field(default=1, ge=1, le=28)  # day of the month (28 max: exists every month)
    keep_monthly: int = Field(default=6, ge=0, le=36)


async def load_backup_settings(session: AsyncSession) -> BackupSettings:
    row = await session.get(SystemSetting, SETTINGS_KEY)
    return BackupSettings.model_validate(row.value if row else {})


async def save_backup_settings(session: AsyncSession, data: BackupSettings) -> BackupSettings:
    value = data.model_dump()
    stmt = insert(SystemSetting).values(key=SETTINGS_KEY, value=value)
    await session.execute(stmt.on_conflict_do_update(index_elements=["key"], set_={"value": value}))
    return data
