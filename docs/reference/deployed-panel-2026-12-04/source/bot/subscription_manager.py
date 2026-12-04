import asyncio
import random
import re
import string
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from loguru import logger

from app_config import app_conf
import db_helpers
from remnawave_manager import remnawave_manager_instance


class RemnawaveUserNotFound(Exception):
    """Пользователь есть в БД, но отсутствует в Remnawave (без пересоздания)."""


# Блокировки на уровне пользователя для предотвращения race condition при создании/продлении подписки
_user_locks: Dict[int, asyncio.Lock] = {}
_user_locks_lock = asyncio.Lock()
_user_locks_last_used: Dict[int, float] = {}
_MAX_LOCKS_CACHE_SIZE = 10000


def _gen_partner_code(telegram_id: int) -> str:
    postfix = ''.join(random.choice(string.ascii_lowercase) for _ in range(5))
    return f"{telegram_id}{postfix}"


async def _ensure_partner_code(user_id: int) -> None:
    """Генерирует и сохраняет partner_ref_code если у пользователя его ещё нет."""
    try:
        async with db_helpers.get_db_connection_safe() as db:
            row = await (await db.execute(
                "SELECT partner_ref_code FROM users WHERE telegram_id = ?", (user_id,)
            )).fetchone()
            if row and row[0]:
                return
            for _ in range(10):
                code = _gen_partner_code(user_id)
                existing = await (await db.execute(
                    "SELECT 1 FROM users WHERE partner_ref_code = ?", (code,)
                )).fetchone()
                if not existing:
                    await db.execute(
                        "UPDATE users SET partner_ref_code = ? WHERE telegram_id = ?", (code, user_id)
                    )
                    await db.commit()
                    logger.info(f"[PARTNER] Партнёрский код '{code}' создан для {user_id}")
                    return
    except Exception as e:
        logger.error(f"[PARTNER] Ошибка генерации кода для {user_id}: {e}")


async def _get_user_lock(user_id: int) -> asyncio.Lock:
    import time
    current_time = time.time()

    async with _user_locks_lock:
        if len(_user_locks) > _MAX_LOCKS_CACHE_SIZE:
            cutoff_time = current_time - 3600
            to_remove = [
                uid for uid, last_used in _user_locks_last_used.items()
                if last_used < cutoff_time and not _user_locks[uid].locked()
            ]
            for uid in to_remove:
                _user_locks.pop(uid, None)
                _user_locks_last_used.pop(uid, None)
            if to_remove:
                logger.debug(f"[LOCKS] Очищено {len(to_remove)} неиспользуемых блокировок")

        if user_id not in _user_locks:
            _user_locks[user_id] = asyncio.Lock()
        _user_locks_last_used[user_id] = current_time
        return _user_locks[user_id]


def _is_remnawave_configured() -> bool:
    return bool(
        app_conf.get('remnawave_enabled', False)
        and app_conf.get('remnawave_base_url')
        and app_conf.get('remnawave_api_token')
    )


def _default_traffic_limit_gb() -> int:
    raw = app_conf.get('remnawave_default_traffic_limit_gb', 0)
    try:
        return int(raw) if raw else 0
    except (ValueError, TypeError):
        return 0


def _traffic_limit_gb_for_create(traffic_gb_to_add: Optional[int]) -> int:
    """Лимит при создании/восстановлении: None → настройка, 0 → безлимит, >0 → из тарифа."""
    if traffic_gb_to_add is None:
        return _default_traffic_limit_gb()
    try:
        return max(0, int(traffic_gb_to_add))
    except (TypeError, ValueError):
        return _default_traffic_limit_gb()


def _internal_squad_uuid_for_grant(is_trial: bool) -> str:
    """Сквад при создании пользователя: триал — trial UUID, иначе default (продление)."""
    if is_trial:
        trial = (app_conf.get('remnawave_trial_internal_squad_uuid') or '').strip()
        if trial:
            return trial
    return (app_conf.get('remnawave_default_internal_squad_uuid') or '').strip()


