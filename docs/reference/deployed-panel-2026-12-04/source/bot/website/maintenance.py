"""Заглушка техработ на сайте — читает bot_maintenance_enabled из settings."""
from __future__ import annotations

from typing import Awaitable, Callable

_SETTING_ENABLED = 'bot_maintenance_enabled'
MAINTENANCE_MESSAGE = 'В данный момент идут технические работы. Попробуйте позже.'

GetSettingFn = Callable[[str, str], Awaitable[str]]


async def is_maintenance_enabled(get_setting: GetSettingFn) -> bool:
    raw = await get_setting(_SETTING_ENABLED, '0')
    return str(raw).strip().lower() in ('1', 'true', 'yes', 'on')


def is_maintenance_exempt_path(path: str) -> bool:
    return path.startswith('/static') or path.startswith('/internal/')
