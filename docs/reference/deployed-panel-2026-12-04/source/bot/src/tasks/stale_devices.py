"""Удаление устройств из devices.db без обновления дольше N дней (по access_time)."""

from __future__ import annotations

import asyncio
import os
from datetime import datetime, timedelta, timezone

from loguru import logger

from devices.database import get_db_connection

STALE_DEVICE_DAYS = int(os.getenv('STALE_DEVICE_DAYS', '14'))
CHECK_INTERVAL_SECONDS = int(os.getenv('STALE_DEVICE_CHECK_INTERVAL', str(24 * 3600)))


async def cleanup_stale_devices(
    stale_days: int = STALE_DEVICE_DAYS,
) -> int:
    """Удаляет строки REDACTED_CONFIG_VALUE_access, где последний запрос (access_time) старше stale_days.

    created_at не используется — только access_time (обновляется при каждом обращении).
    Возвращает число удалённых записей.
    """
    days = max(1, int(stale_days))
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    # access_time в БД чаще naive ISO (utcnow().isoformat() из xuiweb)
    cutoff_iso = cutoff.replace(tzinfo=None).isoformat(timespec='seconds')

    async with get_db_connection(read_only=False) as db:
        cursor = await db.execute(
            """
            DELETE FROM REDACTED_CONFIG_VALUE_access
            WHERE COALESCE(TRIM(access_time), '') = ''
               OR datetime(access_time) < datetime(?)
            """,
            (cutoff_iso,),
        )
        deleted = int(cursor.rowcount or 0)
        if deleted:
            await db.commit()

    return deleted


async def stale_devices_loop(
    stale_days: int = STALE_DEVICE_DAYS,
    interval_seconds: int = CHECK_INTERVAL_SECONDS,
) -> None:
    while True:
        try:
            deleted = await cleanup_stale_devices(stale_days=stale_days)
            if deleted:
                logger.info(
                    f"[STALE_DEVICES] Удалено {deleted} устройств/запросов "
                    f"без обновления более {stale_days} дн. (по access_time)"
                )
        except Exception as e:
            logger.error(f"[STALE_DEVICES] Ошибка очистки: {e}", exc_info=True)

        await asyncio.sleep(max(60, int(interval_seconds)))


def start_stale_devices_task() -> None:
    """Запускает фоновую задачу. Вызывать после старта event loop."""
    asyncio.create_task(stale_devices_loop())