def _normalize_expiry(dt: Optional[datetime]) -> Optional[datetime]:
    if not dt:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _extract_remnawave_user_id(user_data: Optional[Dict[str, Any]]) -> Optional[int]:
    """Numeric id из ответа Remnawave API (панель назначает, бот не генерирует)."""
    if not user_data:
        return None
    raw = user_data.get("remnawave_user_id")
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def remnawave_admin_ref(user_data: Optional[Dict[str, Any]]) -> str | int | None:
    """Ref для Remnawave admin API: numeric id предпочтительнее vless uuid."""
    if not user_data:
        return None
    rw_id = _extract_remnawave_user_id(user_data)
    if rw_id is not None:
        return rw_id
    uuid_val = str(user_data.get("xui_client_uuid") or "").strip()
    return uuid_val or None


def _prepare_uuid_and_identity(user_id: int, user_db_data) -> tuple[str, str, str]:
    """Возвращает (uuid, email, remnawave_username)."""
    generated_uuid = None
    if user_db_data:
        if user_db_data.get('remnawave_short_uuid'):
            generated_uuid = str(user_db_data['remnawave_short_uuid']).strip().lower()
        elif user_db_data.get('xui_client_uuid'):
            generated_uuid = str(user_db_data['xui_client_uuid']).strip().lower()

    if not generated_uuid:
        generated_uuid = str(uuid.uuid4()).lower()
        logger.info(f"[GRANT] Сгенерирован новый UUID для {user_id}: {generated_uuid}")

    if user_db_data and user_db_data.get('xui_client_email'):
        xui_client_email = user_db_data['xui_client_email']
    else:
        random_suffix = ''.join(random.choices('abcdef0123456789', k=6))
        email_domain = app_conf.get('email_domain', 'vpn.bot')
        xui_client_email = f"tg{user_id}_{random_suffix}@{email_domain}"

    remnawave_username = f"tg{user_id}"
    if xui_client_email and '@' in xui_client_email:
        email_username = xui_client_email.split('@')[0]
        if re.compile(r'^[a-zA-Z0-9_-]+$').match(email_username):
            remnawave_username = email_username

    return generated_uuid, xui_client_email, remnawave_username


