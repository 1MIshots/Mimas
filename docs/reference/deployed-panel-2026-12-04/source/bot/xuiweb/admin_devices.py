"""Новое устройство клиента — сразу в Remnawave Admin (событие device_added).

С подключённой админкой устройства в ней — копия списка бота. Полный список она
забирает раз в проход своего синка (GET /api/admin/devices), а новое устройство
бот шлёт сразу: иначе накрутчик успевал бы завести на том же устройстве ещё
аккаунт, пока админка не знает о первом. Устройство сверх лимита бот не
записывает — и не шлёт. Админка не ответила — событие теряется без повторов:
устройство придёт со следующим проходом синка.

Слать или нет, решает админка — настройкой модуля, по умолчанию выключено. Её
слово приходит в ответе на заглушку (admin_gate.device_events), а заглушку бот
спрашивает до записи устройства — у нового устройства решение всегда свежее.
"""
from __future__ import annotations

import logging

from src import rwa_events

try:
    from xuiweb import admin_gate
except ImportError:
    import admin_gate  # type: ignore[no-redef]

_log = logging.getLogger('xuiweb.admin_devices')


async def _owner(uuid: str):
    """Клиент подписки: (telegram_id, remnawave_short_uuid, remnawave_user_id) или None."""
    try:
        from xuiweb.api.client_info_fetch import _get_ro_connection
    except ImportError:
        from api.client_info_fetch import _get_ro_connection  # type: ignore[no-redef]

    conn = await _get_ro_connection()
    if not conn:
        return None
    key = uuid.strip().lower()
    try:
        async with conn.execute(
            'SELECT telegram_id, remnawave_short_uuid, remnawave_user_id FROM users '
            'WHERE LOWER(xui_client_uuid) = ? OR LOWER(remnawave_short_uuid) = ? LIMIT 1',
            (key, key),
        ) as cur:
            return await cur.fetchone()
    finally:
        await conn.close()


async def notify_if_new(
    uuid: str, hwid: str, *, os: str, os_version: str, model: str, user_agent: str,
) -> None:
    """Устройство впервые пришло за этой подпиской — событие в админку.

    Звать до записи устройства в devices.db: после неё оно уже «знакомое».
    Ошибки не выпускаем — запись устройства из-за админки срываться не должна.
    """
    hwid = (hwid or '').strip()
    if not hwid or not uuid or not admin_gate.device_events():
        return
    try:
        from devices.database import get_db_connection

        async with get_db_connection(read_only=True) as db:
            async with db.execute(
                'SELECT 1 FROM REDACTED_CONFIG_VALUE_access WHERE uuid = ? AND hwid = ? LIMIT 1', (uuid, hwid),
            ) as cur:
                if await cur.fetchone():
                    return
        owner = await _owner(uuid)
    except Exception as e:
        _log.warning('[admin-devices] устройство %s не проверено: %s', uuid, e)
        return
    if not owner or owner[0] is None:
        return
    telegram_id, short_uuid, panel_id = owner
    rwa_events.send(
        'device_added', telegram_id,
        uuid=uuid.strip().lower(), hwid=hwid,
        os=os or None, os_version=os_version or None, model=model or None, user_agent=user_agent or None,
        short_uuid=str(short_uuid or '').strip().lower() or None,
        remnawave_user_id=int(panel_id) if panel_id is not None else None,
    )
