"""
Модуль для управления лимитом устройств пользователей.

Пишет users.limit_ip в БД и сразу hwidDeviceLimit в Remnawave.
Ошибка панели не откатывает запись в БД — возвращается warning.
"""
import logging
from typing import Tuple, Optional

logger = logging.getLogger(__name__)


async def update_user_device_limit(
    telegram_id: int,
    limit_ip: int,
    xui_client_uuid: Optional[str] = None,  # оставлен для обратной совместимости, не используется
    servers: Optional[list] = None,         # оставлен для обратной совместимости, не используется
) -> Tuple[bool, Optional[str]]:
    """
    Обновляет лимит устройств для пользователя в БД и в Remnawave.

    Args:
        telegram_id: Telegram ID пользователя
        limit_ip: Новый лимит устройств (0 = без лимита)

    Returns:
        Tuple[bool, Optional[str]]: (успех, сообщение об ошибке/предупреждение)
    """
    try:
        from web_admin.async_db import async_execute_db, async_query_db

        if limit_ip < 0:
            return False, "Лимит устройств не может быть отрицательным"

        # Текущее значение для записи в историю
        cur_row = await async_query_db(
            "SELECT limit_ip FROM users WHERE telegram_id = ?",
            (telegram_id,), one=True,
        )
        old_limit = int(dict(cur_row)['limit_ip']) if cur_row and dict(cur_row).get('limit_ip') is not None else 0

        await async_execute_db(
            "UPDATE users SET limit_ip = ? WHERE telegram_id = ?",
            (limit_ip, telegram_id),
        )

        # Запись в историю изменений (для аудита и отчётов)
        if old_limit != limit_ip:
            try:
                await async_execute_db(
                    "INSERT INTO device_limit_changes (telegram_id, old_limit, new_limit, source, payment_id, reason) "
                    "VALUES (?, ?, ?, 'admin', NULL, 'manual')",
                    (telegram_id, old_limit, limit_ip),
                )
            except Exception as audit_err:
                logger.warning(f"[LIMIT] Не удалось записать в device_limit_changes: {audit_err}")

        logger.info(
            f"[LIMIT] limit_ip пользователя {telegram_id} обновлён в БД: {old_limit} -> {limit_ip}"
        )

        warning = None
        try:
            from remnawave_manager import remnawave_manager_instance
            rw_ok = await remnawave_manager_instance.set_hwid_device_limit_for_telegram_id(
                telegram_id, limit_ip,
            )
            if not rw_ok:
                warning = "Лимит сохранён в БД, но не удалось обновить Remnawave"
                logger.warning(f"[LIMIT] {warning} user={telegram_id} limit={limit_ip}")
        except Exception as rw_err:
            warning = "Лимит сохранён в БД, но не удалось обновить Remnawave"
            logger.warning(f"[LIMIT] Remnawave sync user={telegram_id}: {rw_err}")

        return True, warning

    except Exception as e:
        logger.error(
            f"[LIMIT] Ошибка обновления лимита устройств для {telegram_id}: {e}",
            exc_info=True,
        )
        return False, str(e)