async def _renew_remnawave_subscription(
    user_id: int,
    user_data,
    days_to_add: int,
    is_trial: bool,
    limit_ip: int,
    reset_traffic_on_renewal: bool,
    traffic_gb_to_add: Optional[int],
    current_expiry_from_db: Optional[datetime],
    *,
    fetch_sub_link: bool = True,
    recreate_if_missing: bool = True,
    apply_default_squad: Optional[bool] = None,
    target_expiry: Optional[datetime] = None,
    tag: Optional[str] = None,
) -> Optional[Dict]:
    remnawave_ref = remnawave_admin_ref(user_data)
    if not remnawave_ref:
        logger.error(f"[GRANT] Нет remnawave_user_id / xui_client_uuid для {user_id}")
        return None
    logger.info(f"Продление подписки Remnawave для {user_id} на {days_to_add} дней.")

    auto_traffic_renewal_enabled = app_conf.get('remnawave_auto_traffic_renewal_enabled', '1') == '1'
    default_traffic_limit_gb = _default_traffic_limit_gb()

    traffic_to_add_gb = None
    traffic_limit_gb = None
    if traffic_gb_to_add is None:
        pass
    elif int(traffic_gb_to_add) == 0:
        traffic_limit_gb = 0
        logger.info(f"[GRANT] Тариф 0 GB — безлимит при продлении для {user_id}")
    else:
        traffic_to_add_gb = int(traffic_gb_to_add)
        logger.info(f"[GRANT] Будет добавлено {traffic_to_add_gb} GB при продлении подписки для {user_id}")

    if apply_default_squad is None:
        apply_default_squad = not is_trial and reset_traffic_on_renewal
    updated_user_data = None
    try:
        updated_user_data = await remnawave_manager_instance.update_user_subscription(
            user_uuid=remnawave_ref,
            days_to_add=days_to_add,
            traffic_limit_gb=traffic_limit_gb,
            traffic_to_add_gb=traffic_to_add_gb,
            current_expiry=current_expiry_from_db,
            apply_default_squad=apply_default_squad,
            hwid_device_limit=limit_ip,
            target_expiry=target_expiry,
            tag=tag,
        )
    except Exception as e:
        logger.warning(f"[GRANT] Не удалось обновить подписку Remnawave для {user_id}: {e}")

    if not updated_user_data:
        if not recreate_if_missing:
            logger.warning(
                f"[GRANT] Пользователь {user_id} не найден в Remnawave (ref {remnawave_ref}), пропуск"
            )
            raise RemnawaveUserNotFound(user_id)
        logger.info(f"[GRANT] Пользователь {user_id} не найден в Remnawave, создаём заново с UUID {remnawave_ref}")
        if not _is_remnawave_configured():
            logger.error(f"[GRANT] Remnawave не настроен, невозможно восстановить пользователя {user_id}")
            return None
        try:
            traffic_limit_gb = _traffic_limit_gb_for_create(traffic_gb_to_add)

            internal_squad_uuid = _internal_squad_uuid_for_grant(is_trial)
            if user_data.get('remnawave_username'):
                remnawave_username = user_data['remnawave_username']
            else:
                remnawave_username = f"tg{user_id}"

            now_utc = datetime.now(timezone.utc)
            if current_expiry_from_db and current_expiry_from_db > now_utc:
                base_expiry_time = current_expiry_from_db
            else:
                base_expiry_time = now_utc
            create_days = days_to_add
            if target_expiry is not None:
                if target_expiry.tzinfo is None:
                    base_expiry_time = target_expiry.replace(tzinfo=timezone.utc)
                else:
                    base_expiry_time = target_expiry.astimezone(timezone.utc)
                create_days = 0

            updated_user_data = await remnawave_manager_instance.create_user(
                telegram_id=user_id,
                username=remnawave_username,
                days_valid=create_days,
                total_gb=traffic_limit_gb,
                description=f"Telegram ID: {user_id}",
                internal_squad_uuid=internal_squad_uuid,
                short_uuid=user_data.get('remnawave_short_uuid') or user_data['xui_client_uuid'],
                user_uuid=user_data['xui_client_uuid'],
                base_expiry=base_expiry_time,
                hwid_device_limit=limit_ip,
                tag=tag,
            )
            if not updated_user_data or not updated_user_data.get("uuid"):
                logger.error(f"[GRANT] Не удалось восстановить пользователя {user_id} в Remnawave")
                return None
            logger.success(f"[GRANT] Пользователь {user_id} восстановлен в Remnawave")
        except Exception as create_error:
            logger.error(f"[GRANT] Ошибка восстановления пользователя {user_id} в Remnawave: {create_error}")
            return None

    if (
        updated_user_data
        and auto_traffic_renewal_enabled
        and default_traffic_limit_gb > 0
        and reset_traffic_on_renewal
        and traffic_gb_to_add is None
    ):
        try:
            await remnawave_manager_instance.reset_user_traffic(remnawave_ref)
        except Exception as e:
            logger.error(f"[GRANT] Ошибка сброса трафика для {user_id}: {e}")

    remnawave_expiry_date = datetime.fromtimestamp(
        updated_user_data["expiry_timestamp_ms"] / 1000, tz=timezone.utc
    )
    remnawave_uuid = str(
        updated_user_data.get("uuid") or user_data.get("xui_client_uuid") or ""
    ).lower()

    if user_data.get('xui_client_email'):
        email_to_save = user_data['xui_client_email']
    else:
        email_to_save = f"tg{user_id}_{''.join(random.choices('abcdef0123456789', k=6))}@{app_conf.get('email_domain', 'vpn.bot')}"

    remnawave_username = (
        user_data['remnawave_username']
        if user_data.get('remnawave_username')
        else updated_user_data["username"]
    )
    has_existing_uuid = bool(user_data.get('xui_client_uuid'))
    remnawave_short_uuid_to_save = (
        str(user_data['xui_client_uuid']).lower()
        if has_existing_uuid
        else updated_user_data.get("short_uuid")
    )

    await db_helpers.update_user_subscription_remnawave(
        telegram_id=user_id,
        remnawave_user_uuid=remnawave_uuid,
        remnawave_username=remnawave_username,
        remnawave_short_uuid=remnawave_short_uuid_to_save,
        subscription_end_date=remnawave_expiry_date,
        is_trial=is_trial,
        preserve_xui_uuid=has_existing_uuid,
        limit_ip=limit_ip,
        remnawave_user_id=_extract_remnawave_user_id(updated_user_data),
    )

    async with db_helpers.get_db_connection_safe() as db:
        await db.execute(
            "UPDATE users SET xui_client_email = ? WHERE telegram_id = ?",
            (email_to_save, user_id),
        )
        await db.commit()

    remnawave_sub_link = None
    if fetch_sub_link:
        remnawave_sub_link = await remnawave_manager_instance.get_subscription_link(
            updated_user_data["short_uuid"]
        )
    await _ensure_partner_code(user_id)
    await db_helpers.ensure_node_password(user_id)

    return {
        "expiry_date": remnawave_expiry_date,
        "sub_link": remnawave_sub_link,
        "remnawave_user_uuid": remnawave_uuid,
        "remnawave_short_uuid": remnawave_short_uuid_to_save,
        "provider": "remnawave",
    }


