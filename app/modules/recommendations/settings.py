"""For You recommendation shelf settings (admin-tunable, no redeploy)."""

from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.system.models import SystemSetting

SETTINGS_KEY = "recommendations:for_you"
MAX_DEFAULT_LIMIT = 48
# 10 = two full rows of the storefront grid (5 per row on desktop).
DEFAULTS: dict[str, Any] = {"enabled": True, "default_limit": 10}


class ForYouSettings(BaseModel):
    enabled: bool = True
    default_limit: int = Field(default=10, ge=1, le=MAX_DEFAULT_LIMIT)


class ForYouSettingsUpdate(BaseModel):
    enabled: bool | None = None
    default_limit: int | None = Field(default=None, ge=1, le=MAX_DEFAULT_LIMIT)


async def get_for_you_settings(session: AsyncSession) -> ForYouSettings:
    row = await session.get(SystemSetting, SETTINGS_KEY)
    return ForYouSettings.model_validate({**DEFAULTS, **(row.value if row else {})})


async def set_for_you_settings(session: AsyncSession, data: ForYouSettingsUpdate) -> ForYouSettings:
    row = await session.get(SystemSetting, SETTINGS_KEY)
    merged = {**(row.value if row else {}), **data.model_dump(exclude_unset=True, exclude_none=True)}
    effective = ForYouSettings.model_validate({**DEFAULTS, **merged})
    value = effective.model_dump()
    stmt = insert(SystemSetting).values(key=SETTINGS_KEY, value=value)
    await session.execute(stmt.on_conflict_do_update(index_elements=["key"], set_={"value": value}))
    return effective
