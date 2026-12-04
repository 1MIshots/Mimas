"""Единая логика удаления клиента из Remnawave и локальной БД."""
from __future__ import annotations

from typing import Any, Dict, Optional

from loguru import logger

import db_helpers
from app_config import app_conf


def _device_uuids(*values: Any) -> list[str]:
    uuids: list[str] = []
    seen: set[str] = set()
    for raw in values:
        uid = str(raw or '').strip()
        if not uid:
            continue
        key = uid.lower()
        if key in seen:
            continue
        seen.add(key)
        uuids.append(uid)
    return uuids


async def purge_devices_by_client_uuid(
    uuid: Any,
    *,
    telegram_id: Optional[int] = None,
    also_uuids: Optional[list] = None,
) -> int:
    """Стирает устройства и корзину в devices.db по uuid подписки.

    also_uuids — второй идентификатор той же подписки (remnawave_short_uuid),
    если устройства писались не по xui_client_uuid.
    Ошибка devices.db не должна ломать удаление клиента.
    """
    uuids = _device_uuids(uuid, *(also_uuids or []))
    if not uuids:
        return 0
    deleted = 0
    try:
        from devices.database import delete_subscription_access_by_uuid

        for uid in uuids:
            deleted += await delete_subscription_access_by_uuid(uid)
        return deleted
    except Exception as e:
        logger.warning(
            f"Не удалось удалить устройства uuids={uuids} user={telegram_id}: {e}"
        )
        return deleted


async def purge_user_record(telegram_id: int, user: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """
    Удаляет пользователя из Remnawave (если есть UUID) и из SQLite со всеми связями.

    Returns:
        remnawave_deleted: True если удалён из Remnawave, False при ошибке, None если UUID не было
        remnawave_error: текст ошибки Remnawave или None
        failed_servers: список ошибок (legacy-поле для UI)
    """
    from web_admin.async_db import async_execute_db, async_query_db

    if user is None:
        row = await async_query_db(
            "SELECT *, COALESCE(REDACTED_CONFIG_VALUE_mode, 'multi') AS REDACTED_CONFIG_VALUE_mode "
            "FROM users WHERE telegram_id = ?",
            (telegram_id,),
            one=True,
        )
        if not row:
            return {
                'found': False,
                'remnawave_deleted': None,
                'remnawave_error': None,
                'failed_servers': [],
            }
        user = dict(row)

    failed_servers: list[str] = []
    remnawave_deleted: Optional[bool] = None
    remnawave_error: Optional[str] = None

    if user.get('xui_client_uuid'):
        try:
            await app_conf.load_settings()
            from remnawave_manager import remnawave_manager_instance

            await remnawave_manager_instance.delete_user(user['xui_client_uuid'])
            logger.info(f"[ADMIN] Пользователь {telegram_id} удалён из Remnawave")
            remnawave_deleted = True
        except Exception as e:
            remnawave_error = str(e)
            failed_servers.append(remnawave_error)
            logger.warning(f"[ADMIN] Ошибка удаления из Remnawave {telegram_id}: {e}")
            remnawave_deleted = False

    await purge_devices_by_client_uuid(
        user.get('xui_client_uuid'),
        telegram_id=telegram_id,
        also_uuids=[user.get('remnawave_short_uuid')],
    )

    try:
        await async_execute_db("UPDATE payments SET telegram_id = NULL WHERE telegram_id = ?", (telegram_id,))
    except Exception as e:
        logger.warning(f"Не удалось отвязать платежи пользователя {telegram_id}: {e}")
    try:
        await async_execute_db(
            "UPDATE promo_codes SET activated_by_telegram_id = NULL WHERE activated_by_telegram_id = ?",
            (telegram_id,),
        )
    except Exception as e:
        logger.warning(f"Не удалось отвязать промокоды пользователя {telegram_id}: {e}")
    try:
        await async_execute_db("DELETE FROM client_recreation_errors WHERE telegram_id = ?", (telegram_id,))
    except Exception as e:
        logger.warning(f"Не удалось удалить ошибки восстановления пользователя {telegram_id}: {e}")
    try:
        await async_execute_db("DELETE FROM promo_redemptions WHERE telegram_id = ?", (telegram_id,))
    except Exception as e:
        logger.warning(f"Не удалось удалить активации промокодов пользователя {telegram_id}: {e}")
    try:
        await async_execute_db("DELETE FROM user_enabled_servers WHERE telegram_id = ?", (telegram_id,))
    except Exception as e:
        logger.warning(f"Не удалось удалить настройки серверов пользователя {telegram_id}: {e}")
    try:
        await async_execute_db(
            "DELETE FROM partner_accruals WHERE partner_id = ? OR payer_id = ?",
            (telegram_id, telegram_id),
        )
    except Exception as e:
        logger.warning(f"Не удалось удалить партнёрские начисления пользователя {telegram_id}: {e}")
    try:
        await db_helpers.delete_referral_bonuses_for_user(telegram_id)
    except Exception as e:
        logger.warning(f"Не удалось удалить реферальные бонусы пользователя {telegram_id}: {e}")
    try:
        await async_execute_db("DELETE FROM return_discounts WHERE telegram_id = ?", (telegram_id,))
    except Exception as e:
        logger.warning(f"Не удалось удалить скидку возвращения пользователя {telegram_id}: {e}")
    try:
        await async_execute_db("DELETE FROM user_text_keys WHERE telegram_id = ?", (telegram_id,))
    except Exception as e:
        logger.warning(f"Не удалось удалить текстовые ключи пользователя {telegram_id}: {e}")
    try:
        await async_execute_db("UPDATE users SET invited_by = NULL WHERE invited_by = ?", (telegram_id,))
    except Exception as e:
        logger.warning(f"Не удалось обнулить приглашения пользователя {telegram_id}: {e}")

    await async_execute_db("DELETE FROM users WHERE telegram_id = ?", (telegram_id,))

    return {
        'found': True,
        'remnawave_deleted': remnawave_deleted,
        'remnawave_error': remnawave_error,
        'failed_servers': failed_servers,
    }