async def _create_remnawave_subscription(
    user_id: int,
    user_db_data,
    days_to_add: int,
    is_trial: bool,
    limit_ip: int,
    traffic_gb_to_add: Optional[int],
    tag: Optional[str] = None,
) -> Optional[Dict]:
    if not _is_remnawave_configured():
        logger.error(f"[GRANT] Remnawave не настроен, невозможно создать подписку для {user_id}")
        return None

    generated_uuid, xui_client_email, remnawave_username = _prepare_uuid_and_identity(user_id, user_db_data)
    base_expiry_time = datetime.now(timezone.utc)

    traffic_limit_gb = _traffic_limit_gb_for_create(traffic_gb_to_add)

    internal_squad_uuid = _internal_squad_uuid_for_grant(is_trial)
    logger.info(
        f"[GRANT] Создание пользователя Remnawave для {user_id}, UUID={generated_uuid}, "
        f"is_trial={is_trial}, squad={internal_squad_uuid or '(empty)'}"
    )

    remnawave_user_data = await remnawave_manager_instance.create_user(
        telegram_id=user_id,
        username=remnawave_username,
        days_valid=days_to_add,
        total_gb=traffic_limit_gb,
        description=f"Telegram ID: {user_id}",
        internal_squad_uuid=internal_squad_uuid,
        short_uuid=generated_uuid,
        user_uuid=generated_uuid,
        base_expiry=base_expiry_time,
        hwid_device_limit=limit_ip,
        tag=tag,
    )

    if not remnawave_user_data or not remnawave_user_data.get("uuid"):
        logger.error(f"[GRANT] Не удалось создать пользователя Remnawave для {user_id}")
        return None

    remnawave_expiry_date_dt = datetime.fromtimestamp(
        remnawave_user_data["expiry_timestamp_ms"] / 1000, tz=timezone.utc
    )

    await db_helpers.update_user_subscription(
        telegram_id=user_id,
        xui_client_uuid=generated_uuid,
        xui_client_email=xui_client_email,
        subscription_end_date=remnawave_expiry_date_dt,
        server_id=0,
        is_trial=is_trial,
        limit_ip=limit_ip,
    )
    await db_helpers.update_user_subscription_remnawave(
        telegram_id=user_id,
        remnawave_user_uuid=generated_uuid,
        remnawave_username=remnawave_username,
        remnawave_short_uuid=generated_uuid,
        subscription_end_date=remnawave_expiry_date_dt,
        is_trial=is_trial,
        preserve_xui_uuid=False,
        limit_ip=limit_ip,
        remnawave_user_id=_extract_remnawave_user_id(remnawave_user_data),
    )

    remnawave_sub_link = await remnawave_manager_instance.get_subscription_link(generated_uuid)
    await _ensure_partner_code(user_id)
    await db_helpers.ensure_node_password(user_id)
    logger.success(f"[GRANT] Подписка Remnawave создана для {user_id}")

    return {
        "expiry_date": remnawave_expiry_date_dt,
        "sub_link": remnawave_sub_link,
        "remnawave_user_uuid": remnawave_user_data["uuid"],
        "remnawave_short_uuid": generated_uuid,
        "provider": "remnawave",
    }


async def grant_subscription(
    user_id: int,
    days_to_add: int,
    is_trial: bool = False,
    limit_ip: int = 0,
    reset_traffic_on_renewal: bool = True,
    traffic_gb_to_add: Optional[int] = None,
    *,
    fetch_sub_link: bool = True,
    recreate_if_missing: bool = True,
    apply_default_squad: Optional[bool] = None,
    target_expiry: Optional[datetime] = None,
) -> Optional[Dict]:
    user_lock = await _get_user_lock(user_id)

    async with user_lock:
        user_db_data = await db_helpers.get_user(user_id)
        if user_db_data and user_db_data['is_blocked']:
            logger.warning(f"Попытка выдать подписку заблокированному пользователю {user_id}")
            return None

        user_data = await db_helpers.get_last_subscription(user_id)
        current_expiry_from_db = _normalize_expiry(
            user_data.get('REDACTED_CONFIG_VALUE_end_date') if user_data else None
        )
        # TRIAL / PAID в панели (src/panel_tags.py); None — оставить текущий тег
        from src.panel_tags import tag_for_grant
        tag = await tag_for_grant(user_id, is_trial)

        if user_data and user_data.get('xui_client_uuid'):
            result = await _renew_remnawave_subscription(
                user_id=user_id,
                user_data=user_data,
                days_to_add=days_to_add,
                is_trial=is_trial,
                limit_ip=limit_ip,
                reset_traffic_on_renewal=reset_traffic_on_renewal,
                traffic_gb_to_add=traffic_gb_to_add,
                current_expiry_from_db=current_expiry_from_db,
                fetch_sub_link=fetch_sub_link,
                recreate_if_missing=recreate_if_missing,
                apply_default_squad=apply_default_squad,
                target_expiry=target_expiry,
                tag=tag,
            )
        else:
            logger.info(f"Создание новой подписки Remnawave для {user_id} на {days_to_add} дней.")
            result = await _create_remnawave_subscription(
                user_id=user_id,
                user_db_data=user_db_data,
                days_to_add=days_to_add,
                is_trial=is_trial,
                limit_ip=limit_ip,
                traffic_gb_to_add=traffic_gb_to_add,
                tag=tag,
            )

        if result and (not is_trial) and days_to_add > 0:
            try:
                from src.return_discount import close_on_successful_return
                await close_on_successful_return(user_id)
            except Exception as e:
                logger.warning(f"return_discount close after grant {user_id}: {e}")
        return result


async def get_remnawave_subscription_config(user_id: int) -> Optional[Dict[str, Any]]:
    """Получает конфигурацию подписки Remnawave для пользователя."""
    user_data = await db_helpers.get_user(user_id)
    remnawave_ref = remnawave_admin_ref(user_data)
    if not remnawave_ref:
        return None

    await remnawave_manager_instance._ensure_initialized()

    try:
        user_model = await remnawave_manager_instance._get_user_model(remnawave_ref)
        if not user_model:
            short_uuid = user_data.get('remnawave_short_uuid')
            if not short_uuid:
                return None
            return await remnawave_manager_instance.get_raw_subscription(short_uuid)
        return await remnawave_manager_instance.get_raw_subscription(user_model.short_uuid)
    except Exception as e:
        logger.error(f"Ошибка получения подписки Remnawave для {user_id}: {e}")
        return None
