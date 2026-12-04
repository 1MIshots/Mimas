import httpx
import asyncio
import logging
import os
import math
import random
import secrets
import time
import unicodedata
from datetime import datetime, timedelta, timezone 
import uuid as py_uuid
import json
import html
import re
from typing import Optional, Dict
from types import SimpleNamespace
import pytz

# Импортируем необходимые модули aiogram для работы с Telegram Bot API
from aiogram import Bot, Dispatcher, F
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, CopyTextButton, WebAppInfo, MenuButtonWebApp, MenuButtonDefault, MenuButtonCommands, BotCommand, ErrorEvent
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.filters import CommandStart, StateFilter, ExceptionTypeFilter
from aiogram import BaseMiddleware
from aiogram.types import TelegramObject
from typing import Callable, Dict, Any, Awaitable
import hashlib
from aiohttp import web
from aiogram.enums import ParseMode
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.utils.markdown import hcode
from aiogram.exceptions import TelegramForbiddenError, TelegramNotFound, TelegramAPIError, TelegramBadRequest
from aiogram.types import LabeledPrice, PreCheckoutQuery

# Импортируем YooKassa для работы с платежами
from yookassa import Configuration as YKConfig
from yookassa.domain.request.payment_request_builder import PaymentRequestBuilder

# Импортируем YooMoney для работы с платежами
# Импортируем внутренние модули проекта
from app_config import app_conf # Менеджер настроек
from config import DATABASE_NAME, REMNAWAVE_DB_PATH
from button_helpers import btn, page_nav_row  # Стилизованные inline-кнопки (text/style/icon из БД)
import keyboards # Клавиатуры для Telegram
import db_helpers # Работа с базой данных
from remnawave_manager import remnawave_manager_instance # Работа с Remnawave
from subscription_manager import grant_subscription, remnawave_admin_ref
from tg_sender import get_bot_token
from src.telegram_bot_factory import make_aiogram_bot, normalize_telegram_proxy_url
from src.subscription_handlers import register_subscription_handlers, show_trial_progress, show_trial_progress_edit
from src.device_upgrade_handlers import register_device_upgrade_handlers
from src.maintenance.register import register_maintenance
from src.channel_subscription import ChannelSubscriptionChecker, get_channel_checker
from src.notifications import start_notification_tasks
from src.tasks import (
    start_expired_traffic_reset_task,
    start_stale_payments_task,
    start_yookassa_recheck_task,
)
from src.pay.wata import create_wata_payment_link, wata_link_extra
from src.texts import (
    TXT_USER_DELETED,
    TXT_BLOCKED,
    TXT_SUPPORT_FALLBACK,
    TXT_DEVICES_MANAGE_REQUIRES_PAYMENT,
    TXT_PAYMENT_GRANT_FAILED,
    TXT_PAYMENT_TRAFFIC_GRANT_FAILED,
    txt_payment_renewal,
    txt_subscription_time_header,
    txt_admin_manual_payment_notify,
    txt_yoomoney_check,
    txt_traffic_renewal_select,
    txt_traffic_renewal_confirm,
    txt_traffic_renewal_payment,
    txt_manual_traffic_renewal,
    txt_partner_program,
    txt_withdraw_request,
    setting_text,
    DEFAULT_TEXT_WEBSITE_CABINET_NO_EMAIL,
    DEFAULT_TEXT_WEBSITE_CABINET_ACTIVE,
    DEFAULT_TEXT_WEBSITE_CABINET_EXPIRED,
    DEFAULT_TEXT_ADD_DEVICE,
    txt_add_device,
    txt_my_devices_list,
    txt_my_devices_empty,
    txt_my_device_manage,
    txt_my_device_rename,
    txt_my_trash_moved,
    txt_my_trash_empty,
    txt_my_trash_list,
    txt_my_trash_device,
    txt_my_trash_clear_ask,
    txt_my_trash_restored,
    txt_my_trash_cleared,
)
from src.core.utils import (
    format_msk_date,
    format_msk_date_day,
    format_traffic_inline,
    format_traffic_section,
    get_default_limit_gb,
)
from src.text_setting_vars import DEFAULT_TEXT_TRIAL_SUBSCRIPTION
from loguru import logger
import aiosqlite
import sys
import os
import hashlib

# Отключаем SSL-предупреждения
import urllib3
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# --- Патч для edit_text -------------------------------------------------
_MEDIA_CONTENT_TYPES = {
    'photo', 'video', 'animation', 'document',
    'audio', 'voice', 'video_note', 'sticker',
}

# (chat_id, message_id) → новое Message-«преемник», на которое теперь
# проксируются все edit_text(...). Нужно потому, что хэндлеры держат
# ссылку на ИСХОДНОЕ query.message и продолжают делать .edit_text(...)
# на нём. Без проксирования каждое такое редактирование плодило бы
# новые сообщения вместо обновления уже отправленного.
_MSG_REPLACEMENTS: dict[tuple[int, int], 'Message'] = {}
_MSG_REPLACEMENTS_MAX = 2048


def _remember_replacement(old_msg, new_msg) -> None:
    try:
        key = (old_msg.chat.id, old_msg.message_id)
    except Exception:
        return
    if new_msg is None:
        return
    if len(_MSG_REPLACEMENTS) >= _MSG_REPLACEMENTS_MAX:
        for k in list(_MSG_REPLACEMENTS.keys())[: _MSG_REPLACEMENTS_MAX // 2]:
            _MSG_REPLACEMENTS.pop(k, None)
    _MSG_REPLACEMENTS[key] = new_msg


def _resolve_replacement(msg):
    seen: set[tuple[int, int]] = set()
    cur = msg
    while True:
        try:
            key = (cur.chat.id, cur.message_id)
        except Exception:
            return cur
        if key in seen:
            return cur
        seen.add(key)
        nxt = _MSG_REPLACEMENTS.get(key)
        if nxt is None:
            return cur
        cur = nxt


if not getattr(Message, '_xsstore_smart_edit_patched', False):
    _orig_edit_text = Message.edit_text

    async def _smart_edit_text(self, text, **kwargs):
        target = _resolve_replacement(self)
        ctype = (getattr(target, 'content_type', '') or '').lower()
        is_media = ctype in _MEDIA_CONTENT_TYPES
        if is_media:
            try:
                await target.delete()
            except Exception:
                pass
            new_msg = await target.answer(text, **kwargs)
            _remember_replacement(target, new_msg)
            if target is not self:
                _remember_replacement(self, new_msg)
            return new_msg
        try:
            return await _orig_edit_text(target, text, **kwargs)
        except TelegramBadRequest as e:
            msg = str(e).lower()
            if 'message is not modified' in msg:
                return None
            if (
                "message can't be edited" in msg
                or 'message to edit not found' in msg
                or 'message_id_invalid' in msg
            ):
                try:
                    await target.delete()
                except Exception:
                    pass
                new_msg = await target.answer(text, **kwargs)
                _remember_replacement(target, new_msg)
                if target is not self:
                    _remember_replacement(self, new_msg)
                return new_msg
            raise

    Message.edit_text = _smart_edit_text
    Message._xsstore_smart_edit_patched = True

# --- Логирование в файл ---
LOGS_DIR = os.path.join(os.path.dirname(__file__), 'logs')
os.makedirs(LOGS_DIR, exist_ok=True)
logger.remove()
logger.add(sys.stdout, level="INFO")
logger.add(os.path.join(LOGS_DIR, "bot.log"), rotation="20 MB", retention="10 days", encoding="utf-8", level="INFO")

# --- Инициализация бота и диспетчера ---
bot_token = os.getenv("REDACTED_CONFIG_VALUE", get_bot_token())
_bootstrap_proxy = normalize_telegram_proxy_url(os.getenv('TELEGRAM_PROXY_URL'))
bot = make_aiogram_bot(bot_token, _bootstrap_proxy)
bot._tg_identity = (bot_token, _bootstrap_proxy)
storage = MemoryStorage()
dp = Dispatcher(storage=storage, bot=bot)


async def apply_bot_session_from_settings(dispatcher: Dispatcher) -> None:
    """Пересоздаёт Bot при смене токена или telegram_proxy_url (после load_settings)."""
    global bot
    new_token = os.getenv('REDACTED_CONFIG_VALUE', app_conf.get('bot_token', ''))
    if not new_token:
        return
    proxy_url = normalize_telegram_proxy_url(app_conf.get('telegram_proxy_url')) or normalize_telegram_proxy_url(
        os.getenv('TELEGRAM_PROXY_URL')
    )
    identity = (new_token, proxy_url)
    if getattr(bot, '_tg_identity', None) == identity:
        return
    try:
        await bot.session.close()
    except Exception:
        pass
    bot_instance = make_aiogram_bot(new_token, proxy_url)
    bot_instance._tg_identity = identity
    dispatcher.bot = bot_instance
    bot = bot_instance

# --- Блокировки для предотвращения race condition при выдаче триала ---
# Словарь блокировок для каждого пользователя: {user_id: asyncio.Lock}
_trial_grant_locks: Dict[int, asyncio.Lock] = {}

# --- Middleware для проверки существования пользователя в БД ---
class UserExistsMiddleware(BaseMiddleware):
    """Middleware для проверки существования пользователя в БД перед обработкой callback queries"""
    
    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any]
    ) -> Any:
        # Проверяем только callback queries
        if isinstance(event, CallbackQuery):
            user_id = event.from_user.id
            callback_data = event.data or ""
            
            # Исключаем callback "captcha_answer_" и "restart_deleted_user" - они обрабатываются отдельно и могут создавать пользователя
            # Проверяем это ДО проверки пользователя в БД
            if callback_data.startswith("captcha_answer_") or callback_data == "restart_deleted_user":
                # Пропускаем эти callbacks без проверки пользователя
                return await handler(event, data)
            
            # Проверяем существование пользователя в БД
            user_data = await db_helpers.get_user(user_id)
            
            if not user_data:
                # Пользователя нет в БД - показываем сообщение с кнопкой "Старт"
                logger.info(f"[MIDDLEWARE] Пользователь {user_id} не найден в БД, callback_data={callback_data}")
                try:
                    deleted_message_text = TXT_USER_DELETED
                    
                    # Создаем клавиатуру с кнопкой "Старт"
                    start_keyboard = InlineKeyboardMarkup(inline_keyboard=[
                        [btn('btn_restart', callback_data="restart_deleted_user")]
                    ])
                    
                    # Пытаемся отредактировать сообщение, если это возможно
                    try:
                        await event.message.edit_text(
                            deleted_message_text,
                            reply_markup=start_keyboard,
                            parse_mode="HTML"
                        )
                    except Exception:
                        # Если не удалось отредактировать, отправляем новое сообщение
                        await event.message.answer(
                            deleted_message_text,
                            reply_markup=start_keyboard,
                            parse_mode="HTML"
                        )
                    
                    await event.answer("Для продолжения нажмите кнопку \"Старт\"", show_alert=True)
                    return  # Прерываем обработку callback
                except Exception as e:
                    logger.error(f"[MIDDLEWARE] Ошибка при обработке удаленного пользователя {user_id}: {e}", exc_info=True)
        
        # Если пользователь существует или это не callback query - продолжаем обработку
        return await handler(event, data)

# --- Middleware для rate limiting (ограничение частоты запросов) ---
class ThrottlingMiddleware(BaseMiddleware):
    """Middleware для ограничения частоты обработки сообщений и callback queries"""
    
    def __init__(self):
        # Словарь для хранения времени последних запросов: {user_id: [timestamps]}
        self._user_requests: Dict[int, list] = {}
        # Блокировка для потокобезопасности
        self._lock = asyncio.Lock()
        # Время жизни записей (очистка старых записей каждые 5 минут)
        self._last_cleanup = time.time()
        self._cleanup_interval = 300  # 5 минут
        
    async def _is_admin(self, user_id: int) -> bool:
        """Проверяет, является ли пользователь администратором"""
        from src.core.utils import is_bot_admin
        return is_bot_admin(user_id)
    
    async def _cleanup_old_requests(self, window_seconds: int):
        """Очищает старые записи из словаря запросов"""
        current_time = time.time()
        if current_time - self._last_cleanup < self._cleanup_interval:
            return
        
        async with self._lock:
            cutoff_time = current_time - window_seconds
            users_to_remove = []
            
            for user_id, timestamps in self._user_requests.items():
                # Оставляем только свежие запросы
                self._user_requests[user_id] = [ts for ts in timestamps if ts > cutoff_time]
                # Удаляем пустые списки
                if not self._user_requests[user_id]:
                    users_to_remove.append(user_id)
            
            for user_id in users_to_remove:
                del self._user_requests[user_id]
            
            self._last_cleanup = current_time
    
    async def _check_rate_limit(
        self, 
        user_id: int, 
        max_requests: int, 
        window_seconds: int,
        is_callback: bool = False
    ) -> bool:
        """
        Проверяет, не превышен ли лимит запросов.
        Возвращает True, если запрос разрешен, False - если превышен лимит.
        """
        # Админы не ограничены
        if await self._is_admin(user_id):
            return True
        
        # Очищаем старые записи периодически
        await self._cleanup_old_requests(window_seconds)
        
        current_time = time.time()
        cutoff_time = current_time - window_seconds
        
        async with self._lock:
            if user_id not in self._user_requests:
                self._user_requests[user_id] = []
            
            # Удаляем старые запросы из окна
            self._user_requests[user_id] = [
                ts for ts in self._user_requests[user_id] 
                if ts > cutoff_time
            ]
            
            # Проверяем лимит
            if len(self._user_requests[user_id]) >= max_requests:
                return False
            
            # Добавляем текущий запрос
            self._user_requests[user_id].append(current_time)
            return True
    
    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any]
    ) -> Any:
        # Получаем настройки rate limiting из конфига
        rate_limit_enabled = str(app_conf.get('bot_rate_limit_enabled', '1')) == '1'
        
        if not rate_limit_enabled:
            return await handler(event, data)
        
        # Определяем тип события и параметры лимита
        is_callback = isinstance(event, CallbackQuery)
        is_message = isinstance(event, Message)
        
        if not (is_callback or is_message):
            return await handler(event, data)
        
        user_id = event.from_user.id if hasattr(event, 'from_user') else None
        if not user_id:
            return await handler(event, data)
        
        # Исключаем некоторые callback из ограничений
        if is_callback:
            callback_data = event.data or ""
            # Исключаем captcha и restart_deleted_user (они уже обрабатываются в UserExistsMiddleware)
            if callback_data.startswith("captcha_answer_") or callback_data == "restart_deleted_user":
                return await handler(event, data)
        
        # Получаем параметры лимита из настроек
        if is_callback:
            max_requests = int(app_conf.get('bot_rate_limit_callback_max', '30'))  # По умолчанию 30 запросов
            window_seconds = int(app_conf.get('bot_rate_limit_callback_window', '60'))  # За 60 секунд
        else:
            max_requests = int(app_conf.get('bot_rate_limit_message_max', '10'))  # По умолчанию 10 сообщений
            window_seconds = int(app_conf.get('bot_rate_limit_message_window', '60'))  # За 60 секунд
        
        # Проверяем лимит
        if not await self._check_rate_limit(user_id, max_requests, window_seconds, is_callback):
            # Лимит превышен
            if is_callback:
                try:
                    await event.answer(
                        "⏳ Слишком много запросов. Пожалуйста, подождите немного.",
                        show_alert=False
                    )
                except Exception:
                    pass
            else:
                try:
                    rate_limit_text = app_conf.get(
                        'bot_rate_limit_message_text',
                        '⏳ Слишком много сообщений. Пожалуйста, подождите немного перед следующим запросом.'
                    )
                    await event.answer(rate_limit_text)
                except Exception:
                    pass
            
            logger.debug(f"[RATE_LIMIT] Лимит превышен для пользователя {user_id} ({'callback' if is_callback else 'message'})")
            return  # Прерываем обработку
        
        # Лимит не превышен - продолжаем обработку
        return await handler(event, data)

# Регистрируем middleware
throttling_middleware = ThrottlingMiddleware()
dp.message.middleware(throttling_middleware)
dp.callback_query.middleware(throttling_middleware)
dp.callback_query.middleware(UserExistsMiddleware())
register_maintenance(dp)

# Словарь для хранения активных задач проверки платежей
active_payment_checkers = {}

# --- Вспомогательная функция для сохранения настроек в БД (асинхронно) ---
async def set_setting_value(key: str, value: str) -> None:
    try:
        # Если значение не меняется — не трогаем БД и не перезагружаем кэш
        try:
            current_val = app_conf.get(key, None)
            if current_val == value:
                return
        except Exception:
            pass
        async with db_helpers.get_db_connection_safe() as db:
            # Обновляем, если есть; иначе вставляем
            cur = await db.execute("UPDATE settings SET value = ? WHERE key = ?", (value, key))
            if cur.rowcount == 0:
                await db.execute(
                    "INSERT OR IGNORE INTO settings (key, value, description) VALUES (?, ?, ?)",
                    (key, value, '')
                )
            await db.commit()
        # Обновляем кэш настроек
        try:
            await app_conf.load_settings()
        except Exception:
            pass
    except Exception as e:
        logger.warning(f"set_setting_value error for {key}: {e}")

def _payment_grant_failed_text() -> str:
    return (app_conf.get("text_payment_grant_failed") or TXT_PAYMENT_GRANT_FAILED).strip()


async def _notify_payment_grant_failed(
    telegram_user_id: int,
    *,
    registration_type: str | None = None,
) -> None:
    if not telegram_user_id:
        return
    if registration_type == "site":
        return
    try:
        await bot.send_message(
            telegram_user_id,
            _payment_grant_failed_text(),
            reply_markup=keyboards.get_back_to_main_keyboard(),
        )
    except Exception as e:
        logger.warning(
            f"Не удалось уведомить user={telegram_user_id} об ошибке выдачи подписки: {e}"
        )


def _traffic_grant_failed_text() -> str:
    return (app_conf.get("text_payment_traffic_grant_failed") or TXT_PAYMENT_TRAFFIC_GRANT_FAILED).strip()


async def _notify_traffic_grant_failed(telegram_user_id: int) -> None:
    if not telegram_user_id:
        return
    try:
        await bot.send_message(
            telegram_user_id,
            _traffic_grant_failed_text(),
            reply_markup=keyboards.get_back_to_main_keyboard(),
        )
    except Exception as e:
        logger.warning(
            f"Не удалось уведомить user={telegram_user_id} об ошибке докупки трафика: {e}"
        )


async def _apply_referral_join_bonus(invited_user_id: int, *, log_prefix: str = "") -> None:
    """Обёртка над src.referral_join_bonus.try_grant_referral_join_bonus."""
    from src.referral_join_bonus import try_grant_referral_join_bonus
    await try_grant_referral_join_bonus(
        invited_user_id=invited_user_id,
        bot=bot,
        db_helpers=db_helpers,
        app_conf=app_conf,
        keyboards=keyboards,
        grant_subscription=grant_subscription,
        resolve_limit_ip_for_user=_resolve_limit_ip_for_user,
        log_prefix=log_prefix or "Remnawave, user.first_connected",
    )


async def _apply_partner_and_referral(
    payer_user_id: int,
    payment_id: str,
    amount_rub: float,
    currency: str,
    log_prefix: str,
) -> None:
    """Тонкая обёртка над src.pay.partner.credit_partner_and_referral —
    подставляет локальные зависимости (bot, db_helpers, app_conf, keyboards,
    grant_REDACTED_CONFIG_VALUE, _resolve_limit_ip_for_user). Используется из всех
    webhook-обработчиков и process_successful_payment, чтобы партнёрка/
    реферал начислялись одинаково для всех платёжных систем (YooKassa,
    Platega, CryptoBot, TG Stars, YooMoney).
    """
    from src.pay.partner import credit_partner_and_referral
    await credit_partner_and_referral(
        payer_user_id=payer_user_id,
        payment_id=payment_id,
        amount_rub=amount_rub,
        currency=currency,
        bot=bot,
        db_helpers=db_helpers,
        app_conf=app_conf,
        keyboards=keyboards,
        grant_subscription=grant_subscription,
        resolve_limit_ip_for_user=_resolve_limit_ip_for_user,
        log_prefix=log_prefix,
    )


# Определяет корректный limit_ip для пользователя, чтобы не сбрасывать в "без лимита"
async def _resolve_limit_ip_for_user(user_id: int) -> int:
    """
    Определяет корректный limit_ip для пользователя.
    Проверяет сначала активную подписку, потом последнюю подписку.
    Если limit_ip не найден или равен None, возвращает фолбэк 1.
    Если limit_ip равен 0, возвращает 0 (без лимита).
    """
    try:
        # Сначала проверяем активную подписку
        active_sub = await db_helpers.get_active_subscription(user_id)
        if active_sub:
            limit_ip = active_sub.get('limit_ip')
            # Проверяем, что limit_ip не None и является числом
            if limit_ip is not None and isinstance(limit_ip, (int, float)):
                return int(limit_ip)
        
        # Если активной подписки нет или limit_ip не найден, проверяем последнюю подписку
        last_sub = await db_helpers.get_last_subscription(user_id)
        if last_sub:
            limit_ip = last_sub.get('limit_ip')
            # Проверяем, что limit_ip не None и является числом
            if limit_ip is not None and isinstance(limit_ip, (int, float)):
                return int(limit_ip)
    except Exception as e:
        logger.warning(f"Ошибка при определении limit_ip для пользователя {user_id}: {e}")
    
    # Фолбэк — 1 устройство (если limit_ip не найден или равен None)
    return 1


async def _user_tariff_limit_context(user_id: int) -> dict:
    """Подписка и limit_ip для фильтрации тарифов продления."""
    ctx = {
        'has_history': False,
        'user_limit': None,
        'is_first_purchase': True,
    }
    active = None
    last = None
    try:
        active = await db_helpers.get_active_subscription(user_id)
        if active:
            ctx['has_history'] = True
            lim = active.get('limit_ip')
            if lim is not None:
                ctx['user_limit'] = int(lim)
        if ctx['user_limit'] is None:
            last = await db_helpers.get_last_subscription(user_id)
            if last:
                ctx['has_history'] = True
                lim = last.get('limit_ip')
                if lim is not None:
                    ctx['user_limit'] = int(lim)
    except Exception as e:
        logger.warning(f"_user_tariff_limit_context: подписки {user_id}: {e}")

    ul = ctx['user_limit']
    sub_end_raw = None
    try:
        if active and active.get('REDACTED_CONFIG_VALUE_end_date'):
            sub_end_raw = active.get('REDACTED_CONFIG_VALUE_end_date')
        else:
            if last is None:
                last = await db_helpers.get_last_subscription(user_id)
            if last and last.get('REDACTED_CONFIG_VALUE_end_date'):
                sub_end_raw = last.get('REDACTED_CONFIG_VALUE_end_date')
    except Exception:
        sub_end_raw = None

    if ul is None:
        return ctx

    has_subscription = bool(sub_end_raw)
    ctx['is_first_purchase'] = (not has_subscription) or (int(ul) <= 0)
    return ctx


def _renew_tariff_limit(tariff) -> int:
    try:
        return int((tariff or {}).get('limit_ip', 0) or 0)
    except (TypeError, ValueError):
        return 0


def _renew_limit_label(limit_ip: int) -> str:
    return f"{limit_ip} устр." if limit_ip > 0 else "без лимита"


def _device_limit_selling_on() -> bool:
    return str(app_conf.get('device_upgrade_enabled', '0')) == '1'


async def _filter_tariffs_by_user_limit(
    user_id: int,
    filtered: list,
    *,
    ctx: Optional[dict] = None,
) -> tuple[list, int | None, bool, str]:
    """
    Тарифы для экрана продления.

    Продажа лимита включена — только текущий limit_ip.
    Продажа выключена — все тарифы с лимитом не ниже текущего (фолбэк).
    Новичок — минимальный лимит в линейке.

    Возвращает (visible, target_limit, is_newbie, extra_html_hint).
    """
    from src.device_upgrade_service import tariff_limit_not_below

    if ctx is None:
        ctx = await _user_tariff_limit_context(user_id)

    has_history = ctx.get('has_history', False)
    user_limit = ctx.get('user_limit')

    if has_history and user_limit is not None:
        ul = int(user_limit)

        if not ctx.get('is_first_purchase'):
            if _device_limit_selling_on():
                visible = [t for t in filtered if _renew_tariff_limit(t) == ul]
            else:
                visible = [
                    t for t in filtered
                    if tariff_limit_not_below(_renew_tariff_limit(t), ul)
                ]
            return visible, ul, False, ""

        if ul <= 0:
            visible = [t for t in filtered if _renew_tariff_limit(t) == ul]
            return visible, ul, False, ""

    try:
        all_limits = sorted(set(_renew_tariff_limit(t) for t in filtered))
    except Exception:
        all_limits = []
    target = all_limits[0] if all_limits else 0
    visible = [t for t in filtered if _renew_tariff_limit(t) == target]
    return visible, target, True, ""



def _no_tariffs_for_limit_text(target_limit: int | None) -> str:
    """Текст-заглушка, когда под лимит клиента нет активных тарифов."""
    if target_limit and target_limit > 0:
        limit_str = f"{target_limit} устройств"
    elif target_limit == 0:
        limit_str = "без лимита"
    else:
        limit_str = "ваш лимит"
    return (
        "❌ Нет подходящих тарифов для вашего лимита устройств "
        f"(<b>{limit_str}</b>).\n\n"
        "Обратитесь в поддержку — поможем подобрать вариант."
    )

# --- Состояния FSM для aiogram ---
class PromoCodeActivation(StatesGroup):
    waiting_for_code = State()

class StepByStepGuide(StatesGroup):
    step1 = State()
    step2 = State()
    step3 = State()
    step4 = State()
    step5 = State()

class BotProtection(StatesGroup):
    waiting_for_answer = State()

class WebsiteEmailLink(StatesGroup):
    waiting_email = State()
    waiting_code  = State()

class MyDeviceRename(StatesGroup):
    waiting_name = State()

# --- Вспомогательные функции ---
async def check_user_blocked(user_id: int) -> bool:
    """Проверяет, заблокирован ли пользователь"""
    try:
        user_data = await db_helpers.get_user(user_id)
        if user_data:
            is_blocked = user_data['is_blocked'] if 'is_blocked' in user_data.keys() else 0
            return bool(is_blocked)
    except Exception as e:
        logger.error(f"Ошибка проверки блокировки пользователя {user_id}: {e}")
    return False

def generate_captcha_question():
    """Генерирует простой математический вопрос для защиты от ботов"""
    operations = [
        ('+', lambda a, b: a + b),
        ('-', lambda a, b: a - b),
        ('*', lambda a, b: a * b)
    ]
    
    # Выбираем операцию
    op_symbol, op_func = random.choice(operations)
    
    # Генерируем числа (для умножения используем меньшие числа)
    if op_symbol == '*':
        a = random.randint(2, 9)
        b = random.randint(2, 9)
    elif op_symbol == '-':
        # Для вычитания гарантируем положительный результат
        a = random.randint(5, 20)
        b = random.randint(1, a - 1)
    else:  # сложение
        a = random.randint(1, 20)
        b = random.randint(1, 20)
    
    # Вычисляем правильный ответ
    correct_answer = op_func(a, b)
    
    # Формируем вопрос
    question = f"{a} {op_symbol} {b} = ?"
    
    logger.info(f"[CAPTCHA] Сгенерирован вопрос: {question}, правильный ответ: {correct_answer}")
    
    return question, str(correct_answer)

async def send_blocked_message(user_id: int, query: CallbackQuery = None):
    """Отправляет сообщение о блокировке"""
    blocked_text = TXT_BLOCKED
    support_link = app_conf.get('support_link')
    if support_link:
        blocked_text += f"\n\n💬 <a href='{support_link}'>Связаться с поддержкой</a>"
    
    if query:
        try:
            await query.message.edit_text(blocked_text, disable_web_page_preview=True)
            await query.answer("Ваш аккаунт заблокирован")
        except:
            await bot.send_message(user_id, blocked_text, disable_web_page_preview=True)
    else:
        await bot.send_message(user_id, blocked_text, disable_web_page_preview=True)

async def process_successful_payment(telegram_user_id: int, payment_id: str, payment_metadata: Optional[dict] = None):
    # Проверяем блокировку пользователя
    if await check_user_blocked(telegram_user_id):
        logger.warning(f"Попытка обработки платежа {payment_id} для заблокированного пользователя {telegram_user_id}")
        await db_helpers.update_payment_status(payment_id, "blocked")
        await send_blocked_message(telegram_user_id)
        return False
        
    logger.info(f"Обработка успешного платежа {payment_id} для пользователя {telegram_user_id}")
    db_payment_info = await db_helpers.get_payment(payment_id)
    
    # Если payment_metadata не передан, пытаемся получить из БД
    if not payment_metadata and db_payment_info:
        try:
            metadata_json = db_payment_info[6] if len(db_payment_info) > 6 else None  # metadata_json находится на индексе 6
            if metadata_json:
                payment_metadata = json.loads(metadata_json)
                logger.info(f"Платеж {payment_id}: payment_metadata загружен из БД: {payment_metadata}")
        except (json.JSONDecodeError, TypeError, IndexError) as e:
            logger.warning(f"Платеж {payment_id}: не удалось загрузить payment_metadata из БД: {e}")
    
    if db_payment_info and db_payment_info[4] == "succeeded":
        logger.info(f"Платеж {payment_id} уже был обработан как 'succeeded'.")
        
        # Проверяем тип платежа для уже обработанных платежей
        payment_type = payment_metadata.get('payment_type') if payment_metadata else None
        logger.info(f"Платеж {payment_id}: payment_type из metadata = {payment_type}")
        if payment_type == 'device_limit_upgrade':
            # Apply_upgrade сам идемпотентен по payment_id — возвращает 'already_applied'.
            from src.device_upgrade_service import apply_upgrade as _apply_device_upgrade
            try:
                _new_limit = int(payment_metadata.get('new_limit') or 0)
            except (ValueError, TypeError):
                _new_limit = 0
            if _new_limit > 0:
                _res = await _apply_device_upgrade(
                    telegram_id=telegram_user_id,
                    new_limit=_new_limit,
                    payment_id=payment_id,
                    source='user_purchase',
                    reason=f"payment {payment_id} (retry)",
                )
                logger.info(f"Платеж {payment_id}: device_limit_upgrade retry result={_res}")
            return True
        # ── 'traffic_reset' (платный сброс трафика отдельной кнопкой) удалён.
        # Автоматический сброс при продлении подписки в «No Limit+» делается
        # в grant_REDACTED_CONFIG_VALUE через reset_traffic_on_renewal=True — это
        # отдельная логика, к этому блоку отношения не имеет.

        if payment_type == 'traffic_renewal':
            # Проверяем, был ли действительно продлен трафик
            # Если нет - пытаемся продлить снова
            logger.info(f"Платеж {payment_id} уже был обработан как 'traffic_renewal'. Проверяем, был ли продлен трафик...")
            from remnawave_manager import remnawave_manager_instance
            
            user_data = await db_helpers.get_user(telegram_user_id)
            if user_data:
                user_dict = dict(user_data)
                remnawave_ref = remnawave_admin_ref(user_dict)
                if remnawave_ref:
                        # Получаем количество трафика для добавления из метаданных
                        traffic_to_add_gb = payment_metadata.get('traffic_to_add_gb', 0) if payment_metadata else 0
                        if traffic_to_add_gb <= 0:
                            # Если не указано в метаданных, берем из настроек
                            traffic_to_add_gb = get_default_limit_gb()
                        
                        if traffic_to_add_gb > 0:
                            logger.info(f"Платеж {payment_id}: пытаемся продлить трафик для ref {remnawave_ref}, добавить {traffic_to_add_gb} GB")
                            renewal_result = await remnawave_manager_instance.update_user_subscription(
                                remnawave_ref,
                                days_to_add=0,  # Не продлеваем срок подписки
                                traffic_to_add_gb=traffic_to_add_gb,
                                apply_default_squad=True  # Применяем squad из настроек при покупке гигабайт (повторная обработка)
                            )
                            if renewal_result:
                                logger.success(f"Платеж {payment_id}: трафик успешно продлен при повторной обработке (+{traffic_to_add_gb} GB)")
                                # Получаем информацию о трафике для отображения
                                remnawave_short_uuid = user_dict.get('remnawave_short_uuid')
                                traffic_info = ""
                                if remnawave_short_uuid:
                                    try:
                                        remnawave_data = await remnawave_manager_instance.get_subscription_info(remnawave_short_uuid)
                                        if remnawave_data:
                                            traffic_info = format_traffic_inline(
                                                remnawave_data.get('trafficUsedBytes', 0),
                                                remnawave_data.get('trafficLimitBytes', 0),
                                            )
                                            if traffic_info:
                                                traffic_info = f"\n\n📊 Трафик: {traffic_info}"
                                    except Exception as e:
                                        logger.warning(f"Не удалось получить информацию о трафике: {e}")
                                
                                # Обновляем статус платежа на 'succeeded' после успешного продления трафика
                                await db_helpers.update_payment_status(payment_id, 'succeeded')
                                
                                try:
                                    await bot.send_message(
                                        telegram_user_id,
                                        f"✅ Трафик успешно продлен! Добавлено {traffic_to_add_gb} GB{traffic_info}",
                                        reply_markup=keyboards.get_back_to_main_keyboard()
                                    )
                                except Exception as _tg_err:
                                    logger.warning(f"Платеж {payment_id}: не удалось уведомить пользователя {telegram_user_id}: {_tg_err}")
                                return True
                            else:
                                logger.error(f"Платеж {payment_id}: не удалось продлить трафик при повторной обработке")
                                await _notify_traffic_grant_failed(telegram_user_id)
                                return False
                        else:
                            logger.error(f"Платеж {payment_id}: не указано количество трафика для продления")
            # Если не удалось продлить, просто возвращаем True (платеж уже обработан)
            logger.warning(f"Платеж {payment_id}: не удалось выполнить повторное продление трафика")
            return True
        
        # Повторно отправляем сообщение об успехе, если пользователь нажал кнопку проверки еще раз
        active_sub = await db_helpers.get_active_subscription(telegram_user_id)
        if active_sub:
            days_paid = app_conf.get('REDACTED_CONFIG_VALUE_days', 30)
            if payment_metadata and 'REDACTED_CONFIG_VALUE_days' in payment_metadata:
                days_paid = payment_metadata['REDACTED_CONFIG_VALUE_days']

            expiry_date = active_sub['REDACTED_CONFIG_VALUE_end_date']
            tpl = (app_conf.get('text_payment_success') or '').replace('{sub_link}', '')
            await bot.send_message(
                telegram_user_id,
                tpl.format(days=days_paid, expiry_date=format_msk_date(expiry_date)),
                reply_markup=keyboards.get_success_with_referral_keyboard()
            )
            # Партнёрка + реферальный бонус — единый хелпер для всех платёжек.
            try:
                amount_rub = float(db_payment_info[2] or 0)
                currency = (db_payment_info[3] or '').upper()
                await _apply_partner_and_referral(
                    payer_user_id=telegram_user_id,
                    payment_id=payment_id,
                    amount_rub=amount_rub,
                    currency=currency,
                    log_prefix="YooKassa, повтор",
                )
            except Exception as e:
                logger.error(f"Партнёрка/реферал (YooKassa, повтор) ошибка: {e}")
        return True

    await db_helpers.update_payment_status(payment_id, "succeeded")
    
    # Проверяем тип платежа: сброс трафика, продление трафика или продление подписки
    payment_type = payment_metadata.get('payment_type') if payment_metadata else None
    logger.info(f"Платеж {payment_id}: обработка нового платежа, payment_type = {payment_type}, payment_metadata = {payment_metadata}")

    if payment_type == 'device_limit_upgrade':
        # Расширение лимита устройств — users.limit_ip в БД и hwidDeviceLimit в Remnawave.
        from src.device_upgrade_service import apply_upgrade as _apply_device_upgrade
        try:
            new_limit = int(payment_metadata.get('new_limit') or 0)
        except (ValueError, TypeError):
            new_limit = 0
        if new_limit <= 0:
            logger.error(f"Платеж {payment_id}: device_limit_upgrade без корректного new_limit ({payment_metadata})")
            await db_helpers.update_payment_status(payment_id, 'failed')
            try:
                await bot.send_message(
                    telegram_user_id,
                    "❌ Не удалось применить расширение лимита (некорректные данные платежа). Обратитесь в поддержку.",
                    reply_markup=keyboards.get_back_to_main_keyboard(),
                )
            except Exception:
                pass
            return False

        result = await _apply_device_upgrade(
            telegram_id=telegram_user_id,
            new_limit=new_limit,
            payment_id=payment_id,
            source='user_purchase',
            reason=f"payment {payment_id}",
        )
        if result.get('ok'):
            await db_helpers.update_payment_status(payment_id, 'succeeded')
            old_limit = result.get('old_limit')
            try:
                await bot.send_message(
                    telegram_user_id,
                    f"✅ <b>Лимит устройств расширен!</b>\n\n"
                    f"🔄 Лимит: {old_limit if (old_limit is not None and old_limit >= 0) else '—'} → <b>{new_limit}</b>",
                    reply_markup=keyboards.get_back_to_main_keyboard(),
                    parse_mode='HTML',
                )
            except Exception as _e:
                logger.warning(f"Платеж {payment_id}: не удалось уведомить пользователя: {_e}")
            return True
        else:
            logger.error(f"Платеж {payment_id}: apply_upgrade failed: {result}")
            await db_helpers.update_payment_status(payment_id, 'failed')
            try:
                await bot.send_message(
                    telegram_user_id,
                    "❌ Ошибка при применении нового лимита. Обратитесь в поддержку.",
                    reply_markup=keyboards.get_back_to_main_keyboard(),
                )
            except Exception:
                pass
            return False

    if payment_type == 'traffic_renewal':
        # Обработка продления трафика для Remnawave
        from remnawave_manager import remnawave_manager_instance
        
        user_data = await db_helpers.get_user(telegram_user_id)
        if not user_data:
            logger.error(f"Пользователь {telegram_user_id} не найден")
            await bot.send_message(telegram_user_id, "❌ Ошибка: пользователь не найден")
            return False
        
        # Преобразуем Row в словарь
        user_dict = dict(user_data)
        remnawave_ref = remnawave_admin_ref(user_dict)
        if not remnawave_ref:
            logger.error(
                f"Попытка продления трафика для пользователя {telegram_user_id}: "
                f"нет remnawave_user_id / xui_client_uuid"
            )
            await bot.send_message(telegram_user_id, "❌ Ошибка: не найден идентификатор подписки")
            return False
        
        # Получаем количество трафика для добавления из метаданных
        traffic_to_add_gb = payment_metadata.get('traffic_to_add_gb', 0)
        if traffic_to_add_gb <= 0:
            # Если не указано в метаданных, берем из настроек
            traffic_to_add_gb = get_default_limit_gb()
        
        if traffic_to_add_gb <= 0:
            logger.error(f"Не указано количество трафика для продления для пользователя {telegram_user_id}")
            await bot.send_message(telegram_user_id, "❌ Ошибка: не указано количество трафика для продления")
            return False
        
        # Продлеваем трафик (добавляем к текущему лимиту, без продления срока подписки)
        # При покупке гигабайт применяем squad из настроек (это платная операция)
        renewal_result = await remnawave_manager_instance.update_user_subscription(
            remnawave_ref,
            days_to_add=0,  # Не продлеваем срок подписки
            traffic_to_add_gb=traffic_to_add_gb,
            apply_default_squad=True  # Применяем squad из настроек при покупке гигабайт
        )
        
        if renewal_result:
            # Получаем информацию о трафике для отображения
            remnawave_short_uuid = user_dict.get('remnawave_short_uuid')
            traffic_info = ""
            if remnawave_short_uuid:
                try:
                    remnawave_data = await remnawave_manager_instance.get_subscription_info(remnawave_short_uuid)
                    if remnawave_data:
                        inline = format_traffic_inline(
                            remnawave_data.get('trafficUsedBytes', 0),
                            remnawave_data.get('trafficLimitBytes', 0),
                        )
                        traffic_info = f"\n\n📊 Трафик: {inline}" if inline else ""
                except Exception as e:
                    logger.warning(f"Не удалось получить информацию о трафике: {e}")
            
            # Обновляем статус платежа на 'succeeded' после успешного продления трафика
            await db_helpers.update_payment_status(payment_id, 'succeeded')
            
            try:
                await bot.send_message(
                    telegram_user_id,
                    f"✅ Трафик успешно продлен! Добавлено {traffic_to_add_gb} GB{traffic_info}",
                    reply_markup=keyboards.get_back_to_main_keyboard()
                )
            except Exception as _tg_err:
                logger.warning(f"Платеж {payment_id}: не удалось уведомить пользователя {telegram_user_id}: {_tg_err}")
            return True
        else:
            await _notify_traffic_grant_failed(telegram_user_id)
            await db_helpers.update_payment_status(payment_id, 'failed')
            return False
    
    # Обработка продления подписки (существующая логика)
    days_to_add = app_conf.get('REDACTED_CONFIG_VALUE_days', 30)
    price_to_use = None
    limit_ip = None
    if payment_metadata and 'REDACTED_CONFIG_VALUE_days' in payment_metadata:
        days_to_add = payment_metadata['REDACTED_CONFIG_VALUE_days']
        price_to_use = float(payment_metadata.get('price', 0)) if 'price' in payment_metadata else None
        # Лимит устройств — тот, что записан в платёж при покупке. Подбор тарифа
        # по сроку и цене промахивался при любой скидке или смене цены, лимит
        # оставался 0, и в панель уходило «без лимита устройств».
        if payment_metadata.get('limit_ip') is not None:
            try:
                limit_ip = int(payment_metadata['limit_ip'])
            except (TypeError, ValueError):
                limit_ip = None
        if limit_ip is None and payment_metadata.get('tariff_id'):
            try:
                paid_tariff = await db_helpers.get_tariff_by_id(payment_metadata['tariff_id'])
                if paid_tariff:
                    limit_ip = int(paid_tariff.get('limit_ip') or 0)
            except Exception as e:
                logger.warning(f"Платеж {payment_id}: тариф {payment_metadata.get('tariff_id')}: {e}")
        if limit_ip is None:
            active_tariffs = await db_helpers.get_active_tariffs()
            for tariff in active_tariffs:
                if tariff['days'] == days_to_add and (
                    price_to_use is None or float(tariff['price']) == price_to_use
                ):
                    limit_ip = tariff.get('limit_ip', 0)
                    break
    if limit_ip is None:
        # Ничего не нашли — оставляем текущий лимит, а не «без лимита»
        limit_ip = await _resolve_limit_ip_for_user(telegram_user_id)
     
    # Получаем traffic_gb из тарифа, если указан tariff_id
    traffic_gb_to_add = None
    if payment_metadata and 'tariff_id' in payment_metadata:
        tariff_id = payment_metadata.get('tariff_id')
        if tariff_id:
            try:
                tariff = await db_helpers.get_tariff_by_id(tariff_id)
                if tariff:
                    traffic_gb_to_add = tariff.get('traffic_gb', 0) or 0
                    if traffic_gb_to_add > 0:
                        logger.info(f"При продлении подписки будет добавлено {traffic_gb_to_add} GB из тарифа {tariff_id}")
            except Exception as e:
                logger.warning(f"Не удалось получить traffic_gb из тарифа {tariff_id}: {e}")
    
    subscription_data = await grant_subscription(telegram_user_id, days_to_add, is_trial=False, limit_ip=limit_ip, traffic_gb_to_add=traffic_gb_to_add)
    
    if subscription_data:
        # Отправляем основное сообщение об успешном платеже
        tpl = (app_conf.get('text_payment_success') or '').replace('{sub_link}', '')
        await bot.send_message(
            telegram_user_id,
            tpl.format(days=days_to_add, expiry_date=format_msk_date(subscription_data['expiry_date'])),
            reply_markup=keyboards.get_success_with_referral_keyboard()
        )
        # Партнёрка + реферальный бонус — единый хелпер.
        try:
            db_payment_info2 = await db_helpers.get_payment(payment_id)
            amount_rub = float(db_payment_info2[2] or 0) if db_payment_info2 else 0.0
            currency = (db_payment_info2[3] or '').upper() if db_payment_info2 else 'RUB'
            await _apply_partner_and_referral(
                payer_user_id=telegram_user_id,
                payment_id=payment_id,
                amount_rub=amount_rub,
                currency=currency,
                log_prefix="YooKassa",
            )
        except Exception as e:
            logger.error(f"Партнёрка/реферал (YooKassa) ошибка: {e}")
        return True
    else:
        logger.error(
            f"Не удалось выдать подписку после успешного платежа {payment_id} "
            f"(оплачен, подписка не выдана) → failed"
        )
        await db_helpers.update_payment_status(payment_id, 'failed')
        await _notify_payment_grant_failed(telegram_user_id)
        return False

async def _subscription_display_vars(user_db_data, active_sub) -> dict:
    """Поля подписки для text_REDACTED_CONFIG_VALUE_info / text_trial_REDACTED_CONFIG_VALUE."""
    expiry_date = active_sub['REDACTED_CONFIG_VALUE_end_date'] if active_sub else None
    formatted_expiry_date = format_msk_date_day(expiry_date) if expiry_date else ""

    limit_ip = active_sub.get('limit_ip', 0) if isinstance(active_sub, dict) else 0
    limit_ip_display = str(limit_ip) if limit_ip and limit_ip > 0 else 'Без лимита'

    user_dict = dict(user_db_data) if user_db_data else {}
    traffic_display = ""
    remnawave_short_uuid = user_dict.get('remnawave_short_uuid')
    if remnawave_short_uuid:
        try:
            remnawave_data = await remnawave_manager_instance.get_subscription_info(remnawave_short_uuid)
            if remnawave_data:
                traffic_display = format_traffic_inline(
                    remnawave_data.get('trafficUsedBytes', 0),
                    remnawave_data.get('trafficLimitBytes', 0),
                )
        except Exception as e:
            logger.warning(f"Не удалось получить информацию о трафике Remnawave для главного экрана: {e}")

    base_sub = (app_conf.get('sub_page_url') or '').strip().rstrip('/')
    uuid_sub = (active_sub.get('xui_client_uuid') or '').strip() if active_sub else ""
    sub_link = f"{base_sub}/sub/{uuid_sub}" if base_sub and uuid_sub else ""

    devices_used = 0
    if uuid_sub:
        try:
            from src.device_upgrade_service import count_hwid_devices
            devices_used = await count_hwid_devices(uuid_sub, timeout=2.0)
        except Exception as e:
            logger.warning(f"Не удалось получить число занятых устройств для главного экрана: {e}")

    return {
        'expiry_date': formatted_expiry_date,
        'limit_ip': limit_ip_display,
        'devices_used': devices_used,
        'traffic': traffic_display if traffic_display else "—",
        'sub_link': sub_link,
    }


def _format_trial_subscription_text(days, display_vars: dict) -> str:
    tpl = (app_conf.get('text_trial_REDACTED_CONFIG_VALUE') or '').strip() or DEFAULT_TEXT_TRIAL_SUBSCRIPTION
    payload = {
        'days': days,
        'expiry_date': display_vars.get('expiry_date', ''),
        'limit_ip': display_vars.get('limit_ip', ''),
        'devices_used': display_vars.get('devices_used', 0),
        'traffic': display_vars.get('traffic', '—'),
        'sub_link': display_vars.get('sub_link', ''),
    }
    try:
        return tpl.format(**payload)
    except Exception as e:
        logger.warning(f"Ошибка форматирования text_trial_REDACTED_CONFIG_VALUE: {e}, шаблон: {tpl}")
        try:
            return DEFAULT_TEXT_TRIAL_SUBSCRIPTION.format(**payload)
        except Exception:
            return "🎁 Пробный период активирован."


_TG_NAME_MAX_LEN = 32
_TG_NAME_SMILEY_MAX = 4
# Древние письменности, которые в Telegram рисуются крупными значками, а не буквами.
_TG_NAME_PICTO_RANGES = (
    (0x10000, 0x1013F),  # Linear B, Aegean Numbers
    (0x10600, 0x1077F),  # Linear A
    (0x12000, 0x1254F),  # Cuneiform, в том числе 𒐫
    (0x13000, 0x1345F),  # Egyptian Hieroglyphs
    (0x14400, 0x1467F),  # Anatolian Hieroglyphs
)


def _tg_name_is_glue(ch: str) -> bool:
    """Модификаторы эмодзи: не отдельные смайлики, остаются вместе с предыдущим знаком."""
    code = ord(ch)
    if 0x1F3FB <= code <= 0x1F3FF:
        return True
    return unicodedata.category(ch) in ('Cf', 'Mn', 'Mc', 'Me')


def _tg_name_is_smiley(ch: str) -> bool:
    code = ord(ch)
    if any(start <= code <= end for start, end in _TG_NAME_PICTO_RANGES):
        return True
    category = unicodedata.category(ch)
    if category.startswith('L') or category == 'Nd' or category.startswith(('P', 'Z')):
        return False
    return category[:1] in ('S', 'N', 'C')


def _clean_telegram_display_name(raw: str) -> str:
    """Имя из Telegram: не длиннее 32 символов и не больше 4 смайликов или таких же значков."""
    text = unicodedata.normalize('NFC', raw or '')
    out: list[str] = []
    smileys = 0
    skip_glue = False
    for ch in text:
        if unicodedata.category(ch) == 'Cc':
            continue
        if _tg_name_is_glue(ch):
            if out and not skip_glue:
                out.append(ch)
            continue
        if _tg_name_is_smiley(ch):
            if smileys >= _TG_NAME_SMILEY_MAX:
                skip_glue = True
                continue
            smileys += 1
        skip_glue = False
        out.append(ch)
    return ''.join(out)[:_TG_NAME_MAX_LEN].strip()


async def show_main_menu(
    message_or_query: Message | CallbackQuery,
    edit_message: bool = False,
    *,
    trial_just_granted: bool = False,
    edit_target: Message | None = None,
):
    user_id = message_or_query.from_user.id
    user_name = _clean_telegram_display_name(message_or_query.from_user.first_name or "")
    real_username = message_or_query.from_user.username or None

    await db_helpers.add_user(user_id, user_name, real_username) 
    user_db_data = await db_helpers.get_user(user_id)
    
    # Проверяем, заблокирован ли пользователь
    try:
        is_blocked = user_db_data['is_blocked'] if user_db_data and 'is_blocked' in user_db_data.keys() else 0
        is_blocked = bool(is_blocked)
    except (KeyError, TypeError):
        is_blocked = False
        
    if is_blocked:
        blocked_text = TXT_BLOCKED
        support_link = app_conf.get('support_link')
        if support_link:
            blocked_text += f"\n\n💬 <a href='{support_link}'>Связаться с поддержкой</a>"
        
        target_message = message_or_query.message if isinstance(message_or_query, CallbackQuery) else message_or_query
        
        if edit_message and isinstance(message_or_query, CallbackQuery):
            try:
                await target_message.edit_text(blocked_text, disable_web_page_preview=True)
            except Exception as e:
                if "message is not modified" not in str(e).lower():
                    await bot.send_message(user_id, blocked_text, disable_web_page_preview=True)
        else:
            await target_message.answer(blocked_text, disable_web_page_preview=True)
        
        if isinstance(message_or_query, CallbackQuery):
            try: await message_or_query.answer("Ваш аккаунт заблокирован")
            except: pass
        return
    
    active_sub = await db_helpers.get_active_subscription(user_id)
    has_active_sub = active_sub is not None
    is_trial_used = bool(user_db_data.get('is_trial_used', 1)) if user_db_data else True

    # Получаем uuid для кнопки "Подключиться" и для кнопки меню
    sub_uuid = None
    if active_sub and active_sub.get('xui_client_uuid'):
        sub_uuid = active_sub['xui_client_uuid']
    else:
        # Если нет активной, пробуем взять последнюю (даже если истекла)
        last_sub = await db_helpers.get_last_subscription(user_id)
        if last_sub and last_sub.get('xui_client_uuid'):
            sub_uuid = last_sub['xui_client_uuid']

    # --- Установка кнопки меню (Menu Button) ---
    try:
        await bot.set_my_commands([BotCommand(command='start', description='🏠 Главное меню')], scope={'type': 'chat', 'chat_id': user_id})
        await bot.set_chat_menu_button(chat_id=user_id, menu_button=MenuButtonCommands())
    except Exception as e:
        logger.error(f"Не удалось установить кнопку меню для {user_id}: {e}")

    kbd = await keyboards.get_main_keyboard(not is_trial_used and not has_active_sub, has_active_sub, sub_uuid=sub_uuid, user_id=user_id)

    if trial_just_granted:
        display_vars = await _subscription_display_vars(user_db_data, active_sub)
        try:
            trial_days = int(app_conf.get('trial_days', 3) or 3)
        except (TypeError, ValueError):
            trial_days = 3
        text_to_send = _format_trial_subscription_text(trial_days, display_vars)
    else:
        safe_user_name = html.escape(user_name)
        text_to_send = app_conf.get('text_welcome_message').format(user_name=safe_user_name, project_name=app_conf.get('project_name'))

        if active_sub:
            display_vars = await _subscription_display_vars(user_db_data, active_sub)
            sub_info_tpl = app_conf.get('text_REDACTED_CONFIG_VALUE_info')
            text_to_send += "\n\n" + sub_info_tpl.format(
                status="Активна ✅",
                expiry_date=display_vars['expiry_date'],
                limit_ip=display_vars['limit_ip'],
                devices_used=display_vars['devices_used'],
                traffic=display_vars['traffic'],
                sub_link=display_vars['sub_link'],
            )
        elif is_trial_used and not has_active_sub:
             # Показываем стандартный текст для пользователей без активной подписки
             text_to_send += "\n\n" + app_conf.get('text_REDACTED_CONFIG_VALUE_expired_main')
        elif not is_trial_used and not has_active_sub:
            text_to_send += "\n\n" + "🎁 Вы можете получить пробный период, если еще не использовали его, или приобрести подписку."

    target_message = message_or_query.message if isinstance(message_or_query, CallbackQuery) else message_or_query

    delivered = False
    if edit_target is not None:
        try:
            await edit_target.edit_text(text_to_send, reply_markup=kbd, disable_web_page_preview=True)
            delivered = True
        except Exception as e:
            if "message is not modified" in str(e).lower():
                delivered = True
            else:
                logger.warning(f"Не удалось отредактировать прогресс триала для {user_id}: {e}. Отправка нового.")

    if not delivered and edit_message and isinstance(message_or_query, CallbackQuery):
        try:
            await target_message.edit_text(text_to_send, reply_markup=kbd, disable_web_page_preview=True)
            delivered = True
        except Exception as e:
            if "message is not modified" not in str(e).lower():
                logger.warning(f"Не удалось отредактировать сообщение для {user_id}: {e}. Отправка нового.")
                await bot.send_message(user_id, text_to_send, reply_markup=kbd, disable_web_page_preview=True)
                delivered = True
    elif not delivered:
        await target_message.answer(text_to_send, reply_markup=kbd, disable_web_page_preview=True)

    if isinstance(message_or_query, CallbackQuery):
        try: await message_or_query.answer()
        except: pass

# --- Вспомогательная функция для безопасного ответа на callback query ---
async def safe_answer_callback(query: CallbackQuery, text: str = None, show_alert: bool = False, cache_time: int = None):
    """
    Безопасно отвечает на callback query, игнорируя ошибки "query is too old".
    
    Args:
        query: CallbackQuery объект
        text: Текст ответа (опционально)
        show_alert: Показывать ли alert (опционально)
        cache_time: Время кеширования ответа (опционально)
    """
    try:
        await query.answer(text=text, show_alert=show_alert, cache_time=cache_time)
    except TelegramBadRequest as e:
        error_msg = str(e).lower()
        # Игнорируем ошибки "query is too old" и "query ID is invalid"
        if 'query is too old' in error_msg or 'query id is invalid' in error_msg or 'response timeout expired' in error_msg:
            logger.debug(f"[CALLBACK] Игнорируем устаревший callback query: {e}")
            return
        # Другие ошибки пробрасываем дальше
        raise
    except Exception as e:
        # Логируем другие ошибки, но не падаем
        logger.warning(f"[CALLBACK] Ошибка при ответе на callback query: {e}")
        return

# --- Глобальный обработчик ошибок для aiogram ---
# Используем декоратор для регистрации - это более современный и правильный подход
@dp.error(ExceptionTypeFilter(Exception))
async def global_error_handler(event: ErrorEvent):
    """
    Глобальный обработчик для всех необработанных исключений.
    Ловит абсолютно все ошибки в хендлерах.
    """
    exception = event.exception
    
    # Игнорируем ошибки, которые не являются настоящими сбоями:
    #   - "query is too old"            — обработка callback заняла >15с, юзер уже отпустил кнопку
    #   - "query id is invalid"         — то же самое, другая формулировка
    #   - "response timeout expired"    — то же самое
    #   - "message is not modified"     — повторный клик по той же кнопке, контент идентичен
    if isinstance(exception, TelegramBadRequest):
        error_msg = str(exception).lower()
        _ignorable = (
            'query is too old',
            'query id is invalid',
            'response timeout expired',
            'message is not modified',
        )
        if any(s in error_msg for s in _ignorable):
            logger.debug(f"[GLOBAL_ERROR] Игнорируем безобидный TelegramBadRequest: {exception}")
            return True  # ошибка обработана, дальше не передаём
    
    # event.update - содержит объект Update, который вызвал ошибку
    # event.exception - содержит сам объект исключения
    logger.error("--- Глобальная необработанная ошибка ---")
    logger.error(f"Update: {event.update}")
    logger.error(f"Exception: {exception}")
    
    # Это выведет в лог полный traceback, что очень полезно для отладки
    logger.exception("Полный traceback:")

    return True # Сообщаем aiogram, что ошибка обработана и не нужно ее дальше передавать
# --- Логирование входа/выхода в каждый handler ---
# Пример для handle_start, остальные по аналогии
@dp.message(CommandStart())
async def handle_start(message: Message, state: FSMContext):
    logger.info(f"[HANDLER] handle_start: вход для user_id={message.from_user.id}")
    
    # Проверяем блокировку в самом начале
    if await check_user_blocked(message.from_user.id):
        await send_blocked_message(message.from_user.id)
        logger.info(f"[HANDLER] handle_start: выход для заблокированного user_id={message.from_user.id}")
        return
    
    # --- Реферальная система и партнёрская программа: обработка /start <ref> ---
    ref_id = None
    is_partner_ref = False
    if message.text:
        parts = message.text.strip().split()
        if len(parts) > 1:
            arg = parts[1]
            if arg.isdigit():
                ref_id = int(arg)
                if ref_id == message.from_user.id:
                    ref_id = None
            elif arg.startswith('par_'):
                # Партнёрская реферальная ссылка
                code = arg[4:]
                try:
                    async with db_helpers.get_db_connection_safe() as db:
                        async with db.execute("SELECT telegram_id FROM users WHERE partner_ref_code = ?", (code,)) as cursor:
                            row = await cursor.fetchone()
                            if row:
                                cand = int(row[0])
                                if cand != message.from_user.id:
                                    ref_id = cand
                                    is_partner_ref = True
                except Exception as e:
                    logger.error(f"Ошибка обработки par_ кода: {e}")
    
    user_id = message.from_user.id
    user_name = _clean_telegram_display_name(message.from_user.first_name or "")
    real_username = message.from_user.username or None
    
    # Логируем для отладки
    logger.info(f"[HANDLER] handle_start: создание/обновление пользователя user_id={user_id}, username={real_username}, name={user_name}")
    
    await db_helpers.add_user(user_id, user_name, real_username)
    user_db_data = await db_helpers.get_user(user_id)
    
    # Проверяем, что пользователь создан правильно
    if not user_db_data:
        logger.error(f"[HANDLER] handle_start: не удалось получить данные пользователя после add_user для user_id={user_id}")
    else:
        logger.info(f"[HANDLER] handle_start: пользователь найден в БД, telegram_id={user_db_data.get('telegram_id') if isinstance(user_db_data, dict) else 'N/A'}")
    
    # Если пользователь новый и invited_by ещё не установлен, сохраняем
    if ref_id:
        current_invited_by = await db_helpers.get_invited_by(message.from_user.id)
        current_method = await db_helpers.get_invited_by_method(message.from_user.id)
        if is_partner_ref:
            if not current_invited_by:
                await db_helpers.set_invited_by_with_method(message.from_user.id, ref_id, 'partner')
                logger.info(f"Установлена ПАРТНЁРСКАЯ связь: {message.from_user.id} приглашен пользователем {ref_id}")
            elif current_invited_by == ref_id and current_method != 'partner':
                # Дообновляем метод для существующей связи
                await db_helpers.set_invited_by_with_method(message.from_user.id, ref_id, 'partner')
                logger.info(f"Обновлён метод связи на 'partner' для {message.from_user.id}, пригласивший {ref_id}")
        else:
            if not current_invited_by:
                await db_helpers.set_invited_by_with_method(message.from_user.id, ref_id, 'referral')
                logger.info(f"Установлена реферальная связь (referral): {message.from_user.id} приглашен пользователем {ref_id}")
    
    is_trial_used = bool(user_db_data.get('is_trial_used', 1)) if user_db_data else True
    active_sub = await db_helpers.get_active_subscription(message.from_user.id)
    
    # --- Методы защиты при регистрации для новых пользователей ---
    bot_protection_enabled = str(app_conf.get('bot_protection_enabled', '0')) == '1'
    channel_subscription_enabled = str(app_conf.get('channel_REDACTED_CONFIG_VALUE_enabled', '0')) == '1'
    channel_identifier = app_conf.get('channel_REDACTED_CONFIG_VALUE_username', '').strip()
    
    # Если пользователь новый (не использовал триал) и у него нет активной подписки
    if not is_trial_used and not active_sub:
        # Вариант 1: Защита от ботов
        if bot_protection_enabled:
            # Генерируем контрольный вопрос
            question, correct_answer = generate_captcha_question()
            
            # Генерируем неправильные ответы
            wrong_answers = []
            correct_num = int(correct_answer)
            attempts = 0
            while len(wrong_answers) < 3 and attempts < 10:
                # Генерируем числа близкие к правильному ответу
                wrong_answer = correct_num + random.randint(-5, 5)
                if wrong_answer != correct_num and wrong_answer > 0 and str(wrong_answer) not in wrong_answers:
                    wrong_answers.append(str(wrong_answer))
                attempts += 1
            
            # Если не удалось сгенерировать достаточно неправильных ответов, добавляем случайные
            while len(wrong_answers) < 3:
                random_answer = random.randint(1, 50)
                if str(random_answer) != correct_answer and str(random_answer) not in wrong_answers:
                    wrong_answers.append(str(random_answer))
            
            # Сохраняем данные в состоянии
            await state.update_data(
                ref_id=ref_id,
                correct_answer=correct_answer,
                question=question
            )
            
            # Отправляем вопрос пользователю с кнопками (видео будет отправлено после успешного прохождения капчи)
            protection_text = app_conf.get('bot_protection_text', '🤖 <b>Защита от ботов</b>\n\nДля продолжения решите простую задачу:\n\n<b>{question}</b>')
            kbd = keyboards.get_captcha_keyboard(correct_answer, wrong_answers)
            await message.answer(
                protection_text.format(question=question),
                reply_markup=kbd
            )
            
            # Устанавливаем состояние ожидания ответа
            await state.set_state(BotProtection.waiting_for_answer)
            logger.info(f"[HANDLER] handle_start: отправлен контрольный вопрос для user_id={message.from_user.id}")
            return
        
        # Вариант 2: Подписка на канал
        elif channel_subscription_enabled and channel_identifier:
            # Проверяем подписку на канал
            checker = get_channel_checker(bot)
            is_subscribed = await checker.check_subscription(message.from_user.id, channel_identifier)
            
            if not is_subscribed:
                # Пользователь не подписан - показываем сообщение с просьбой подписаться
                message_text = await checker.get_subscription_message(channel_identifier)
                keyboard = await checker.get_subscription_keyboard(channel_identifier)
                
                # Сохраняем ref_id в состоянии для последующей выдачи триала
                await state.update_data(ref_id=ref_id)
                
                await message.answer(
                    message_text,
                    reply_markup=keyboard,
                    parse_mode="HTML"
                )
                logger.info(f"[HANDLER] handle_start: показано сообщение о подписке на канал для user_id={message.from_user.id}")
                return
            else:
                # Пользователь уже подписан - проверяем анти-накрутку ПЕРЕД выдачей триала
                logger.info(f"[HANDLER] handle_start: пользователь {message.from_user.id} уже подписан на канал, проверяем анти-накрутку")
                
                # Анти-накрутка: если у пользователя уже есть активная подписка или триал уже использован — не выдаём повторно
                try:
                    active_sub_check = await db_helpers.get_active_subscription(message.from_user.id)
                except Exception:
                    active_sub_check = None
                try:
                    user_row_check = await db_helpers.get_user(message.from_user.id)
                    is_trial_used_check = bool(user_row_check['is_trial_used']) if user_row_check and 'is_trial_used' in user_row_check.keys() else False
                except Exception:
                    is_trial_used_check = False
                
                if active_sub_check or is_trial_used_check:
                    # У пользователя уже есть подписка или триал использован - показываем главное меню
                    logger.info(f"[HANDLER] handle_start: триал не выдан повторно для user_id={message.from_user.id} (active_sub={bool(active_sub_check)}, is_trial_used={is_trial_used_check})")
                    await show_main_menu(message)
                    return
                
                # Пользователь подписан и может получить триал - выдаем триал автоматически
                logger.info(f"[HANDLER] handle_start: пользователь {message.from_user.id} уже подписан на канал, выдаем триал автоматически")
                
                # Получаем блокировку для этого пользователя (защита от race condition)
                user_id = message.from_user.id
                if user_id not in _trial_grant_locks:
                    _trial_grant_locks[user_id] = asyncio.Lock()
                lock = _trial_grant_locks[user_id]
                
                # Используем блокировку для предотвращения одновременной выдачи триала
                async with lock:
                    # Double-check анти-накрутки внутри блокировки
                    try:
                        active_sub_check2 = await db_helpers.get_active_subscription(user_id)
                    except Exception:
                        active_sub_check2 = None
                    try:
                        user_row_check2 = await db_helpers.get_user(user_id)
                        is_trial_used_check2 = bool(user_row_check2['is_trial_used']) if user_row_check2 and 'is_trial_used' in user_row_check2.keys() else False
                    except Exception:
                        is_trial_used_check2 = False
                    
                    if active_sub_check2 or is_trial_used_check2:
                        logger.info(f"[HANDLER] handle_start: триал не выдан повторно для user_id={user_id} (double-check: active_sub={bool(active_sub_check2)}, is_trial_used={is_trial_used_check2})")
                        await show_main_menu(message)
                        return
                    
                    # Показываем последовательность прогресса
                    # Выдаем триал
                    trial_days = app_conf.get('trial_days', 3)
                    trial_limit_ip = app_conf.get('trial_limit_ip', 1)

                    progress_msg = await show_trial_progress(message, trial_days)

                    subscription_data = await grant_subscription(user_id, trial_days, is_trial=True, limit_ip=trial_limit_ip)
                    
                    # Логируем результат для отладки
                    if subscription_data:
                        uuid_value = subscription_data.get('xui_client_uuid') or subscription_data.get('remnawave_short_uuid') or subscription_data.get('remnawave_user_uuid') or 'N/A'
                        logger.info(f"[HANDLER] handle_start (channel sub): grant_REDACTED_CONFIG_VALUE вернул данные для user_id={user_id}, UUID={uuid_value}, sub_link={subscription_data.get('sub_link', 'N/A')}")
                    else:
                        logger.error(f"[HANDLER] handle_start (channel sub): grant_REDACTED_CONFIG_VALUE вернул None для user_id={user_id}")
                    
                    if subscription_data:
                        # --- Реферальная система: связь (join-бонус — по вебхуку user.first_connected) ---
                        if ref_id:
                            method = await db_helpers.get_invited_by_method(user_id)
                            if method == 'partner':
                                logger.info(f"Установлена ПАРТНЁРСКАЯ связь: {user_id} приглашен пользователем {ref_id}")
                            else:
                                await db_helpers.set_invited_by(user_id, ref_id)
                                logger.info(f"Установлена реферальная связь: {user_id} приглашен пользователем {ref_id}")
                        
                        await show_main_menu(message, trial_just_granted=True, edit_target=progress_msg)
                        logger.info(f"[HANDLER] handle_start: триал выдан автоматически (пользователь уже подписан) и показано главное меню для user_id={user_id}")
                        return
                    else:
                        logger.error(f"[HANDLER] handle_start: не удалось выдать триал для user_id={user_id}")
                        # Показываем сообщение об ошибке
                        await message.answer(
                            app_conf.get('text_error_creating_user', '❌ <b>Ошибка создания пользователя</b>\n\nНе удалось создать пробный период. Попробуйте позже или обратитесь в поддержку.'),
                            reply_markup=keyboards.get_back_to_main_keyboard()
                        )
                        return
        
        # Вариант 3: Без защиты - выдаем триал автоматически
        if not bot_protection_enabled and not channel_subscription_enabled:
            logger.info(f"[HANDLER] handle_start: защита отключена, выдаем триал автоматически для user_id={message.from_user.id}")
            
            # Получаем блокировку для этого пользователя (защита от race condition)
            user_id = message.from_user.id
            if user_id not in _trial_grant_locks:
                _trial_grant_locks[user_id] = asyncio.Lock()
            lock = _trial_grant_locks[user_id]
            
            # Используем блокировку для предотвращения одновременной выдачи триала
            async with lock:
                # Double-check анти-накрутки внутри блокировки
                try:
                    active_sub_check3 = await db_helpers.get_active_subscription(user_id)
                except Exception:
                    active_sub_check3 = None
                try:
                    user_row_check3 = await db_helpers.get_user(user_id)
                    is_trial_used_check3 = bool(user_row_check3['is_trial_used']) if user_row_check3 and 'is_trial_used' in user_row_check3.keys() else False
                except Exception:
                    is_trial_used_check3 = False
                
                if active_sub_check3 or is_trial_used_check3:
                    logger.info(f"[HANDLER] handle_start: триал не выдан повторно для user_id={user_id} (double-check: active_sub={bool(active_sub_check3)}, is_trial_used={is_trial_used_check3})")
                    await show_main_menu(message)
                    return
                
                # Выдаем триал
                trial_days = app_conf.get('trial_days', 3)
                trial_limit_ip = app_conf.get('trial_limit_ip', 1)

                progress_msg = await show_trial_progress(message, trial_days)

                subscription_data = await grant_subscription(user_id, trial_days, is_trial=True, limit_ip=trial_limit_ip)
                
                # Логируем результат для отладки
                if subscription_data:
                    uuid_value = subscription_data.get('xui_client_uuid') or subscription_data.get('remnawave_short_uuid') or subscription_data.get('remnawave_user_uuid') or 'N/A'
                    logger.info(f"[HANDLER] handle_start (no protection): grant_REDACTED_CONFIG_VALUE вернул данные для user_id={user_id}, UUID={uuid_value}, sub_link={subscription_data.get('sub_link', 'N/A')}")
                else:
                    logger.error(f"[HANDLER] handle_start (no protection): grant_REDACTED_CONFIG_VALUE вернул None для user_id={user_id}")
                
                if subscription_data:
                    # --- Реферальная система: связь (join-бонус — по вебхуку user.first_connected) ---
                    if ref_id:
                        method = await db_helpers.get_invited_by_method(user_id)
                        if method == 'partner':
                            logger.info(f"Установлена ПАРТНЁРСКАЯ связь: {user_id} приглашен пользователем {ref_id}")
                        else:
                            await db_helpers.set_invited_by(user_id, ref_id)
                            logger.info(f"Установлена реферальная связь: {user_id} приглашен пользователем {ref_id}")
                    
                    await show_main_menu(message, trial_just_granted=True, edit_target=progress_msg)
                    logger.info(f"[HANDLER] handle_start: триал выдан автоматически и показано главное меню для user_id={user_id}")
                    return
                else:
                    logger.error(f"[HANDLER] handle_start: не удалось выдать триал для user_id={user_id}")
                    # Показываем сообщение об ошибке
                    await message.answer(
                        app_conf.get('text_error_creating_user', '❌ <b>Ошибка создания пользователя</b>\n\nНе удалось создать пробный период. Попробуйте позже или обратитесь в поддержку.'),
                        reply_markup=keyboards.get_back_to_main_keyboard()
                    )
                    return
    
    # Если пользователь уже прошел защиту или у него есть подписка, продолжаем как обычно
    await show_main_menu(message)
    logger.info(f"[HANDLER] handle_start: выход для user_id={message.from_user.id}")

@dp.callback_query(F.data.startswith("captcha_answer_"))
async def handle_captcha_answer(query: CallbackQuery, state: FSMContext):
    """Обработчик ответов на контрольный вопрос"""
    logger.info(f"[HANDLER] handle_captcha_answer: вход для user_id={query.from_user.id}")
    
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        logger.info(f"[HANDLER] handle_captcha_answer: выход для заблокированного user_id={query.from_user.id}")
        return
    
    # Получаем данные из состояния
    data = await state.get_data()
    correct_answer = data.get('correct_answer')
    ref_id = data.get('ref_id')
    
    # ИСПРАВЛЕНИЕ: Если ref_id нет в состоянии, но реферальная связь уже установлена в БД - берем из БД
    if not ref_id:
        current_invited_by = await db_helpers.get_invited_by(query.from_user.id)
        if current_invited_by:
            ref_id = current_invited_by
            logger.info(f"[REFERRAL] ref_id восстановлен из БД: {ref_id} для пользователя {query.from_user.id}")
    
    # Получаем ответ пользователя
    user_answer = query.data.replace("captcha_answer_", "")
    
    # Получаем блокировку для этого пользователя (защита от race condition)
    user_id = query.from_user.id
    if user_id not in _trial_grant_locks:
        _trial_grant_locks[user_id] = asyncio.Lock()
    lock = _trial_grant_locks[user_id]
    
    if user_answer == correct_answer:
        # Используем блокировку для предотвращения одновременной выдачи триала
        async with lock:
            # Анти-накрутка: если у пользователя уже есть активная подписка или триал уже использован — не выдаём повторно (double-check внутри блокировки)
            try:
                active_sub = await db_helpers.get_active_subscription(user_id)
            except Exception:
                active_sub = None
            try:
                user_row = await db_helpers.get_user(user_id)
                is_trial_used_now = bool(user_row['is_trial_used']) if user_row and 'is_trial_used' in user_row.keys() else False
            except Exception:
                is_trial_used_now = False
            if active_sub or is_trial_used_now:
                already_text = 'ℹ️ У вас уже активна подписка или пробный период был использован ранее, вернитесь в главное меню'
                try:
                    await query.message.edit_text(already_text, reply_markup=keyboards.get_back_to_main_keyboard())
                except Exception:
                    try:
                        await query.message.edit_caption(already_text, reply_markup=keyboards.get_back_to_main_keyboard())
                    except Exception:
                        pass
                try:
                    await state.clear()
                except Exception:
                    pass
                logger.info(f"[HANDLER] handle_captcha_answer: триал не выдан повторно для user_id={user_id} (active_sub={bool(active_sub)}, is_trial_used={is_trial_used_now})")
                return
            
            # Сразу отвечаем на callback query, чтобы кнопка не висела в загрузке
            try:
                await query.answer("✅ Правильно! Создаем подписку...")
            except Exception:
                pass
            
            # Показываем прогресс ДО создания клиента
            trial_days = app_conf.get('trial_days', 3)
            await show_trial_progress_edit(query.message, trial_days)
            trial_limit_ip = app_conf.get('trial_limit_ip', 1)
            subscription_data = await grant_subscription(user_id, trial_days, is_trial=True, limit_ip=trial_limit_ip)
            
            # Логируем результат для отладки
            if subscription_data:
                logger.info(f"[HANDLER] handle_captcha_answer: grant_REDACTED_CONFIG_VALUE вернул данные для user_id={user_id}, UUID={subscription_data.get('xui_client_uuid') or subscription_data.get('remnawave_short_uuid') or subscription_data.get('remnawave_user_uuid') or 'N/A'}, sub_link={subscription_data.get('sub_link', 'N/A')}")
            else:
                logger.error(f"[HANDLER] handle_captcha_answer: grant_REDACTED_CONFIG_VALUE вернул None для user_id={user_id}")
            
            if subscription_data:
                # --- Реферальная система: связь (join-бонус — по вебхуку user.first_connected) ---
                if ref_id:
                    method = await db_helpers.get_invited_by_method(user_id)
                    if method == 'partner':
                        logger.info(f"Партнёрская привязка: {user_id} приглашен пользователем {ref_id}")
                    else:
                        current_inv = await db_helpers.get_invited_by(user_id)
                        if not current_inv:
                            await db_helpers.set_invited_by(user_id, ref_id)
                            logger.info(f"Установлена реферальная связь: {user_id} приглашен пользователем {ref_id}")
                
                await state.clear()
                try:
                    await show_main_menu(query, edit_message=True, trial_just_granted=True)
                except Exception as e:
                    logger.error(f"[HANDLER] handle_captcha_answer: ошибка при показе главного меню для {user_id}: {e}")
                    try:
                        await query.answer()
                    except:
                        pass
                logger.info(f"[HANDLER] handle_captcha_answer: триал выдан, показано главное меню для user_id={user_id}")
            else:
                logger.error(f"[HANDLER] handle_captcha_answer: Не удалось создать пробный XUI пользователя для {user_id} после прохождения защиты (grant_REDACTED_CONFIG_VALUE вернул None или пустой UUID)")
                # Проверяем, есть ли UUID в БД (возможно, подписка создалась, но функция вернула None)
                try:
                    user_db_data = await db_helpers.get_user(user_id)
                    if user_db_data:
                        uuid_from_db = user_db_data.get('xui_client_uuid') or user_db_data.get('remnawave_short_uuid') or user_db_data.get('remnawave_user_uuid')
                        if uuid_from_db:
                            logger.warning(f"[HANDLER] handle_captcha_answer: UUID найден в БД ({uuid_from_db}), но grant_REDACTED_CONFIG_VALUE вернул None. Возможно, подписка создана, но произошла ошибка при возврате результата.")
                            # Пытаемся получить данные подписки из БД
                            last_sub = await db_helpers.get_last_subscription(user_id)
                            if last_sub:
                                logger.info(f"[HANDLER] handle_captcha_answer: Найдена подписка в БД, показываем главное меню")
                                await state.clear()
                                await show_main_menu(query, edit_message=True, trial_just_granted=True)
                                return
                except Exception as e:
                    logger.error(f"[HANDLER] handle_captcha_answer: Ошибка при проверке UUID в БД: {e}")
                
                try:
                    await query.message.edit_text(app_conf.get('text_error_creating_user'), reply_markup=keyboards.get_back_to_main_keyboard())
                except Exception:
                    try:
                        await query.message.edit_caption(app_conf.get('text_error_creating_user'), reply_markup=keyboards.get_back_to_main_keyboard())
                    except Exception:
                        pass
                # Отвечаем на callback query, чтобы избежать зависания
                try:
                    await query.answer("❌ Ошибка создания подписки", show_alert=True)
                except Exception:
                    pass
                # Очищаем состояние и выходим, не показывая главное меню
                await state.clear()
                return
    else:
        # Неправильный ответ - генерируем новый вопрос
        question, correct_answer = generate_captcha_question()
        
        # Генерируем неправильные ответы
        wrong_answers = []
        correct_num = int(correct_answer)
        attempts = 0
        while len(wrong_answers) < 3 and attempts < 10:
            # Генерируем числа близкие к правильному ответу
            wrong_answer = correct_num + random.randint(-5, 5)
            if wrong_answer != correct_num and wrong_answer > 0 and str(wrong_answer) not in wrong_answers:
                wrong_answers.append(str(wrong_answer))
            attempts += 1
        
        # Если не удалось сгенерировать достаточно неправильных ответов, добавляем случайные
        while len(wrong_answers) < 3:
            random_answer = random.randint(1, 50)
            if str(random_answer) != correct_answer and str(random_answer) not in wrong_answers:
                wrong_answers.append(str(random_answer))
        
        # Обновляем данные в состоянии (сохраняем ref_id)
        await state.update_data(
            ref_id=ref_id,  # Сохраняем ref_id для следующей попытки
            correct_answer=correct_answer,
            question=question
        )
        
        # Отправляем новый вопрос
        wrong_text = app_conf.get('bot_protection_wrong_text', '❌ <b>Неправильно!</b>\n\nПопробуйте еще раз:\n\n<b>{question}</b>')
        try:
            await query.message.edit_text(
                wrong_text.format(question=question),
                reply_markup=keyboards.get_captcha_keyboard(correct_answer, wrong_answers)
            )
        except Exception:
            try:
                await query.message.edit_caption(
                    wrong_text.format(question=question),
                    reply_markup=keyboards.get_captcha_keyboard(correct_answer, wrong_answers)
                )
            except Exception:
                pass
        logger.info(f"[HANDLER] handle_captcha_answer: новый вопрос отправлен для user_id={query.from_user.id}")
    
    logger.info(f"[HANDLER] handle_captcha_answer: выход для user_id={query.from_user.id}")

@dp.callback_query(F.data == "check_REDACTED_CONFIG_VALUE")
async def check_subscription_callback(query: CallbackQuery, state: FSMContext):
    """Обработчик проверки подписки на канал - выдача триала после подписки"""
    logger.info(f"[HANDLER] check_REDACTED_CONFIG_VALUE_callback: вход для user_id={query.from_user.id}")
    
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        logger.info(f"[HANDLER] check_REDACTED_CONFIG_VALUE_callback: выход для заблокированного user_id={query.from_user.id}")
        return
    
    # Получаем настройки
    channel_subscription_enabled = str(app_conf.get('channel_REDACTED_CONFIG_VALUE_enabled', '0')) == '1'
    channel_identifier = app_conf.get('channel_REDACTED_CONFIG_VALUE_username', '').strip()
    
    if not channel_subscription_enabled or not channel_identifier:
        await query.answer("Настройка подписки не активна", show_alert=True)
        return
    
    # Получаем данные из состояния (ref_id для реферальной системы)
    data = await state.get_data()
    ref_id = data.get('ref_id')
    
    # Восстанавливаем ref_id из БД если нет в состоянии
    if not ref_id:
        current_invited_by = await db_helpers.get_invited_by(query.from_user.id)
        if current_invited_by:
            ref_id = current_invited_by
            logger.info(f"[REFERRAL] ref_id восстановлен из БД: {ref_id} для пользователя {query.from_user.id}")
    
    # Проверяем подписку (инвалидируем кэш перед проверкой)
    checker = get_channel_checker(bot)
    await checker.invalidate_cache(query.from_user.id)
    is_subscribed = await checker.check_subscription(query.from_user.id, channel_identifier)
    
    if not is_subscribed:
        # Пользователь все еще не подписан
        message_text = await checker.get_subscription_message(channel_identifier)
        keyboard = await checker.get_subscription_keyboard(channel_identifier)
        
        try:
            await query.message.edit_text(
                message_text,
                reply_markup=keyboard,
                parse_mode="HTML"
            )
            await query.answer("Упс, похоже вы не подписались", show_alert=True)
        except Exception as e:
            logger.error(f"Ошибка при проверке подписки для {query.from_user.id}: {e}")
            await query.answer("Ошибка проверки подписки", show_alert=True)
        logger.info(f"[HANDLER] check_REDACTED_CONFIG_VALUE_callback: пользователь {query.from_user.id} не подписан на канал")
        return
    
    # Получаем блокировку для этого пользователя (защита от race condition)
    user_id = query.from_user.id
    if user_id not in _trial_grant_locks:
        _trial_grant_locks[user_id] = asyncio.Lock()
    lock = _trial_grant_locks[user_id]
    
    # Используем блокировку для предотвращения одновременной выдачи триала
    async with lock:
        # Пользователь подписан - проверяем анти-накрутку (double-check внутри блокировки)
        try:
            active_sub = await db_helpers.get_active_subscription(user_id)
        except Exception:
            active_sub = None
        try:
            user_row = await db_helpers.get_user(user_id)
            is_trial_used_now = bool(user_row['is_trial_used']) if user_row and 'is_trial_used' in user_row.keys() else False
        except Exception:
            is_trial_used_now = False
        
        if active_sub or is_trial_used_now:
            already_text = 'ℹ️ У вас уже активна подписка или пробный период был использован ранее, вернитесь в главное меню'
            try:
                await query.message.edit_text(already_text, reply_markup=keyboards.get_back_to_main_keyboard())
            except Exception:
                try:
                    await query.message.edit_caption(already_text, reply_markup=keyboards.get_back_to_main_keyboard())
                except Exception:
                    pass
            try:
                await state.clear()
            except Exception:
                pass
            logger.info(f"[HANDLER] check_REDACTED_CONFIG_VALUE_callback: триал не выдан повторно для user_id={user_id} (active_sub={bool(active_sub)}, is_trial_used={is_trial_used_now})")
            return
        
        # Пользователь подписан и может получить триал - выдаем триал
        try:
            await query.answer("✅ Спасибо за подписку! Создаем подписку...")
        except Exception:
            pass
        
        # Показываем прогресс ДО создания клиента
        try:
            await query.message.edit_text("🌍 Выбираем лучший сервер.🔍")
            await asyncio.sleep(0.3)
            await query.message.edit_text("🌎 Выбираем лучший сервер..🔍")
            await asyncio.sleep(0.3)
            await query.message.edit_text("🌏 Выбираем лучший сервер...🔍")
            await asyncio.sleep(0.3)
            await query.message.edit_text("⏳ Создаем вашу подписку...")
        except Exception:
            pass
        
        # Выдаем триал
        trial_days = app_conf.get('trial_days', 3)
        trial_limit_ip = app_conf.get('trial_limit_ip', 1)
        subscription_data = await grant_subscription(user_id, trial_days, is_trial=True, limit_ip=trial_limit_ip)
        
        # Логируем результат для отладки
        if subscription_data:
            uuid_value = subscription_data.get('xui_client_uuid') or subscription_data.get('remnawave_short_uuid') or subscription_data.get('remnawave_user_uuid') or 'N/A'
            logger.info(f"[HANDLER] check_REDACTED_CONFIG_VALUE_callback: grant_REDACTED_CONFIG_VALUE вернул данные для user_id={user_id}, UUID={uuid_value}, sub_link={subscription_data.get('sub_link', 'N/A')}")
        else:
            logger.error(f"[HANDLER] check_REDACTED_CONFIG_VALUE_callback: grant_REDACTED_CONFIG_VALUE вернул None для user_id={user_id}")
        
        if subscription_data:
            # --- Реферальная система: связь (join-бонус — по вебхуку user.first_connected) ---
            if ref_id:
                method = await db_helpers.get_invited_by_method(user_id)
                if method == 'partner':
                    logger.info(f"Партнёрская привязка: {user_id} приглашен пользователем {ref_id}")
                else:
                    current_inv = await db_helpers.get_invited_by(user_id)
                    if not current_inv:
                        await db_helpers.set_invited_by(user_id, ref_id)
                        logger.info(f"Установлена реферальная связь: {user_id} приглашен пользователем {ref_id}")
            
            await state.clear()
            try:
                await show_main_menu(query, edit_message=True, trial_just_granted=True)
            except Exception as e:
                logger.error(f"[HANDLER] check_REDACTED_CONFIG_VALUE_callback: ошибка при показе главного меню для {user_id}: {e}")
                try:
                    await query.answer()
                except:
                    pass
            logger.info(f"[HANDLER] check_REDACTED_CONFIG_VALUE_callback: триал выдан, показано главное меню для user_id={user_id}")
        else:
            logger.error(f"Не удалось создать пробный XUI пользователя для {user_id} после проверки подписки")
            try:
                await query.message.edit_text(app_conf.get('text_error_creating_user'), reply_markup=keyboards.get_back_to_main_keyboard())
            except Exception:
                try:
                    await query.message.edit_caption(app_conf.get('text_error_creating_user'), reply_markup=keyboards.get_back_to_main_keyboard())
                except Exception:
                    pass
            try:
                await query.answer("❌ Ошибка создания подписки", show_alert=True)
            except Exception:
                pass
            await state.clear()
            logger.info(f"[HANDLER] check_REDACTED_CONFIG_VALUE_callback: выход с ошибкой для user_id={user_id}")

@dp.callback_query(F.data == "restart_deleted_user")
async def cq_restart_deleted_user(query: CallbackQuery, state: FSMContext):
    """Обработчик кнопки 'Старт' для удаленных пользователей - создает новое сообщение с правильным from_user"""
    user_id = query.from_user.id
    logger.info(f"[HANDLER] cq_restart_deleted_user: вход для user_id={user_id}")
    
    # Проверяем, что from_user установлен правильно
    if not query.from_user or not query.message:
        logger.error(f"[HANDLER] cq_restart_deleted_user: query.from_user или query.message отсутствует")
        try:
            await query.answer("❌ Ошибка: не удалось определить пользователя")
        except:
            pass
        return
    
    await query.answer()
    
    # Проверяем блокировку
    if await check_user_blocked(user_id):
        await send_blocked_message(user_id, query)
        return
    
    # Проверяем, что message.from_user совпадает с query.from_user
    if query.message.from_user.id != user_id:
        logger.warning(f"[HANDLER] cq_restart_deleted_user: несоответствие ID - query.from_user.id={user_id}, message.from_user.id={query.message.from_user.id}. Создаем новый объект Message.")
        # Создаем новый объект Message с правильным from_user (используем model_copy для копирования frozen объекта)
        try:
            from aiogram.types import Message
            # Создаем новый Message с правильным from_user, копируя все остальные поля
            new_message = query.message.model_copy(update={'from_user': query.from_user})
            logger.info(f"[HANDLER] cq_restart_deleted_user: создан новый Message с правильным from_user.id={new_message.from_user.id}")
            await handle_start(new_message, state)
        except Exception as e:
            logger.error(f"[HANDLER] cq_restart_deleted_user: ошибка при создании нового Message: {e}")
            # Fallback: отправляем команду /start напрямую пользователю
            try:
                await bot.send_message(user_id, "/start")
            except Exception as e2:
                logger.error(f"[HANDLER] cq_restart_deleted_user: ошибка при отправке /start: {e2}")
    else:
        # ID совпадают, можно использовать query.message напрямую
        logger.info(f"[HANDLER] cq_restart_deleted_user: вызываем handle_start для user_id={user_id}")
        await handle_start(query.message, state)

@dp.callback_query(F.data == "back_to_main")
async def cq_back_to_main(query: CallbackQuery, state: FSMContext):
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
        
    await state.clear()
    await show_main_menu(query, edit_message=True)

@dp.callback_query(F.data == "about_service")
async def cq_about_service(query: CallbackQuery):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
        
    kbd = keyboards.get_about_service_keyboard()
        
    await query.message.edit_text(
        app_conf.get('text_about_service').format(project_name=app_conf.get('project_name')),
        reply_markup=kbd,
        disable_web_page_preview=True,
    )
    await query.answer()

@dp.callback_query(F.data == "support")
async def cq_support(query: CallbackQuery):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
    
    user_id = query.from_user.id
    support_link = app_conf.get('support_link', '')
    
    # Формируем сообщение с инструкцией
    user_id_text = f"Вот мой ID {user_id}"
    # Получаем текст поддержки из настроек или используем значение по умолчанию
    support_text_template = app_conf.get('text_support', TXT_SUPPORT_FALLBACK)
    # Форматируем текст с подстановкой user_id
    try:
        support_text = support_text_template.format(user_id=hcode(user_id_text))
    except (KeyError, ValueError):
        # Если в шаблоне нет {user_id}, просто используем шаблон как есть
        support_text = support_text_template.replace('{user_id}', hcode(user_id_text))
    
    # Создаем клавиатуру
    builder = InlineKeyboardBuilder()
    
    # Кастомная ссылка поддержки (если установлена, отображается над основной кнопкой)
    support_custom_link = app_conf.get('support_custom_link', '').strip()
    if support_custom_link:
        builder.row(btn('btn_support_custom_link', url=support_custom_link))

    # Кнопка со ссылкой на поддержку (если есть)
    if support_link:
        builder.row(btn('btn_support_link', url=support_link))

    # Кнопка "Назад"
    builder.row(btn('btn_back_to_main', callback_data='back_to_main'))
    
    try:
        await query.message.edit_text(
            support_text,
            reply_markup=builder.as_markup(),
            parse_mode=ParseMode.HTML
        )
    except Exception as e:
        logger.error(f"Ошибка при редактировании сообщения поддержки: {e}")
        await query.message.answer(
            support_text,
            reply_markup=builder.as_markup(),
            parse_mode=ParseMode.HTML
        )
    
    await query.answer()

@dp.callback_query(F.data == "payment_history")
async def cq_payment_history(query: CallbackQuery):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
        
    user_id = query.from_user.id
    
    # Получаем только успешные платежи пользователя
    payments = await db_helpers.get_user_successful_payments(user_id)
    
    if not payments:
        await query.message.edit_text(
            "📖 <b>История платежей</b>\n\n"
            "У вас пока нет успешных платежей.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [btn('btn_back', callback_data='renew_choose_payment')]
            ])
        )
        await query.answer()
        return
    
    # Формируем текст с историей платежей
    text = "📖 <b>История успешных платежей</b>\n\n"
    
    for i, payment in enumerate(payments[:10], 1):  # Показываем последние 10 платежей
        payment_id, telegram_id, amount, currency, status, created_at, metadata_json = payment
        
        # Форматируем дату
        try:
            created_date = datetime.fromisoformat(created_at)
            date_str = format_msk_date(created_date, '%d.%m.%Y %H:%M')
        except:
            date_str = "Неизвестно"
        
        text += f"{i}. ✅ <b>{amount} {currency}</b>\n"
        text += f"   ID: <code>{payment_id}</code>\n"
        text += f"   Дата: {date_str}\n\n"
    
    if len(payments) > 10:
        text += f"... и еще {len(payments) - 10} платежей"
    
    kbd = InlineKeyboardMarkup(inline_keyboard=[
        [btn('btn_back', callback_data='renew_choose_payment')]
    ])
    
    await query.message.edit_text(text, reply_markup=kbd)
    await query.answer()

@dp.callback_query(F.data.startswith("my_referrals"))
async def cq_my_referrals(query: CallbackQuery):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return

    if str(app_conf.get('referral_program_enabled', '1')) != '1':
        await query.answer('Реферальная программа отключена', show_alert=True)
        return

    user_id = query.from_user.id
    # Получаем всех рефералов
    rows = await db_helpers.get_referrals(user_id)

    if not rows:
        from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
        back_kbd = InlineKeyboardMarkup(inline_keyboard=[[btn('btn_back', callback_data='referral_program')]])
        await query.message.edit_text("У вас пока нет рефералов.", reply_markup=back_kbd)
        await query.answer()
        return

    # Пагинация по 5
    page_size = 5
    # Пробуем извлечь страницу из callback_data вида my_referrals:2
    current_page = 1
    if ":" in (query.data or ""):
        try:
            current_page = max(1, int(query.data.split(":", 1)[1]))
        except Exception:
            current_page = 1

    total = len(rows)
    total_pages = (total + page_size - 1) // page_size
    start = (current_page - 1) * page_size
    end = start + page_size
    page_rows = rows[start:end]

    # Формируем текст
    lines = ["👥 <b>Мои рефералы</b>", f"Всего: {total}", ""]
    for r in page_rows:
        tid = r.get('telegram_id') if isinstance(r, dict) else r[0]
        uname_raw = r.get('username') if isinstance(r, dict) else (r[1] or '')
        uname = (uname_raw or '')[:8]
        created = r.get('created_at') if isinstance(r, dict) else (r[2] or '')
        uname_disp = f"Ник: {uname}" if uname else "Никнейм: пусто"
        lines.append(f"• ID: {hcode(str(tid))} | {uname_disp}")
    lines.append("")
    lines.append(f"Стр. {current_page}/{total_pages}")

    # Клавиатура: Назад + пагинация при необходимости
    from aiogram.types import InlineKeyboardMarkup
    buttons = []
    nav = page_nav_row(
        f"my_referrals:{current_page - 1}" if current_page > 1 else None,
        f"my_referrals:{current_page + 1}" if current_page < total_pages else None,
    )
    if nav:
        buttons.append(nav)
    buttons.append([btn('btn_back', callback_data='referral_program')])
    kbd = InlineKeyboardMarkup(inline_keyboard=buttons)

    await query.message.edit_text("\n".join(lines), reply_markup=kbd)
    await query.answer()

async def handle_cryptobot_invoice_paid(payment_id: str, payload_str: str) -> None:
    """Оплаченный инвойс CryptoBot: webhook @CryptoBot или кнопка «Проверить». Идемпотентно."""
    logger.info(
        f"CryptoBot: зачисление payment_id={payment_id}, len(payload)={len(payload_str or '')}"
    )
    db_payment = await db_helpers.get_payment(payment_id)
    if not db_payment:
        logger.error(f"CryptoBot: платёж {payment_id} не найден в БД")
        return
    if db_payment[4] == "succeeded":
        logger.debug(f"CryptoBot: {payment_id} уже succeeded — пропуск")
        return

    if not await db_helpers.try_mark_payment_as_processing(payment_id):
        logger.info(f"CryptoBot: {payment_id} уже обрабатывается или обработан")
        return

    tg_uid = int(db_payment[1] or 0)

    ps = (payload_str or "").strip()
    if not ps and db_payment[6]:
        try:
            meta = json.loads(db_payment[6])
            ps = (meta.get("payload") or "").strip()
        except Exception as e:
            logger.warning(f"CryptoBot: не удалось прочитать metadata_json {payment_id}: {e}")

    if not ps:
        logger.error(f"CryptoBot: пустой merchant payload для {payment_id}")
        await db_helpers.update_payment_status(payment_id, "canceled")
        if tg_uid:
            try:
                await bot.send_message(
                    tg_uid,
                    "Ошибка обработки платежа: не найден payload. Обратитесь в поддержку.",
                    reply_markup=keyboards.get_back_to_main_keyboard(),
                )
            except Exception:
                pass
        return

    # ── Продление трафика ────────────────────────────────────────────────────
    if "traffic_renewal" in ps:
        try:
            parts = ps.split("|")
            paid_user_id = int(parts[0])
        except Exception:
            logger.error(f"CryptoBot: некорректный payload трафика {ps!r} для {payment_id}")
            await db_helpers.update_payment_status(payment_id, "canceled")
            return

        db_payment = await db_helpers.get_payment(payment_id)
        if db_payment and db_payment[4] == "succeeded":
            return

        payment_metadata_db = {}
        if db_payment and db_payment[6]:
            try:
                payment_metadata_db = json.loads(db_payment[6])
            except Exception:
                pass

        payment_metadata_db["payment_type"] = "traffic_renewal"
        # Не выставляем 'succeeded' заранее — иначе process_successful_payment
        # уйдёт в retry-ветку (line ~813) с логом «уже был обработан».
        # Статус ставится сам в основном пути (line ~943/1063) после успеха.
        await process_successful_payment(paid_user_id, payment_id, payment_metadata_db)
        return

    # ── Расширение лимита устройств ──────────────────────────────────────────
    if "device_upgrade" in ps and ps.lstrip().startswith("{"):
        try:
            pl = json.loads(ps)
            if pl.get("op") == "device_upgrade":
                paid_user_id = int(pl.get("user_id") or 0)
                new_limit = int(pl.get("new_limit") or 0)
                if paid_user_id <= 0 or new_limit <= 0:
                    raise ValueError("invalid device_upgrade payload")

                db_payment = await db_helpers.get_payment(payment_id)
                if db_payment and db_payment[4] == "succeeded":
                    return

                payment_metadata_db = {}
                if db_payment and db_payment[6]:
                    try:
                        payment_metadata_db = json.loads(db_payment[6])
                    except Exception:
                        pass

                payment_metadata_db["payment_type"] = "device_limit_upgrade"
                payment_metadata_db["new_limit"] = new_limit
                payment_metadata_db.setdefault("telegram_user_id", paid_user_id)
                payment_metadata_db.setdefault("payment_method", "CryptoBot")

                # Не помечаем 'succeeded' заранее: тогда process_successful_payment
                # уйдёт в retry-ветку и НЕ отправит пользователю сообщение об
                # успешном расширении лимита. Статус выставит сам обработчик
                # в основном пути (line ~978).
                await process_successful_payment(paid_user_id, payment_id, payment_metadata_db)
                return
        except Exception as e:
            logger.error(
                f"CryptoBot: device_upgrade упал для {payment_id}, payload={ps!r}: {e}",
                exc_info=True,
            )
            await db_helpers.update_payment_status(payment_id, "failed")
            return

    # ── Продление подписки (формат user|tariff|days|limit_ip) ─────────────────
    try:
        user_id_str, tariff_id_str, days_str, limit_ip_str = ps.split("|")
        paid_user_id = int(user_id_str)
        days = int(days_str)
        limit_ip = int(limit_ip_str)
        tariff_id = int(tariff_id_str)
    except Exception:
        logger.error(f"CryptoBot: некорректный payload подписки {ps!r} для {payment_id}")
        await db_helpers.update_payment_status(payment_id, "canceled")
        return

    db_payment = await db_helpers.get_payment(payment_id)
    if db_payment and db_payment[4] == "succeeded":
        return

    traffic_gb_to_add = None
    tariff = None
    try:
        tariff = await db_helpers.get_tariff_by_id(tariff_id)
        if tariff:
            traffic_gb_to_add = tariff.get("traffic_gb", 0) or 0
            if traffic_gb_to_add > 0:
                logger.info(
                    f"CryptoBot: к подписке добавим {traffic_gb_to_add} GB (тариф {tariff_id})"
                )
    except Exception as e:
        logger.warning(f"CryptoBot: не удалось получить traffic_gb тарифа {tariff_id}: {e}")

    try:
        subscription_data = await grant_subscription(
            paid_user_id, days, is_trial=False, limit_ip=limit_ip, traffic_gb_to_add=traffic_gb_to_add
        )
        if subscription_data:
            await db_helpers.update_payment_status(payment_id, "succeeded")
        else:
            logger.error(
                f"CryptoBot: grant_REDACTED_CONFIG_VALUE вернул None для {payment_id} "
                f"(оплачен, подписка не выдана) → failed"
            )
            await db_helpers.update_payment_status(payment_id, "failed")
    except Exception as e:
        current = await db_helpers.get_payment(payment_id)
        current_status = current[4] if current and len(current) > 4 else None
        if current_status != "succeeded":
            logger.error(
                f"CryptoBot: ошибка grant_REDACTED_CONFIG_VALUE для {payment_id}: {e}",
                exc_info=True,
            )
            await db_helpers.update_payment_status(payment_id, "failed")
        subscription_data = None

    if subscription_data:
        try:
            tariff_price = float((tariff or {}).get("price") or 0)
            await _apply_partner_and_referral(
                payer_user_id=paid_user_id,
                payment_id=payment_id,
                amount_rub=tariff_price,
                currency="RUB",
                log_prefix="CryptoBot, webhook",
            )
        except Exception as e:
            logger.error(f"Партнёрка/реферал (CryptoBot, webhook) ошибка: {e}")

    try:
        if subscription_data:
            expiry_date = subscription_data.get("expiry_date")
            if expiry_date and isinstance(expiry_date, datetime):
                expiry_date_str = format_msk_date(expiry_date)
            else:
                if expiry_date:
                    logger.warning(
                        f"CryptoBot: expiry_date не datetime для {payment_id}: {type(expiry_date)}"
                    )
                else:
                    logger.warning(
                        f"CryptoBot: нет expiry_date в REDACTED_CONFIG_VALUE_data для {payment_id}"
                    )
                expiry_date_str = format_msk_date(
                    datetime.now(timezone.utc) + timedelta(days=days)
                )
                logger.warning(f"CryptoBot: fallback дата окончания для {payment_id}")

            remnawave_traffic_info = subscription_data.get("remnawave_traffic_info")
            traffic_info_text = ""
            if remnawave_traffic_info:
                added_gb = remnawave_traffic_info.get("added_gb")
                if added_gb:
                    traffic_info_text = f"\n\n📊 Трафик: добавлено {added_gb} GB"

            tpl = (app_conf.get("text_payment_success") or "").replace("{sub_link}", "")
            success_message = tpl.format(days=days, expiry_date=expiry_date_str) + traffic_info_text

            await bot.send_message(
                paid_user_id,
                success_message,
                reply_markup=keyboards.get_success_with_referral_keyboard(),
            )
            logger.info(f"CryptoBot: уведомление об оплате отправлено user={paid_user_id}")
        else:
            await _notify_payment_grant_failed(paid_user_id)
            logger.warning(f"CryptoBot: подписка не выдана для {payment_id}, уведомление об ошибке")
    except Exception as e:
        logger.error(
            f"CryptoBot: ошибка уведомления пользователю {paid_user_id}: {e}",
            exc_info=True,
        )
        if subscription_data:
            try:
                await bot.send_message(
                    paid_user_id,
                    f"✅ Платеж успешно обработан! Подписка продлена на {days} дней.",
                    reply_markup=keyboards.get_back_to_main_keyboard(),
                )
            except Exception as e2:
                logger.error(f"CryptoBot: не удалось отправить базовое сообщение: {e2}")

async def auto_check_payment_status(payment_id: str, user_id: int, payment_metadata: dict):
    logger.info(f"[AUTO_CHECK] Функция auto_check_payment_status вызвана для платежа {payment_id}, пользователя {user_id}, metadata: {payment_metadata}")
    start_time = datetime.now(timezone.utc)
    
    # Определяем тип платежа по ID в начале функции
    payment_type = None
    poll_interval = 10  # Интервал по умолчанию
    
    if payment_id.startswith("YOOMONEY_"):
        payment_type = "YooMoney"
        max_duration = timedelta(minutes=20)  # Увеличиваем время для YooMoney
    elif payment_id.startswith("CRYPTO_"):
        payment_type = "CryptoBot"
        max_duration = timedelta(minutes=60)
        poll_interval = 10  # не используется: CryptoBot — только webhook
    elif payment_id.startswith("TGSTAR_"):
        payment_type = "TG Star"
        max_duration = timedelta(minutes=4)
    elif payment_id.startswith("PLATEGA_"):
        payment_type = "Platega"
        max_duration = timedelta(minutes=15)
    else:
        payment_type = "YooKassa"
        max_duration = timedelta(minutes=15)
    
    logger.info(f"Запуск автопроверки для платежа {payment_id}, пользователя {user_id}.")
    logger.info(f"Автопроверка: Платеж {payment_id} - {payment_type}")

    try:
        iteration = 0
        while datetime.now(timezone.utc) - start_time < max_duration:
            iteration += 1
            elapsed = (datetime.now(timezone.utc) - start_time).total_seconds()
            logger.info(f"Автопроверка {payment_id}: итерация {iteration}, прошло {elapsed:.1f} сек, тип: {payment_type}")
            
            db_payment_info = await db_helpers.get_payment(payment_id)
            if not db_payment_info:
                logger.warning(f"Автопроверка: Платеж {payment_id} не найден в БД. Остановка.")
                return
            if db_payment_info[4] != "pending":
                logger.info(f"Автопроверка: Платеж {payment_id} больше не 'pending' (статус: {db_payment_info[4]}). Остановка.")
                return

            # Проверяем статус платежа в зависимости от типа
            if payment_type == "YooMoney":
                # Для YooMoney НЕ используем автопроверку - платежи обрабатываются через webhook
                logger.info(f"Автопроверка: Платеж {payment_id} - YooMoney, автопроверка отключена (webhook)")
                return
            elif payment_type == "YooKassa":
                # Для YooKassa НЕ используем автопроверку - платежи обрабатываются через webhook
                logger.info(f"Автопроверка: Платеж {payment_id} - YooKassa, автопроверка отключена (webhook)")
                return
            elif payment_type == "Platega":
                # Для Platega НЕ используем автопроверку - платежи обрабатываются через webhook
                logger.info(f"Автопроверка: Платеж {payment_id} - Platega, автопроверка отключена (webhook)")
                return
                    
            elif payment_type == "CryptoBot":
                logger.info(
                    f"Автопроверка: {payment_id} — CryptoBot обрабатывается только через webhook, polling отключён"
                )
                return

            elif payment_type == "TG Star":
                # Для TG Star пока просто ждем (можно добавить проверку через API)
                logger.info(f"Автопроверка: Платеж {payment_id} - TG Star, ожидание...")
                await asyncio.sleep(20)  # Увеличиваем интервал для TG Star
                continue
                
            await asyncio.sleep(poll_interval)
        
        logger.warning(f"Автопроверка: Таймаут для платежа {payment_id}. Остался 'pending'.")
    except Exception as e:
        logger.error(f"Автопроверка: критическая ошибка для платежа {payment_id}: {e}", exc_info=True)
    finally:
        if payment_id in active_payment_checkers: 
            del active_payment_checkers[payment_id]
            logger.info(f"Автопроверка: задача для платежа {payment_id} удалена из active_payment_checkers")
        logger.info(f"Автопроверка для платежа {payment_id} завершена.")

def _promo_traffic_gb(redeem: dict) -> int:
    try:
        gb = int((redeem or {}).get('traffic_gb') or 0)
    except (TypeError, ValueError):
        return 0
    return gb if gb > 0 else 0


def _promo_success_text(code: str, days, expiry, traffic_gb: int) -> str:
    expiry_fmt = format_msk_date(expiry)
    if traffic_gb > 0:
        from src.text_setting_vars import DEFAULT_TEXT_PROMO_CODE_SUCCESS_GB
        tpl = app_conf.get('text_promo_code_successgb', DEFAULT_TEXT_PROMO_CODE_SUCCESS_GB)
        try:
            return tpl.format(code=code, days=days, gb=traffic_gb, expiry_date=expiry_fmt)
        except (KeyError, ValueError):
            return (
                f'✅ Промокод <b>{code}</b> активирован! '
                f'+{days} дн., +{traffic_gb} GB, до {expiry_fmt}'
            )
    return app_conf.get('text_promo_code_success').format(
        code=code, days=days, expiry_date=expiry_fmt
    )


async def _grant_promo_subscription(user_id: int, days_to_add: int, traffic_gb: int):
    """0 ГБ — только дни, сквад и лимит трафика прежние. ГБ > 0 — дни, лимит и сквад продления."""
    limit_ip = await _resolve_limit_ip_for_user(user_id)
    kwargs = {
        'is_trial': False,
        'limit_ip': limit_ip,
        'reset_traffic_on_renewal': False,
    }
    if traffic_gb > 0:
        kwargs['traffic_gb_to_add'] = traffic_gb
        kwargs['apply_default_squad'] = True
    return await grant_subscription(user_id, days_to_add, **kwargs)


@dp.callback_query(F.data == "activate_promo_code_prompt")
async def cq_activate_promo_code_prompt(query: CallbackQuery, state: FSMContext):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
        
    await query.message.edit_text(app_conf.get('text_promo_code_prompt'), reply_markup=keyboards.get_back_to_main_keyboard())
    await state.set_state(PromoCodeActivation.waiting_for_code)
    await query.answer()

@dp.message(PromoCodeActivation.waiting_for_code)
async def process_promo_code_activation(message: Message, state: FSMContext):
    # Проверяем блокировку
    if await check_user_blocked(message.from_user.id):
        await state.clear()
        await send_blocked_message(message.from_user.id)
        return
        
    await state.clear()
    code = message.text.strip().upper()
    redeem = await db_helpers.redeem_promo_code(code, message.from_user.id)
    if not redeem.get('ok'):
        reason = redeem.get('error')
        if reason in ('not_found',):
            return await message.answer(app_conf.get('text_promo_code_invalid'), reply_markup=keyboards.get_back_to_main_keyboard())
        if reason in ('inactive', 'limit_reached', 'already_used_by_user'):
            return await message.answer(app_conf.get('text_promo_code_already_used'), reply_markup=keyboards.get_back_to_main_keyboard())
        return await message.answer(app_conf.get('text_error_general'), reply_markup=keyboards.get_back_to_main_keyboard())

    days_to_add = redeem.get('days') or app_conf.get('promo_code_REDACTED_CONFIG_VALUE_days', 30)
    try:
        days_to_add = int(days_to_add)
    except (TypeError, ValueError):
        days_to_add = 30
    traffic_gb = _promo_traffic_gb(redeem)
    subscription_data = await _grant_promo_subscription(message.from_user.id, days_to_add, traffic_gb)

    if subscription_data:
        # Отдельной фиксации не требуется — redeem уже учёл использование и лимиты
        await message.answer(
            _promo_success_text(code, days_to_add, subscription_data['expiry_date'], traffic_gb),
            reply_markup=keyboards.get_back_to_main_keyboard()
        )
        await show_main_menu(message)
    else:
        await message.answer(app_conf.get('text_error_creating_user'), reply_markup=keyboards.get_back_to_main_keyboard())

@dp.callback_query(F.data.startswith("check_payment_"))
async def cq_check_payment(query: CallbackQuery):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
        
    payment_id = query.data.split("_")[2]
    await query.answer(app_conf.get('text_payment_checking'), show_alert=False)

    payment_db_data = await db_helpers.get_payment(payment_id)
    payment_metadata_from_db = json.loads(payment_db_data[6]) if payment_db_data and payment_db_data[6] else None

    try:
        from src.pay import find_yookassa_payment, get_site_yookassa_credentials_from_env
        site_shop, site_secret = get_site_yookassa_credentials_from_env()
        payment_info_yk = await find_yookassa_payment(
            payment_id,
            metadata=payment_metadata_from_db,
            bot_shop_id=app_conf.get('yookassa_shop_id', '') or '',
            bot_secret_key=app_conf.get('yookassa_secret_key', '') or '',
            site_shop_id=site_shop,
            site_secret_key=site_secret,
            timeout=10.0,
        )
    except asyncio.TimeoutError:
        logger.error(f"Таймаут при запросе статуса платежа YooKassa {payment_id}")
        await safe_answer_callback(query, app_conf.get('text_error_general', 'Произошла ошибка') + " Сервис временно недоступен. Попробуйте позже.", show_alert=True)
        return
    except Exception as e:
        logger.error(f"Ошибка ручного запроса Yookassa для {payment_id}: {e}")
        await safe_answer_callback(query, app_conf.get('text_error_general', 'Произошла ошибка') + " Попробуйте позже.", show_alert=True)
        return

    if not payment_info_yk:
        return await query.message.edit_text(app_conf.get('text_payment_not_found'), reply_markup=keyboards.get_back_to_main_keyboard())

    if payment_info_yk.status == "succeeded":
        await process_successful_payment(query.from_user.id, payment_id, payment_metadata_from_db)
    elif payment_info_yk.status == "pending":
        await query.answer(app_conf.get('text_payment_pending'), show_alert=True) 
    elif payment_info_yk.status in ["canceled", "failed"]:
        await db_helpers.update_payment_status(payment_id, "canceled")
        await query.message.edit_text(app_conf.get('text_payment_canceled_or_failed'), reply_markup=keyboards.get_back_to_main_keyboard())


_APP_ONLY_GUARDED_PREFIXES = (
    'renew_choose_',
    'renew_pick_tariff_',
    'renew_platega_method_',
    'renew_tariff_',
    'renew_increase_limit_',
    'renew_limit_',
    'traffic_renewal_choose_',
    'traffic_renewal_tariff_',
)


def _is_app_only_guarded_callback(query: CallbackQuery) -> bool:
    data = query.data or ''
    return (
        str(app_conf.get('payment_app_only_enabled', '0')) == '1'
        and data.startswith(_APP_ONLY_GUARDED_PREFIXES)
    )


# Должен быть зарегистрирован раньше всех обработчиков продления и докупки GB.
@dp.callback_query(_is_app_only_guarded_callback)
async def cq_payment_app_only_guard(query: CallbackQuery):
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
    await _render_renew_app_only(query)


@dp.callback_query(F.data.startswith("renew_tariff_yookassa_"))
async def cq_renew_tariff_yookassa(query: CallbackQuery):
    """Обрабатывает нажатие на конкретный тариф для оплаты через YooKassa."""
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
        
    try:
        # Извлекаем ID тарифа из callback_data (например, из "renew_tariff_yookassa_1")
        tariff_id = int(query.data.split("_")[-1])
        tariff = await db_helpers.get_tariff_by_id(tariff_id)

        if not tariff:
            await query.answer("Ошибка: тариф не найден.", show_alert=True)
            logger.warning(f"Не найден тариф с ID {tariff_id} для пользователя {query.from_user.id}")
            return
    except (ValueError, IndexError):
        logger.error(f"Неверный формат callback_data для YooKassa: {query.data}")
        await query.answer("Ошибка в параметрах кнопки.", show_alert=True)
        return

    if not await _guard_renew_pay(query, tariff, 'yookassa'):
        return

    user_id = query.from_user.id
    idempotence_key = str(py_uuid.uuid4())
    
    days = tariff['days']
    price = float(tariff['price'])
    price, rd_extra = await _renewal_charge(user_id, price, idempotence_key)
    currency = tariff['currency']

    last_sub = await db_helpers.get_last_subscription(user_id)
    current_uuid = last_sub['xui_client_uuid'] if last_sub else None
    current_server_id = last_sub['current_server_id'] if last_sub else None

    payment_metadata = {
        "telegram_user_id": user_id, "REDACTED_CONFIG_VALUE_days": days,
        "price": price, "limit_ip": tariff.get('limit_ip', 0),
        "tariff_id": tariff_id,
        "registration_type": "bot",  # симметрично с website (там "site")
        "yookassa_shop_id": app_conf.get('yookassa_shop_id', '') or '',
        "bot_payment_uuid": idempotence_key, "is_renewal": bool(last_sub),
        "current_uuid": current_uuid, "current_server_id": current_server_id
    }
    payment_metadata.update(rd_extra)

    email_domain = 'gmail.com'
    email = f"tg{user_id}@{email_domain}"

    # Флаг только СБП
    is_sbp_only = app_conf.get('yookassa_sbp_only', '0') == '1'

    builder = PaymentRequestBuilder()
    builder.set_amount({"value": f"{price:.2f}", "currency": currency}) \
        .set_capture(True) \
        .set_confirmation({"type": "redirect", "return_url": f"https://t.me/{(await bot.get_me()).username}"}) \
        .set_description(f"Оплата подписки: {tariff['name']}") \
        .set_metadata(payment_metadata) \
        .set_receipt({
            "customer": {"email": email},
            "items": [{
                "description": f"Подписка ({tariff['name']})",
                "quantity": "1.00",
                "amount": {"value": f"{price:.2f}", "currency": currency},
                "vat_code": 1,  # 1 = НДС не облагается
                "payment_mode": "full_payment",
                "payment_subject": "service"
            }]
        })

    # Применяем только СБП, если включено
    if is_sbp_only:
        try:
            builder.set_payment_method_data({"type": "sbp"})
        except Exception:
            pass
    
    try:
        from src.pay import create_yookassa_payment_api
        bot_shop = app_conf.get('yookassa_shop_id', '') or ''
        bot_secret = app_conf.get('yookassa_secret_key', '') or ''
        payment_response = await create_yookassa_payment_api(
            bot_shop,
            bot_secret,
            builder.build(),
            idempotence_key,
            timeout=5.0,
        )
        if payment_response and payment_response.confirmation and payment_response.confirmation.confirmation_url:
            yk_payment_id = payment_response.id
            await db_helpers.add_payment(
                payment_id=yk_payment_id, telegram_id=user_id, amount=price,
                currency=currency, metadata_json=json.dumps(payment_metadata)
            )
            price_str = int(price) if price == int(price) else f"{price:.2f}"
            limit_ip = int(tariff.get('limit_ip', 0) or 0)
            limit_ip_display = "∞" if limit_ip == 0 else str(limit_ip)
            description_text = ""
            if tariff.get('description') and tariff['description'].strip():
                description_text = f"\n{tariff['description'].strip()}\n"
            
            # Обновляем сообщение, показывая кнопку оплаты
            await query.message.edit_text(
                txt_payment_renewal(days, limit_ip_display, price_str, currency, description_text),
                reply_markup=keyboards.get_payment_keyboard(
                    payment_id=yk_payment_id, 
                    payment_url=payment_response.confirmation.confirmation_url
                ),
                disable_web_page_preview=True,
                parse_mode="HTML"
            )
            
            # YooKassa теперь использует только webhook, polling не нужен
            logger.info(f"YooKassa: создан платеж {yk_payment_id} для пользователя {user_id}. Ожидаем webhook.")
        else:
            raise Exception("В ответе от YooKassa нет ссылки на оплату")
    except asyncio.TimeoutError:
        logger.error(f"Таймаут при создании платежа YooKassa для user {user_id}")
        await query.message.edit_text(
            "⏰ Сервис оплаты временно недоступен. Пожалуйста, попробуйте позже или выберите другой способ оплаты.", 
            reply_markup=keyboards.get_back_to_main_keyboard()
        )
        await safe_answer_callback(query)
    except Exception as e:
        error_msg = str(e).lower()
        logger.error(f"Ошибка создания платежа YooKassa для user {user_id}: {e}")
        
        # Более понятное сообщение для пользователя
        if 'timeout' in error_msg or 'connection' in error_msg or 'network' in error_msg:
            user_message = "⏰ Сервис оплаты временно недоступен. Пожалуйста, попробуйте позже или выберите другой способ оплаты."
        else:
            user_message = app_conf.get('text_error_general', "Произошла ошибка, попробуйте позже.")
        
        await query.message.edit_text(
            user_message, 
            reply_markup=keyboards.get_back_to_main_keyboard()
        )
        await safe_answer_callback(query)

# --- Продление подписки: шаг 1 — выбор тарифа ---
@dp.callback_query(F.data == "renew_choose_payment")
async def cq_renew_choose_payment(query: CallbackQuery):
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
    await _render_renew_tariff_list(query)


@dp.callback_query(F.data.startswith("renew_pick_tariff_"))
async def cq_renew_pick_tariff(query: CallbackQuery):
    """Шаг 2 — способы оплаты для выбранного тарифа."""
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
    try:
        tariff_id = int(query.data.replace("renew_pick_tariff_", "", 1))
    except ValueError:
        await query.answer("Ошибка параметров.", show_alert=True)
        return
    await _render_renew_payment_methods_for_tariff(query, tariff_id)

@dp.callback_query(F.data == "renew_choose_platega")
async def cq_renew_choose_platega(query: CallbackQuery):
    """Legacy: старый «Platega → тарифы» → список тарифов."""
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
    await _render_renew_tariff_list(query)


# Обратная совместимость: старые callback_data renew_platega_method_X → редирект к выбору тарифа Platega
@dp.callback_query(F.data.startswith("renew_platega_method_"))
async def cq_renew_platega_method_legacy(query: CallbackQuery):
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
    await cq_renew_choose_platega(query)

@dp.callback_query(F.data.startswith("renew_tariff_platega_"))
async def cq_renew_tariff_platega(query: CallbackQuery):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return

    try:
        # Формат: renew_tariff_platega_{tariff_id}
        # (поддерживается также старый: renew_tariff_platega_{method_id}_{tariff_id} — берём последний компонент)
        parts = query.data.split("_")
        tariff_id = int(parts[-1])

        tariff = await db_helpers.get_tariff_by_id(tariff_id)
        if not tariff:
            await query.answer("Тариф не найден.", show_alert=True)
            return
    except Exception as e:
        logger.error(f"Ошибка парсинга callback_data для Platega: {e}, data: {query.data}")
        await query.answer("Ошибка параметров.", show_alert=True)
        return

    if not await _guard_renew_pay(query, tariff, 'platega'):
        return

    # Разрешаем только тарифы Platega/both/all
    method_ok = ('platega', 'both', 'all', None)
    if tariff.get('payment_method') not in method_ok:
        await query.answer("Этот тариф недоступен для Platega.", show_alert=True)
        return

    user_id = query.from_user.id
    days = int(tariff['days'])
    try:
        price = float(tariff['price'])
    except Exception:
        price = float(app_conf.get('REDACTED_CONFIG_VALUE_price', 0))
    currency = tariff.get('currency') or app_conf.get('REDACTED_CONFIG_VALUE_currency', 'RUB')

    merchant_id = app_conf.get('platega_merchant_id')
    api_secret = app_conf.get('platega_api_secret')
    if not merchant_id or not api_secret:
        await query.message.edit_text("Platega: не настроены MerchantId или Secret в настройках.", reply_markup=keyboards.get_back_to_main_keyboard())
        await query.answer()
        return

    consume_id = f"PLATEGA_{user_id}_{tariff_id}_{py_uuid.uuid4()}"
    price, rd_extra = await _renewal_charge(user_id, price, consume_id)

    limit_ip = int(tariff.get('limit_ip') or app_conf.get('REDACTED_CONFIG_VALUE_limit_ip', 0))

    payment_metadata = {
        "telegram_user_id": user_id,
        "REDACTED_CONFIG_VALUE_days": days,
        "price": price,
        "limit_ip": limit_ip,
        "tariff_id": tariff_id,
        "registration_type": "bot",
        "cms_name": "platega",
    }
    payment_metadata.update(rd_extra)

    bot_username = (await bot.get_me()).username
    return_url = f"https://t.me/{bot_username}"
    failed_url = f"https://t.me/{bot_username}"

    # v2: метод выбирает плательщик на странице Platega; transactionId генерирует Platega.
    from src.pay.platega import PLATEGA_V2_PATH, build_platega_v2_body, platega_request

    payload = await build_platega_v2_body(
        amount=price,
        currency=currency,
        description=f"Оплата подписки: {tariff['name']}",
        return_url=return_url,
        failed_url=failed_url,
        payload_meta=payment_metadata,
        user_id=user_id,
    )

    logger.info(f"Platega v2: создание платежа для пользователя {user_id}, тариф {tariff_id}")

    try:
        data = await platega_request(
            "POST",
            PLATEGA_V2_PATH,
            timeout=20,
            headers={
                "Content-Type": "application/json",
                "X-MerchantId": str(merchant_id),
                "X-Secret": str(api_secret),
            },
            json_body=payload,
        )
    except Exception as e:
        logger.error(f"Platega v2: ошибка создания транзакции: {e}")
        await query.message.edit_text(app_conf.get('text_error_general', 'Произошла ошибка, попробуйте позже.'), reply_markup=keyboards.get_back_to_main_keyboard())
        await query.answer()
        return

    tx_id = data.get('transactionId') or data.get('id')
    redirect_url = data.get('url') or data.get('redirect') or data.get('paymentLink')
    if not tx_id or not redirect_url:
        logger.error(f"Platega v2: неполный ответ: {data}")
        await query.message.edit_text(app_conf.get('text_error_general', 'Не удалось получить ссылку оплаты.'), reply_markup=keyboards.get_back_to_main_keyboard())
        await query.answer()
        return

    payment_id = f"PLATEGA_{tx_id}"

    try:
        await db_helpers.add_payment(payment_id, user_id, float(price), currency, json.dumps(payment_metadata, ensure_ascii=False))
    except Exception as e:
        logger.error(f"Platega: не удалось сохранить платеж в БД: {e}")

    # Кнопка оплатить (текст/стиль из реестра btn_payment_pay_link)
    kbd = InlineKeyboardMarkup(inline_keyboard=[
        [btn('btn_payment_pay_link', url=redirect_url)],
        [btn('btn_back_to_main', callback_data='back_to_main')]
    ])
    try:
        price_val = float(price)
        price_str = int(price_val) if price_val.is_integer() else price_val
    except Exception:
        price_str = price
    limit_ip_display = "∞" if limit_ip == 0 else str(limit_ip)
    description_text = ""
    if tariff.get('description') and tariff['description'].strip():
        description_text = f"\n{tariff['description'].strip()}\n"
    
    await query.message.edit_text(
        txt_payment_renewal(days, limit_ip_display, price_str, currency, description_text),
        reply_markup=kbd,
        parse_mode="HTML",
        disable_web_page_preview=True
    )

    # Platega теперь использует только webhook, polling не нужен
    logger.info(f"Platega: создан платеж {payment_id} для пользователя {user_id}. Ожидаем webhook.")
    await query.answer()


@dp.callback_query(F.data.startswith("renew_tariff_paydex_"))
async def cq_renew_tariff_paydex(query: CallbackQuery):
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
    try:
        tariff_id = int(query.data.split("_")[-1])
        tariff = await db_helpers.get_tariff_by_id(tariff_id)
        if not tariff:
            await query.answer("Тариф не найден.", show_alert=True)
            return
    except Exception as e:
        logger.error(f"Paydex: парсинг callback {query.data}: {e}")
        await query.answer("Ошибка параметров.", show_alert=True)
        return

    if not await _guard_renew_pay(query, tariff, 'paydex'):
        return
    from payment_methods import tariff_allows_payment_methods
    if 'paydex' not in tariff_allows_payment_methods(tariff.get('payment_method'), ['paydex']):
        await query.answer("Этот тариф недоступен для Paydex.", show_alert=True)
        return

    user_id = query.from_user.id
    days = int(tariff['days'])
    try:
        price = float(tariff['price'])
    except Exception:
        price = float(app_conf.get('REDACTED_CONFIG_VALUE_price', 0))

    secret_key = (app_conf.get('paydex_secret_key') or '').strip()
    if not secret_key:
        await query.message.edit_text(
            "Paydex: не задан секретный ключ в настройках.",
            reply_markup=keyboards.get_back_to_main_keyboard(),
        )
        await query.answer()
        return

    payment_id = f"PAYDEX_{py_uuid.uuid4()}"
    price, rd_extra = await _renewal_charge(user_id, price, payment_id)
    limit_ip = int(tariff.get('limit_ip') or app_conf.get('REDACTED_CONFIG_VALUE_limit_ip', 0))
    from src.pay.paydex import create_paydex_payment_shared

    bot_username = (await bot.get_me()).username
    result = await create_paydex_payment_shared(
        secret_key,
        amount=price,
        tariff=tariff,
        user_id=user_id,
        return_url=f"https://t.me/{bot_username}",
        registration_type="bot",
        payment_id=payment_id,
        subscription_days=days,
        limit_ip=limit_ip,
        **rd_extra,
    )
    if not result:
        await query.message.edit_text(
            app_conf.get('text_error_general', 'Произошла ошибка, попробуйте позже.'),
            reply_markup=keyboards.get_back_to_main_keyboard(),
        )
        await query.answer()
        return

    _payment_id, redirect_url = result
    kbd = InlineKeyboardMarkup(inline_keyboard=[
        [btn('btn_payment_pay_link', url=redirect_url)],
        [btn('btn_back_to_main', callback_data='back_to_main')],
    ])
    try:
        price_val = float(price)
        price_str = int(price_val) if price_val.is_integer() else price_val
    except Exception:
        price_str = price
    limit_ip_display = "∞" if limit_ip == 0 else str(limit_ip)
    description_text = ""
    if tariff.get('description') and str(tariff['description']).strip():
        description_text = f"\n{str(tariff['description']).strip()}\n"
    currency = tariff.get('currency') or app_conf.get('REDACTED_CONFIG_VALUE_currency', 'RUB')
    await query.message.edit_text(
        txt_payment_renewal(days, limit_ip_display, price_str, currency, description_text),
        reply_markup=kbd,
        parse_mode="HTML",
        disable_web_page_preview=True,
    )
    logger.info(f"Paydex: создан платеж {_payment_id} для пользователя {user_id}. Ожидаем webhook.")
    await query.answer()


@dp.callback_query(F.data.startswith("renew_tariff_wata2_"))
async def cq_renew_tariff_wata2(query: CallbackQuery):
    await _cq_renew_tariff_wata_channel(query, "wata2")


@dp.callback_query(F.data.startswith("renew_tariff_wata_"))
async def cq_renew_tariff_wata(query: CallbackQuery):
    if (query.data or "").startswith("renew_tariff_wata2_"):
        return
    await _cq_renew_tariff_wata_channel(query, "wata")


async def _cq_renew_tariff_wata_channel(query: CallbackQuery, channel: str):
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return

    from payment_methods import tariff_allows_payment_methods
    from src.pay.wata import get_wata_creds, resolve_wata_channel

    ch = resolve_wata_channel(channel)
    try:
        parts = query.data.split("_")
        tariff_id = int(parts[-1])
        tariff = await db_helpers.get_tariff_by_id(tariff_id)
        if not tariff:
            await query.answer("Тариф не найден.", show_alert=True)
            return
    except Exception as e:
        logger.error(f"{ch['label']}: парсинг callback {query.data}: {e}")
        await query.answer("Ошибка параметров.", show_alert=True)
        return

    if not await _guard_renew_pay(query, tariff, channel):
        return

    if channel not in tariff_allows_payment_methods(tariff.get("payment_method"), [channel]):
        await query.answer("Этот тариф недоступен для Wata.", show_alert=True)
        return

    user_id = query.from_user.id
    days = int(tariff["days"])
    try:
        price = float(tariff["price"])
    except Exception:
        price = float(app_conf.get("REDACTED_CONFIG_VALUE_price", 0))
    currency = tariff.get("currency") or app_conf.get("REDACTED_CONFIG_VALUE_currency", "RUB")

    access_token, terminal_public_id = get_wata_creds(channel)

    if not access_token:
        await query.message.edit_text(
            f"{ch['label']}: не задан Access Token.",
            reply_markup=keyboards.get_back_to_main_keyboard(),
        )
        await query.answer()
        return

    limit_ip = int(tariff.get("limit_ip") or app_conf.get("REDACTED_CONFIG_VALUE_limit_ip", 0))

    payment_id = f"{ch['id_prefix']}{py_uuid.uuid4()}"
    price, rd_extra = await _renewal_charge(user_id, price, payment_id)

    payment_metadata = {
        "telegram_user_id": user_id,
        "REDACTED_CONFIG_VALUE_days": days,
        "price": price,
        "limit_ip": limit_ip,
        "tariff_id": tariff_id,
        "registration_type": "bot",
        "cms_name": ch["cms_name"],
        "payment_method": ch["label"],
    }
    payment_metadata.update(rd_extra)

    bot_username = (await bot.get_me()).username
    return_url = f"https://t.me/{bot_username}"
    extra = wata_link_extra(channel, terminal_public_id)

    logger.info(
        f"{ch['label']}: создание ссылки user={user_id} tariff={tariff_id} payment_id={payment_id}"
    )

    result = await create_wata_payment_link(
        access_token,
        amount=price,
        currency=currency,
        order_id=payment_id,
        description=f"Оплата подписки: {tariff['name']}",
        link_type="OneTime",
        success_redirect_url=return_url,
        fail_redirect_url=return_url,
        extra_json=extra,
    )

    if not result.get("ok"):
        err = result.get("error") or "unknown"
        logger.error(f"{ch['label']}: create link failed: {err}")
        await query.message.edit_text(
            app_conf.get("text_error_general", "Произошла ошибка, попробуйте позже."),
            reply_markup=keyboards.get_back_to_main_keyboard(),
        )
        await query.answer()
        return

    pay_url = result.get("url")
    if not pay_url:
        await query.message.edit_text(
            app_conf.get("text_error_general", "Не удалось получить ссылку оплаты."),
            reply_markup=keyboards.get_back_to_main_keyboard(),
        )
        await query.answer()
        return

    try:
        await db_helpers.add_payment(
            payment_id,
            user_id,
            float(price),
            currency,
            json.dumps(payment_metadata, ensure_ascii=False),
        )
    except Exception as e:
        logger.error(f"{ch['label']}: не удалось сохранить платеж в БД: {e}")

    kbd = InlineKeyboardMarkup(
        inline_keyboard=[
            [btn('btn_payment_pay_link', url=pay_url)],
            [btn("btn_back_to_main", callback_data="back_to_main")],
        ]
    )
    try:
        price_val = float(price)
        price_str = int(price_val) if price_val.is_integer() else price_val
    except Exception:
        price_str = price
    limit_ip_display = "∞" if limit_ip == 0 else str(limit_ip)
    description_text = ""
    if tariff.get("description") and str(tariff["description"]).strip():
        description_text = f"\n{str(tariff['description']).strip()}\n"

    await query.message.edit_text(
        txt_payment_renewal(days, limit_ip_display, price_str, currency, description_text),
        reply_markup=kbd,
        parse_mode="HTML",
        disable_web_page_preview=True,
    )
    logger.info(f"{ch['label']}: платеж {payment_id} для пользователя {user_id}, ожидаем webhook.")
    await query.answer()


@dp.callback_query(F.data == "renew_choose_manual")
async def cq_renew_choose_manual(query: CallbackQuery):
    """Legacy: ручная оплата без тарифа → список тарифов."""
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
    await _render_renew_tariff_list(query)


@dp.callback_query(F.data.startswith("renew_tariff_manual_"))
async def cq_renew_tariff_manual(query: CallbackQuery):
    """CloudTips / ручной перевод после выбора тарифа."""
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
    try:
        tariff_id = int(query.data.replace("renew_tariff_manual_", "", 1))
    except ValueError:
        await query.answer("Ошибка параметров.", show_alert=True)
        return

    tariff = await db_helpers.get_tariff_by_id(tariff_id)
    if not tariff:
        await query.answer("Тариф не найден.", show_alert=True)
        await _render_renew_tariff_list(query)
        return

    if not await _guard_renew_pay(query, tariff, 'manual'):
        return

    uid = query.from_user.id
    link30 = app_conf.get('manual_transfer_link_30')
    link60 = app_conf.get('manual_transfer_link_60')
    link90 = app_conf.get('manual_transfer_link_90')
    text = (
        "💸 Оплата CloudTips\n\n"
        f"Тариф: <b>{tariff['name']}</b>\n\n"
        "Скопируйте и вставьте <b>ваш ID</b> в комментарий к оплате, чтобы мы могли быстро продлить подписку.\n\n"
        f"<blockquote>Ваш ID: <code>{uid}</code></blockquote>\n\n"
        "Выберите один из вариантов оплаты ниже:"
    )
    kb_rows = []
    if link30:
        kb_rows.append([btn('btn_renew_30', url=link30)])
    if link60:
        kb_rows.append([btn('btn_renew_60', url=link60)])
    if link90:
        kb_rows.append([btn('btn_renew_90', url=link90)])
    kb_rows.append([btn('btn_i_paid', callback_data="manual_i_paid")])
    kb_rows.append([btn('btn_back', callback_data=f'renew_pick_tariff_{tariff_id}')])
    await query.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows), parse_mode='HTML')
    await query.answer()

@dp.callback_query(F.data == "manual_i_paid")
async def cq_manual_i_paid(query: CallbackQuery):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
    user_id = query.from_user.id
    username = query.from_user.username or "без username"
    support_link = app_conf.get('support_link')
    # Сообщение пользователю
    msg = (
        "✅ Заявка принята!\n\n"
        "Ожидайте продления в течение 30 минут.\n"
        + (f"Если продление не произошло — обратитесь в поддержку: {support_link}" if support_link else "Если продление не произошло — обратитесь в поддержку.")
    )
    try:
        await query.message.edit_text(msg, reply_markup=keyboards.get_back_to_main_keyboard())
    except Exception:
        await bot.send_message(user_id, msg, reply_markup=keyboards.get_back_to_main_keyboard())
    await query.answer()

    # Уведомление администраторам
    admin_ids = []
    admins_str = app_conf.get('admin_ids')
    if admins_str:
        try:
            admin_ids = [int(x.strip()) for x in admins_str.split(',') if x.strip().isdigit()]
        except Exception:
            admin_ids = []
    # Фоллбэк: один получатель из настроек бэкапа (если admin_ids не задан)
    if not admin_ids:
        try:
            async with db_helpers.get_db_connection_safe() as db:
                async with db.execute("SELECT admin_telegram_id FROM backup_settings LIMIT 1") as cur:
                    row = await cur.fetchone()
                    if row and row[0]:
                        try:
                            admin_ids = [int(str(row[0]).strip())]
                        except Exception:
                            admin_ids = []
        except Exception as _e:
            logger.warning(f"manual_i_paid: не удалось получить admin из backup_settings: {_e}")

    admin_text = txt_admin_manual_payment_notify(user_id, username)
    if not admin_ids:
        logger.warning("manual_i_paid: список админов пуст — уведомление никому не отправлено")
    else:
        for aid in admin_ids:
            try:
                await bot.send_message(aid, admin_text, disable_web_page_preview=True)
            except Exception as send_err:
                logger.warning(f"manual_i_paid: не удалось отправить админу {aid}: {send_err}")

# --- Продление подписки: сначала тариф, затем способ оплаты ---

# Методы, которые создают платёж за тариф (не «код» и не служебные кнопки).
_RENEW_PAY_METHODS = frozenset({
    'yookassa', 'platega', 'paydex', 'wata', 'wata2', 'yoomoney', 'tgstar', 'cryptobot', 'manual',
})


def _bot_enabled_pay_methods() -> list[str]:
    """Включённые способы оплаты бота (без promo)."""
    from payment_methods import get_ordered_payment_methods
    return [m for m in get_ordered_payment_methods('bot') if m in _RENEW_PAY_METHODS]


def _tariff_is_active(tariff) -> bool:
    if not tariff:
        return False
    try:
        return int(tariff.get('is_active') or 0) == 1
    except (TypeError, ValueError):
        return str(tariff.get('is_active') or '').strip().lower() in ('1', 'true', 'yes', 'on')


async def _guard_bot_pay_method(query: CallbackQuery, method_id: str) -> bool:
    """False — способ выключен (алерт уже показан)."""
    from payment_methods import is_payment_method_available
    if is_payment_method_available(method_id):
        return True
    await query.answer("Этот способ оплаты больше недоступен.", show_alert=True)
    return False


async def _guard_renew_pay(query: CallbackQuery, tariff, method_id: str) -> bool:
    """Старая кнопка: выключенный тариф, чужой лимит или метод — не создаём платёж."""
    if not _tariff_is_active(tariff):
        await query.answer("Тариф больше недоступен.", show_alert=True)
        return False
    try:
        tid = int(tariff['id'])
    except (TypeError, ValueError, KeyError):
        await query.answer("Тариф недоступен.", show_alert=True)
        return False
    visible, _, _ = await _renew_visible_merged_tariffs(query.from_user.id)
    if not _find_merged_tariff_group(visible, tid):
        await query.answer("Этот тариф недоступен для вашего лимита устройств.", show_alert=True)
        return False
    return await _guard_bot_pay_method(query, method_id)


def _bot_tariff_allows_methods(tariff: dict, methods: list[str]) -> list[str]:
    """Какие из включённых методов подходят тарифу (как website tariff_allows)."""
    from payment_methods import tariff_allows_payment_methods
    return tariff_allows_payment_methods(tariff.get('payment_method'), methods)


def _merge_bot_renew_tariffs(tariffs_list: list, methods: list[str]) -> list[dict]:
    """Как website merge_tariffs: один ряд на (days, limit_ip, price).

    Тарифы без совпадения с включёнными методами отбрасываются.
    Одинаковые по дням/лимиту/цене сливаются; у каждого метода свой tariff_id.
    """
    from collections import OrderedDict

    if not methods:
        return []

    merged: OrderedDict = OrderedDict()
    for t in tariffs_list:
        t_methods = _bot_tariff_allows_methods(t, methods)
        if not t_methods:
            continue
        try:
            tid = int(t['id'])
            key = (
                int(t.get('days') or 0),
                int(t.get('limit_ip') or 0),
                float(t.get('price') or 0),
            )
        except (TypeError, ValueError, KeyError):
            continue
        if key not in merged:
            t_copy = dict(t)
            t_copy['_methods_set'] = set(t_methods)
            t_copy['_ids_by_method'] = {m: tid for m in t_methods}
            merged[key] = t_copy
        else:
            entry = merged[key]
            entry['_methods_set'].update(t_methods)
            for m in t_methods:
                # Первый id для метода сохраняем (как на сайте — одна карточка).
                entry['_ids_by_method'].setdefault(m, tid)

    result = []
    for t in merged.values():
        mm = t.get('_methods_set') or set()
        t['_methods_list'] = [m for m in methods if m in mm]
        result.append(t)
    return result


async def _renew_visible_merged_tariffs(user_id: int) -> tuple[list[dict], int | None, str]:
    """Тарифы для шага 1: фильтр по лимиту + merge по включённым методам."""
    methods = _bot_enabled_pay_methods()
    raw = await db_helpers.get_active_tariffs()
    merged = _merge_bot_renew_tariffs(raw or [], methods)
    ctx = await _user_tariff_limit_context(user_id)
    visible, target_limit, _, hint = await _filter_tariffs_by_user_limit(
        user_id, merged, ctx=ctx,
    )
    try:
        visible.sort(key=lambda t: (float(t.get('price', 0) or 0), int(t.get('days', 0) or 0)))
    except Exception:
        pass
    return visible, target_limit, hint


def _find_merged_tariff_group(merged: list[dict], tariff_id: int) -> dict | None:
    for t in merged:
        ids = set((t.get('_ids_by_method') or {}).values())
        try:
            ids.add(int(t.get('id')))
        except (TypeError, ValueError):
            pass
        if tariff_id in ids:
            return t
    return None


async def _renew_subscription_header(user_id: int) -> str:
    """Блок «осталось X дней / лимит устройств» для экранов продления."""
    active_sub = await db_helpers.get_active_subscription(user_id)
    last_sub = await db_helpers.get_last_subscription(user_id)
    sub_info = active_sub if active_sub else last_sub
    if not sub_info:
        return ""

    expiry_date = sub_info['REDACTED_CONFIG_VALUE_end_date']
    if expiry_date:
        if isinstance(expiry_date, str):
            expiry_date = datetime.fromisoformat(expiry_date)
        if expiry_date.tzinfo is None:
            expiry_date = expiry_date.replace(tzinfo=timezone.utc)

        now_utc = datetime.now(timezone.utc)
        time_diff = expiry_date - now_utc if expiry_date.tzinfo else expiry_date.replace(tzinfo=timezone.utc) - now_utc
        total_seconds = time_diff.total_seconds()
        if total_seconds > 0:
            days_left = time_diff.days
            hours_left = int(time_diff.seconds / 3600)
            minutes_left = int((time_diff.seconds % 3600) / 60)
            if days_left > 0:
                days_text = f"{days_left} дн."
                if hours_left > 0 and days_left < 3:
                    days_text += f" {hours_left} ч."
            elif hours_left > 0:
                days_text = f"{hours_left} ч."
                if minutes_left > 0:
                    days_text += f" {minutes_left} мин."
            elif minutes_left > 0:
                days_text = f"{minutes_left} мин."
            else:
                days_text = "Меньше минуты"
        else:
            days_text = "❌ Истекла"
    else:
        days_text = "❌ Истекла"

    limit_ip = sub_info.get('limit_ip', 0) if isinstance(sub_info, dict) else 0
    limit_ip_display = "∞" if limit_ip == 0 else str(limit_ip)
    header = txt_subscription_time_header(days_text, limit_ip_display)
    try:
        from src.return_discount import quote_display
        q = await quote_display(user_id, 1.0)
        if q.applied:
            header += (
                f"🎁 Скидка <b>{q.percent}%</b> на продление "
                f"(один платёж).\n\n"
            )
    except Exception as e:
        logger.warning(f"return_discount banner {user_id}: {e}")
    return header


async def _renewal_charge(user_id: int, original: float, payment_id: str):
    """Цена продления: атомарно сжигает скидку возвращения на этот вызов платежа."""
    from src.return_discount import consume_for_payment
    q = await consume_for_payment(int(user_id), float(original), str(payment_id))
    return q.amount, q.meta_extra()


async def _renew_secondary_rows(user_id: int) -> list[list]:
    """Служебные кнопки экрана продления: код, история, апгрейд лимита, на главную."""
    out: list[list] = []
    if str(app_conf.get('show_payment_promo_code', '1')) == '1':
        out.append([btn('btn_activate_code', callback_data='activate_promo_code_prompt')])
    out.append([btn('btn_payment_history', callback_data='payment_history')])
    if str(app_conf.get('device_upgrade_enabled', '0')) == '1':
        out.append([btn('btn_device_upgrade', callback_data='device_upgrade_start')])
    out.append([btn('btn_back_to_main', callback_data='back_to_main')])
    return out


def _parse_renew_page_limit(callback_data: str | None) -> int | None:
    """limit_ip из callback renew_limit_{n}, иначе None (стартовая страница)."""
    data = callback_data or ''
    if not data.startswith('renew_limit_'):
        return None
    try:
        return int(data[len('renew_limit_'):])
    except (TypeError, ValueError):
        return None


def _renew_limit_nav_rows(pages: list[int], page_limit: int) -> list[list]:
    """Назад / след лимит устройств — только если линейка из нескольких лимитов."""
    if len(pages) <= 1:
        return []
    try:
        idx = pages.index(page_limit)
    except ValueError:
        idx = 0
    row = []
    if idx > 0:
        row.append(btn('btn_back', callback_data=f'renew_limit_{pages[idx - 1]}'))
    if idx < len(pages) - 1:
        row.append(btn('btn_renew_next_limit', callback_data=f'renew_limit_{pages[idx + 1]}'))
    return [row] if row else []


def _payment_app_only_enabled() -> bool:
    return str(app_conf.get('payment_app_only_enabled', '0')) == '1'


async def _render_renew_app_only(query: CallbackQuery, extra_rows: list[list] | None = None) -> None:
    """«Оплата только через приложение»: вместо тарифов и апгрейда лимита — картинка-пример и текст."""
    from src.texts import DEFAULT_TEXT_PAYMENT_APP_ONLY

    user_id = query.from_user.id
    markup = InlineKeyboardMarkup(inline_keyboard=[
        *(extra_rows or []),
        [btn('btn_back_to_main', callback_data='back_to_main')],
    ])

    body = (app_conf.get('text_payment_app_only') or '').strip() or DEFAULT_TEXT_PAYMENT_APP_ONLY
    text = (await _renew_subscription_header(user_id)) + body
    file_id = (app_conf.get('payment_app_only_file_id') or '').strip()
    kind = (app_conf.get('payment_app_only_media_kind') or 'photo').strip().lower()

    if file_id:
        target = _resolve_replacement(query.message)
        caption_fits = len(text) <= 1024
        try:
            send_kwargs = {
                'caption': text if caption_fits else None,
                'parse_mode': 'HTML',
                'reply_markup': markup if caption_fits else None,
            }
            if kind == 'video':
                new_msg = await target.answer_video(file_id, **send_kwargs)
            elif kind == 'animation':
                new_msg = await target.answer_document(file_id, **send_kwargs)
            else:
                new_msg = await target.answer_photo(file_id, **send_kwargs)
            if not caption_fits:
                new_msg = await target.answer(text, reply_markup=markup, parse_mode='HTML')
            try:
                await target.delete()
            except Exception:
                pass
            _remember_replacement(target, new_msg)
            if target is not query.message:
                _remember_replacement(query.message, new_msg)
            await query.answer()
            return
        except Exception as e:
            logger.warning(f"payment_app_only media {user_id}: {e}")

    try:
        await query.message.edit_text(text, reply_markup=markup, parse_mode='HTML')
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e).lower():
            raise
    await query.answer()


async def _render_renew_tariff_list(query: CallbackQuery) -> None:
    """Шаг 1: тарифы (merge + только включённые методы) + служебные кнопки снизу.

    При выключенной продаже лимита тарифы листаются по limit_ip (не ниже текущего).
    """
    from src.device_upgrade_service import sort_renew_limit_pages

    if _payment_app_only_enabled():
        await _render_renew_app_only(query)
        return

    user_id = query.from_user.id
    methods = _bot_enabled_pay_methods()
    if not methods:
        rows = await _renew_secondary_rows(user_id)
        header_text = await _renew_subscription_header(user_id)
        await query.message.edit_text(
            header_text + "Сейчас нет доступных способов оплаты подписки.\n"
            "Можно оплатить кодом.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            parse_mode='HTML',
        )
        await query.answer()
        return

    visible, target_limit, tariff_hint_html = await _renew_visible_merged_tariffs(user_id)
    secondary_rows = await _renew_secondary_rows(user_id)

    if not visible:
        await query.message.edit_text(
            _no_tariffs_for_limit_text(target_limit),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=secondary_rows),
            parse_mode='HTML',
        )
        await query.answer()
        return

    pages = sort_renew_limit_pages(_renew_tariff_limit(t) for t in visible)
    page_limit = _parse_renew_page_limit(query.data)
    if page_limit is None or page_limit not in pages:
        if target_limit is not None and int(target_limit) in pages:
            page_limit = int(target_limit)
        else:
            page_limit = pages[0]

    shown = [t for t in visible if _renew_tariff_limit(t) == page_limit]
    if not shown:
        shown = visible
        page_limit = _renew_tariff_limit(shown[0]) if shown else page_limit

    rows: list[list] = []
    rows.extend(_renew_limit_nav_rows(pages, page_limit))
    from src.return_discount import apply_percent as _rd_apply, format_price as _rd_fmt, quote_display
    rd_quote = await quote_display(user_id, 1.0)
    for t in shown:
        try:
            price_val = float(t['price'])
            if rd_quote.applied:
                price_val = _rd_apply(price_val, rd_quote.percent)
            price_str = _rd_fmt(price_val)
        except Exception:
            price_str = t.get('price', '-')

        limit_ip = _renew_tariff_limit(t)
        try:
            rep_id = int(t['id'])
        except (TypeError, ValueError):
            continue

        rows.append([
            btn(
                'btn_renew_tariff',
                callback_data=f"renew_pick_tariff_{rep_id}",
                text_vars={
                    'name': t.get('name') or 'Тариф',
                    'price': price_str,
                    'currency': t.get('currency') or 'RUB',
                    'limit': _renew_limit_label(limit_ip),
                    'limit_ip': str(limit_ip),
                    'days': str(t.get('days') or ''),
                },
            )
        ])

    rows.extend(secondary_rows)

    header_text = await _renew_subscription_header(user_id)
    message_text = header_text + "<b>Выберите подходящий тариф:</b>" + tariff_hint_html
    try:
        await query.message.edit_text(
            message_text,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
            parse_mode='HTML',
        )
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e).lower():
            raise
    await query.answer()


async def _render_renew_payment_methods_for_tariff(query: CallbackQuery, tariff_id: int) -> None:
    """Шаг 2: только способы оплаты для выбранного (возможно merged) тарифа."""
    from payment_methods import PAYMENT_METHODS

    if _payment_app_only_enabled():
        await _render_renew_app_only(query)
        return

    user_id = query.from_user.id
    methods = _bot_enabled_pay_methods()
    visible, _, _ = await _renew_visible_merged_tariffs(user_id)
    group = _find_merged_tariff_group(visible, tariff_id)
    if not group:
        await query.answer("Тариф недоступен.", show_alert=True)
        await _render_renew_tariff_list(query)
        return

    ids_by_method = group.get('_ids_by_method') or {}
    methods_list = group.get('_methods_list') or [
        m for m in methods if m in (group.get('_methods_set') or set())
    ]

    method_rows: list[list] = []
    for mid in methods_list:
        pay_tid = int(ids_by_method.get(mid) or group.get('id') or tariff_id)
        if mid == 'manual':
            cb = f'renew_tariff_manual_{pay_tid}'
        else:
            cb = f'renew_tariff_{mid}_{pay_tid}'
        btn_key = PAYMENT_METHODS[mid]['btn_key']
        method_rows.append([btn(btn_key, callback_data=cb)])

    if not method_rows:
        back_cb = f'renew_limit_{_renew_tariff_limit(group)}'
        await query.message.edit_text(
            "Для этого тарифа нет доступных способов оплаты.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [btn('btn_back', callback_data=back_cb)],
            ]),
        )
        await query.answer()
        return

    method_rows.append([btn('btn_back', callback_data=f'renew_limit_{_renew_tariff_limit(group)}')])

    try:
        from src.return_discount import apply_percent as _rd_apply, format_price as _rd_fmt, quote_display
        price_val = float(group['price'])
        rd_quote = await quote_display(user_id, price_val)
        if rd_quote.applied:
            price_val = _rd_apply(price_val, rd_quote.percent)
        price_str = _rd_fmt(price_val)
    except Exception:
        price_str = group.get('price', '-')

    limit_ip = int(group.get('limit_ip', 0) or 0)
    limit_text = f" ({limit_ip} устр.)" if limit_ip > 0 else " (без лимита)"
    header_text = await _renew_subscription_header(user_id)
    message_text = (
        header_text
        + f"<b>{group.get('name', 'Тариф')}</b> • {price_str} {group.get('currency', 'RUB')}{limit_text}\n\n"
        + "💳 <b>Выберите способ оплаты:</b>"
    )

    try:
        await query.message.edit_text(
            message_text,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=method_rows),
            parse_mode='HTML',
        )
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e).lower():
            raise
    await query.answer()


async def _render_renew_tariffs_for_method(query: CallbackQuery, method: str):
    """Legacy: старые callback «сначала способ оплаты» → список тарифов."""
    _ = method
    await _render_renew_tariff_list(query)


# --- Legacy: старые callback «сначала способ оплаты» ---
@dp.callback_query(
    F.data.startswith("renew_choose_")
    & (F.data != "renew_choose_payment")
    & (F.data != "renew_choose_platega")
    & (F.data != "renew_choose_manual")
)
async def cq_renew_choose_method(query: CallbackQuery):
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
    await _render_renew_tariff_list(query)


@dp.callback_query(F.data.startswith("renew_increase_limit_"))
async def cq_renew_increase_limit(query: CallbackQuery):
    """Legacy → список тарифов."""
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
    await _render_renew_tariff_list(query)


@dp.callback_query(F.data.startswith("renew_limit_"))
async def cq_renew_choose_by_limit(query: CallbackQuery):
    """Страница тарифов выбранного limit_ip (фолбэк при выкл. продаже лимита)."""
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
    await _render_renew_tariff_list(query)

# --- Обработчики для платного продления трафика Remnawave ---

async def _traffic_topup_available(user_id: int) -> bool:
    """Докупка GB: фича включена и (оплата подписки или No Limit+ на триале)."""
    if app_conf.get('traffic_renewal_enabled', '0') != '1':
        return False
    return await db_helpers.user_can_topup_traffic(user_id)


def _traffic_topup_description(tariff_dict=None) -> str:
    """Описание тарифа докупки (пусто, если не задано)."""
    if not tariff_dict:
        return ''
    return str(tariff_dict.get('description') or '').strip()


def _traffic_renewal_payment_text(
    traffic_gb: int | float,
    price_str: str,
    currency: str = 'RUB',
    description: str = '',
) -> str:
    """Единый текст экрана оплаты докупки трафика для всех провайдеров."""
    return txt_traffic_renewal_payment(
        traffic_gb,
        price_str,
        currency,
        template=app_conf.get('text_traffic_renewal_payment'),
        description=description,
    )


@dp.callback_query(F.data == "traffic_renewal_choose_payment")
async def cq_traffic_renewal_choose_payment(query: CallbackQuery):
    """Выбор метода оплаты для продления трафика"""
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
    
    user_id = query.from_user.id
    
    # Проверяем, что функция включена
    if not await _traffic_topup_available(user_id):
        await query.answer("Продление трафика временно недоступно", show_alert=True)
        return
    
    # Проверяем, что пользователь имеет Remnawave подписку
    user_data = await db_helpers.get_user(user_id)
    if not user_data:
        await query.answer("Пользователь не найден", show_alert=True)
        return
    
    # Преобразуем Row в словарь
    user_dict = dict(user_data)
    if not user_dict.get('xui_client_uuid'):
        await query.answer("Для покупки трафика нужна активная подписка", show_alert=True)
        return
    
    # Получаем информацию о трафике
    remnawave_short_uuid = user_dict.get('remnawave_short_uuid')
    traffic_info_text = ""
    traffic_limit_gb = 0
    traffic_used_gb = 0
    traffic_remaining_gb = 0
    
    if remnawave_short_uuid:
        try:
            remnawave_data = await remnawave_manager_instance.get_subscription_info(remnawave_short_uuid)
            if remnawave_data:
                traffic_info_text = format_traffic_section(
                    remnawave_data.get('trafficUsedBytes', 0),
                    remnawave_data.get('trafficLimitBytes', 0),
                )
        except Exception as e:
            logger.warning(f"Не удалось получить информацию о трафике: {e}")
    
    # Получаем тарифы докупки трафика из базы данных
    traffic_topup_tariffs = await db_helpers.get_active_traffic_topup_tariffs()
    
    if not traffic_topup_tariffs:
        await query.answer("Тарифы докупки трафика не настроены", show_alert=True)
        return
    
    header_text = txt_traffic_renewal_select(
        traffic_info_text,
        template=app_conf.get('text_traffic_renewal_select'),
    )
    
    # Формируем кнопки для каждого тарифа
    payment_buttons = []
    for tariff in traffic_topup_tariffs:
        tariff_id = tariff.get('id')
        tariff_gb = tariff.get('traffic_gb', 0)
        tariff_price = tariff.get('price', 0)
        tariff_name = tariff.get('name', f'{tariff_gb} GB')
        price_str = int(tariff_price) if tariff_price == int(tariff_price) else f"{tariff_price:.2f}"
        payment_buttons.append([
            btn(
                'btn_traffic_tariff',
                callback_data=f"traffic_renewal_choose_tariff_{tariff_id}",
                text_vars={
                    'name': tariff_name,
                    'price': str(price_str),
                    'gb': str(tariff_gb),
                    'currency': '₽',
                },
            )
        ])
    
    # Добавляем кнопку "Назад"
    payment_buttons.append([btn('btn_back_to_main', callback_data='back_to_main')])
    
    kbd = InlineKeyboardMarkup(inline_keyboard=payment_buttons)
    await query.message.edit_text(
        header_text,
        reply_markup=kbd,
        parse_mode="HTML",
        disable_web_page_preview=True,
    )
    await safe_answer_callback(query)


@dp.callback_query(F.data.startswith("traffic_renewal_choose_tariff_"))
async def cq_traffic_renewal_choose_tariff(query: CallbackQuery):
    """Выбор тарифа докупки трафика и показ способов оплаты"""
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
    
    try:
        tariff_id = int(query.data.split("_")[-1])
    except Exception:
        await query.answer("Ошибка параметров.", show_alert=True)
        return
    
    user_id = query.from_user.id
    
    # Получаем тариф из базы данных
    tariff = await db_helpers.get_traffic_topup_tariff_by_id(tariff_id)
    if not tariff:
        await query.answer("Тариф не найден", show_alert=True)
        return
    
    tariff_dict = dict(tariff)
    if not tariff_dict.get('is_active'):
        await query.answer("Тариф неактивен", show_alert=True)
        return
    
    tariff_gb = tariff_dict.get('traffic_gb', 0)
    tariff_price = tariff_dict.get('price', 0)
    tariff_name = tariff_dict.get('name', f'{tariff_gb} GB')
    tariff_description = _traffic_topup_description(tariff_dict)
    
    # Получаем информацию о текущем трафике
    user_data = await db_helpers.get_user(user_id)
    if not user_data:
        await query.answer("Пользователь не найден", show_alert=True)
        return
    
    user_dict = dict(user_data)
    remnawave_short_uuid = user_dict.get('remnawave_short_uuid')
    traffic_limit_gb = 0
    
    if remnawave_short_uuid:
        try:
            remnawave_data = await remnawave_manager_instance.get_subscription_info(remnawave_short_uuid)
            if remnawave_data:
                traffic_limit_bytes = remnawave_data.get('trafficLimitBytes', 0)
                if traffic_limit_bytes > 0:
                    traffic_limit_gb = traffic_limit_bytes / (1024 ** 3)
        except Exception:
            pass
    
    new_traffic_limit_gb = traffic_limit_gb + tariff_gb if traffic_limit_gb > 0 else tariff_gb
    price_str = int(tariff_price) if tariff_price == int(tariff_price) else f"{tariff_price:.2f}"
    
    header_text = txt_traffic_renewal_confirm(
        tariff_name,
        tariff_gb,
        new_traffic_limit_gb,
        price_str,
        template=app_conf.get('text_traffic_renewal_confirm'),
        description=tariff_description,
    )
    
    # Формируем список кнопок методов оплаты (порядок — payment_methods_order).
    from payment_methods import build_bot_payment_keyboard_rows

    def _traffic_cb(mid: str):
        return {
            'yookassa': f"traffic_renewal_tariff_{tariff_id}_yookassa",
            'tgstar': f"traffic_renewal_tariff_{tariff_id}_tgstar",
            'cryptobot': f"traffic_renewal_tariff_{tariff_id}_cryptobot",
            'yoomoney': f"traffic_renewal_tariff_{tariff_id}_yoomoney",
            'manual': f"traffic_renewal_tariff_{tariff_id}_manual",
            'platega': f"traffic_renewal_tariff_{tariff_id}_platega",
            'paydex': f"traffic_renewal_tariff_{tariff_id}_paydex",
            'wata': f"traffic_renewal_tariff_{tariff_id}_wata",
            'wata2': f"traffic_renewal_tariff_{tariff_id}_wata2",
        }.get(mid)

    payment_buttons = build_bot_payment_keyboard_rows(_traffic_cb, exclude=frozenset({'promo', 'manual'}))

    payment_buttons.append([btn('btn_back', callback_data='traffic_renewal_choose_payment')])
    
    kbd = InlineKeyboardMarkup(inline_keyboard=payment_buttons)
    await query.message.edit_text(
        header_text,
        reply_markup=kbd,
        parse_mode="HTML",
        disable_web_page_preview=True,
    )
    await safe_answer_callback(query)


@dp.callback_query((F.data == "traffic_renewal_choose_yookassa") | (F.data.startswith("traffic_renewal_tariff_") & F.data.endswith("_yookassa")))
async def cq_traffic_renewal_choose_yookassa(query: CallbackQuery):
    """Создание платежа YooKassa для продления трафика"""
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
    
    user_id = query.from_user.id
    
    # Проверяем условия
    if not await _traffic_topup_available(user_id):
        await query.answer("Продление трафика временно недоступно", show_alert=True)
        return
    if not await _guard_bot_pay_method(query, 'yookassa'):
        return
    
    user_data = await db_helpers.get_user(user_id)
    if not user_data:
        await query.answer("Пользователь не найден", show_alert=True)
        return
    
    # Преобразуем Row в словарь
    user_dict = dict(user_data)
    if not user_dict.get('xui_client_uuid'):
        await query.answer("Для покупки трафика нужна активная подписка", show_alert=True)
        return
    
    # Проверяем, есть ли ID тарифа в callback_data
    tariff_id = None
    tariff_gb = None
    tariff_price = None
    tariff_description = ''
    
    if query.data.startswith("traffic_renewal_tariff_"):
        # Новый формат с тарифом
        try:
            parts = query.data.split("_")
            tariff_id = int(parts[3])
            tariff = await db_helpers.get_traffic_topup_tariff_by_id(tariff_id)
            if not tariff:
                await query.answer("Тариф не найден", show_alert=True)
                return
            tariff_dict = dict(tariff)
            if not tariff_dict.get('is_active'):
                await query.answer("Тариф неактивен", show_alert=True)
                return
            tariff_gb = tariff_dict.get('traffic_gb', 0)
            tariff_price = tariff_dict.get('price', 0)
            tariff_description = _traffic_topup_description(tariff_dict)
        except Exception as e:
            logger.error(f"Ошибка при получении тарифа: {e}")
            await query.answer("Ошибка при получении тарифа", show_alert=True)
            return
    
    if tariff_id is None:
        # Старая логика - используем настройки
        default_traffic_limit_gb = get_default_limit_gb()
        
        if default_traffic_limit_gb <= 0:
            await query.answer("Лимит трафика по умолчанию не установлен", show_alert=True)
            return
        
        tariff_gb = default_traffic_limit_gb
        tariff_price = float('100')
    
    price = tariff_price
    currency = 'RUB'
    idempotence_key = str(py_uuid.uuid4())
    
    payment_metadata = {
        "payment_type": "traffic_renewal",
        "telegram_user_id": user_id,
        "price": price,
        "traffic_to_add_gb": tariff_gb,
        "registration_type": "bot",
        "yookassa_shop_id": app_conf.get('yookassa_shop_id', '') or '',
        "payment_method": "YooKassa"
    }
    if tariff_id:
        payment_metadata["tariff_id"] = tariff_id
    
    email_domain = 'gmail.com'
    email = f"tg{user_id}@{email_domain}"
    
    # Флаг только СБП
    is_sbp_only = app_conf.get('yookassa_sbp_only', '0') == '1'
    
    builder = PaymentRequestBuilder()
    builder.set_amount({"value": f"{price:.2f}", "currency": currency}) \
        .set_capture(True) \
        .set_confirmation({"type": "redirect", "return_url": app_conf.get('yookassa_return_url', 'https://t.me/')}) \
        .set_description(f"Продление трафика (+{tariff_gb} GB)") \
        .set_metadata({"order_id": idempotence_key, "user_id": str(user_id), "payment_metadata": json.dumps(payment_metadata)}) \
        .set_receipt({
            "customer": {"email": email},
            "items": [{
                "description": f"Продление трафика (+{tariff_gb} GB)",
                "quantity": "1.00",
                "amount": {"value": f"{price:.2f}", "currency": currency},
                "vat_code": 1,
                "payment_mode": "full_payment",
                "payment_subject": "service"
            }]
        })
    
    if is_sbp_only:
        try:
            builder.set_payment_method_data({"type": "sbp"})
        except Exception:
            pass
    
    try:
        from src.pay import create_yookassa_payment_api
        bot_shop = app_conf.get('yookassa_shop_id', '') or ''
        bot_secret = app_conf.get('yookassa_secret_key', '') or ''
        payment_response = await create_yookassa_payment_api(
            bot_shop,
            bot_secret,
            builder.build(),
            idempotence_key,
            timeout=5.0,
        )
        if payment_response and payment_response.confirmation and payment_response.confirmation.confirmation_url:
            yk_payment_id = payment_response.id
            await db_helpers.add_payment(
                payment_id=yk_payment_id, telegram_id=user_id, amount=price,
                currency=currency, metadata_json=json.dumps(payment_metadata)
            )
            price_str = int(price) if price == int(price) else f"{price:.2f}"
            
            await query.message.edit_text(
                _traffic_renewal_payment_text(tariff_gb, price_str, currency, description=tariff_description),
                reply_markup=keyboards.get_payment_keyboard(yk_payment_id, payment_response.confirmation.confirmation_url),
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
            await safe_answer_callback(query)
        else:
            await query.answer("Ошибка создания платежа", show_alert=True)
    except Exception as e:
        logger.error(f"Ошибка создания платежа YooKassa для продления трафика: {e}")
        await query.answer("Ошибка создания платежа. Попробуйте позже.", show_alert=True)


@dp.callback_query((F.data == "traffic_renewal_choose_platega") | (F.data.startswith("traffic_renewal_tariff_") & F.data.endswith("_platega")))
async def cq_traffic_renewal_choose_platega(query: CallbackQuery):
    """Создание платежа Platega для продления трафика"""
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
    
    user_id = query.from_user.id
    
    # Проверяем условия
    if not await _traffic_topup_available(user_id):
        await query.answer("Продление трафика временно недоступно", show_alert=True)
        return
    if not await _guard_bot_pay_method(query, 'platega'):
        return
    
    user_data = await db_helpers.get_user(user_id)
    if not user_data:
        await query.answer("Пользователь не найден", show_alert=True)
        return
    
    # Преобразуем Row в словарь
    user_dict = dict(user_data)
    if not user_dict.get('xui_client_uuid'):
        await query.answer("Для покупки трафика нужна активная подписка", show_alert=True)
        return
    
    # Проверяем, есть ли ID тарифа в callback_data
    tariff_id = None
    tariff_gb = None
    tariff_price = None
    tariff_description = ''
    
    if query.data.startswith("traffic_renewal_tariff_"):
        # Новый формат с тарифом
        try:
            parts = query.data.split("_")
            tariff_id = int(parts[3])
            tariff = await db_helpers.get_traffic_topup_tariff_by_id(tariff_id)
            if not tariff:
                await query.answer("Тариф не найден", show_alert=True)
                return
            tariff_dict = dict(tariff)
            if not tariff_dict.get('is_active'):
                await query.answer("Тариф неактивен", show_alert=True)
                return
            tariff_gb = tariff_dict.get('traffic_gb', 0)
            tariff_price = tariff_dict.get('price', 0)
            tariff_description = _traffic_topup_description(tariff_dict)
        except Exception as e:
            logger.error(f"Ошибка при получении тарифа: {e}")
            await query.answer("Ошибка при получении тарифа", show_alert=True)
            return
    
    if tariff_id is None:
        # Старая логика - используем настройки
        default_traffic_limit_gb = get_default_limit_gb()
        
        if default_traffic_limit_gb <= 0:
            await query.answer("Лимит трафика по умолчанию не установлен", show_alert=True)
            return
        
        tariff_gb = default_traffic_limit_gb
        tariff_price = float('100')
    
    price = tariff_price
    currency = 'RUB'

    # v2: метод выбирает плательщик на странице Platega → платёж сразу
    await _create_traffic_renewal_platega_payment(
        query, user_id, price, currency, tariff_gb, tariff_id,
        description=tariff_description,
    )


async def _create_traffic_renewal_platega_payment(
    query: CallbackQuery, user_id: int, price: float, currency: str,
    traffic_to_add_gb: float, tariff_id: int = None, description: str = '',
):
    """Создание платежа Platega v2 для продления трафика."""
    merchant_id = app_conf.get('platega_merchant_id')
    api_secret = app_conf.get('platega_api_secret')

    if not merchant_id or not api_secret:
        await query.answer("Platega не настроен", show_alert=True)
        return

    payment_metadata = {
        "payment_type": "traffic_renewal",
        "telegram_user_id": user_id,
        "price": price,
        "traffic_to_add_gb": traffic_to_add_gb,
        "registration_type": "bot",
        "cms_name": "platega",
    }
    if tariff_id:
        payment_metadata["tariff_id"] = tariff_id

    bot_username = (await bot.get_me()).username
    return_url = f"https://t.me/{bot_username}"
    failed_url = f"https://t.me/{bot_username}"

    from src.pay.platega import PLATEGA_V2_PATH, PlategaHttpError, build_platega_v2_body, platega_request

    payload = await build_platega_v2_body(
        amount=price,
        currency=currency,
        description=f"Продление трафика (+{traffic_to_add_gb} GB)",
        return_url=return_url,
        failed_url=failed_url,
        payload_meta=payment_metadata,
        user_id=user_id,
    )

    try:
        data_resp = await platega_request(
            "POST",
            PLATEGA_V2_PATH,
            timeout=20,
            headers={
                "Content-Type": "application/json",
                "X-MerchantId": str(merchant_id),
                "X-Secret": str(api_secret),
            },
            json_body=payload,
        )
    except PlategaHttpError as e:
        logger.error(f"Platega v2 traffic_renewal: HTTP {e.status_code}: {e.text}")
        await query.answer("Ошибка создания платежа. Попробуйте позже.", show_alert=True)
        return
    except Exception as e:
        logger.error(f"Platega v2 traffic_renewal: ошибка: {e}", exc_info=True)
        await query.answer("Ошибка создания платежа. Попробуйте позже.", show_alert=True)
        return

    tx_id = data_resp.get('transactionId') or data_resp.get('id')
    redirect_url = data_resp.get('url') or data_resp.get('redirect') or data_resp.get('paymentLink')

    if not tx_id or not redirect_url:
        logger.error(f"Platega v2 traffic_renewal: неполный ответ: {data_resp}")
        await query.message.edit_text(
            app_conf.get('text_error_general', 'Не удалось получить ссылку оплаты.'),
            reply_markup=keyboards.get_back_to_main_keyboard()
        )
        await query.answer()
        return

    payment_id = f"PLATEGA_{tx_id}"

    await db_helpers.add_payment(
        payment_id, user_id, float(price), currency,
        json.dumps(payment_metadata, ensure_ascii=False)
    )

    price_str = int(price) if price == int(price) else f"{price:.2f}"

    kbd = InlineKeyboardMarkup(inline_keyboard=[
        [btn('btn_payment_pay_link', url=redirect_url)],
        [btn('btn_back_to_main', callback_data='back_to_main')]
    ])

    await query.message.edit_text(
        _traffic_renewal_payment_text(traffic_to_add_gb, price_str, currency, description=description),
        reply_markup=kbd,
        parse_mode="HTML",
        disable_web_page_preview=True,
    )

    logger.info(f"Platega v2: создан платеж {payment_id} для продления трафика пользователя {user_id}. Ожидаем webhook.")
    await safe_answer_callback(query)


@dp.callback_query(
    (F.data == "traffic_renewal_choose_paydex")
    | (F.data.startswith("traffic_renewal_tariff_") & F.data.endswith("_paydex"))
)
async def cq_traffic_renewal_choose_paydex(query: CallbackQuery):
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
    user_id = query.from_user.id
    if not await _traffic_topup_available(user_id):
        await query.answer("Продление трафика временно недоступно", show_alert=True)
        return
    if not await _guard_bot_pay_method(query, 'paydex'):
        return
    user_data = await db_helpers.get_user(user_id)
    if not user_data or not dict(user_data).get('xui_client_uuid'):
        await query.answer("Для покупки трафика нужна активная подписка", show_alert=True)
        return

    tariff_id = None
    tariff_gb = 0
    tariff_price = 0.0
    tariff_description = ''
    if query.data.startswith("traffic_renewal_tariff_"):
        try:
            tariff_id = int(query.data.split("_")[3])
            tariff = await db_helpers.get_traffic_topup_tariff_by_id(tariff_id)
            if not tariff:
                await query.answer("Тариф не найден", show_alert=True)
                return
            tariff_dict = dict(tariff)
            if not tariff_dict.get('is_active'):
                await query.answer("Тариф неактивен", show_alert=True)
                return
            tariff_gb = tariff_dict.get('traffic_gb', 0)
            tariff_price = tariff_dict.get('price', 0)
            tariff_description = _traffic_topup_description(tariff_dict)
        except Exception as e:
            logger.error(f"Paydex traffic: тариф {query.data}: {e}")
            await query.answer("Ошибка при получении тарифа", show_alert=True)
            return
    if tariff_id is None:
        await query.answer("Тариф не найден", show_alert=True)
        return

    secret_key = (app_conf.get('paydex_secret_key') or '').strip()
    if not secret_key:
        await query.answer("Paydex не настроен", show_alert=True)
        return

    from src.pay.paydex import create_paydex_payment
    bot_username = (await bot.get_me()).username
    result = await create_paydex_payment(
        secret_key,
        amount=float(tariff_price),
        user_id=user_id,
        description=f"Продление трафика (+{tariff_gb} GB)",
        return_url=f"https://t.me/{bot_username}",
        metadata={
            "payment_type": "traffic_renewal",
            "telegram_user_id": user_id,
            "price": float(tariff_price),
            "traffic_to_add_gb": tariff_gb,
            "tariff_id": tariff_id,
            "registration_type": "bot",
            "cms_name": "paydex",
        },
    )
    if not result:
        await query.answer("Ошибка создания платежа. Попробуйте позже.", show_alert=True)
        return
    _payment_id, redirect_url = result
    price = float(tariff_price)
    price_str = int(price) if price == int(price) else f"{price:.2f}"
    kbd = InlineKeyboardMarkup(inline_keyboard=[
        [btn('btn_payment_pay_link', url=redirect_url)],
        [btn('btn_back_to_main', callback_data='back_to_main')],
    ])
    await query.message.edit_text(
        _traffic_renewal_payment_text(tariff_gb, price_str, 'RUB', description=tariff_description),
        reply_markup=kbd,
        parse_mode="HTML",
        disable_web_page_preview=True,
    )
    logger.info(f"Paydex: создан платеж {_payment_id} для продления трафика пользователя {user_id}")
    await safe_answer_callback(query)


@dp.callback_query(
    (F.data == "traffic_renewal_choose_wata")
    | (F.data == "traffic_renewal_choose_wata2")
    | (F.data.startswith("traffic_renewal_tariff_") & F.data.endswith("_wata2"))
    | (F.data.startswith("traffic_renewal_tariff_") & F.data.endswith("_wata"))
)
async def cq_traffic_renewal_choose_wata(query: CallbackQuery):
    """Создание платежа Wata / Wata 2 для докупки трафика."""
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return

    user_id = query.from_user.id
    data = query.data or ''
    channel = 'wata2' if data.endswith('_wata2') or data.endswith('choose_wata2') else 'wata'

    if not await _traffic_topup_available(user_id):
        await query.answer("Продление трафика временно недоступно", show_alert=True)
        return
    if not await _guard_bot_pay_method(query, channel):
        return

    user_data = await db_helpers.get_user(user_id)
    if not user_data:
        await query.answer("Пользователь не найден", show_alert=True)
        return

    user_dict = dict(user_data)
    if not user_dict.get('xui_client_uuid'):
        await query.answer("Для покупки трафика нужна активная подписка", show_alert=True)
        return

    from src.pay.wata import get_wata_creds, resolve_wata_channel
    ch = resolve_wata_channel(channel)
    access_token, terminal_public_id = get_wata_creds(channel)
    if not access_token:
        await query.answer(f"{ch['label']} не настроена", show_alert=True)
        return

    # Тариф из callback_data: traffic_renewal_tariff_<tariff_id>_wata
    tariff_id = None
    tariff_gb = None
    tariff_price = None
    tariff_description = ''
    if query.data.startswith("traffic_renewal_tariff_"):
        try:
            parts = query.data.split("_")
            tariff_id = int(parts[3])
            tariff = await db_helpers.get_traffic_topup_tariff_by_id(tariff_id)
            if not tariff:
                await query.answer("Тариф не найден", show_alert=True)
                return
            tariff_dict = dict(tariff)
            if not tariff_dict.get('is_active'):
                await query.answer("Тариф неактивен", show_alert=True)
                return
            tariff_gb = tariff_dict.get('traffic_gb', 0)
            tariff_price = tariff_dict.get('price', 0)
            tariff_description = _traffic_topup_description(tariff_dict)
        except Exception as e:
            logger.error(f"Wata traffic_renewal: парсинг тарифа: {e}")
            await query.answer("Ошибка при получении тарифа", show_alert=True)
            return

    if tariff_id is None:
        default_traffic_limit_gb = get_default_limit_gb()
        if default_traffic_limit_gb <= 0:
            await query.answer("Лимит трафика по умолчанию не установлен", show_alert=True)
            return
        tariff_gb = default_traffic_limit_gb
        tariff_price = float('100')

    price = float(tariff_price)
    currency = 'RUB'

    bot_username = (await bot.get_me()).username
    return_url = f"https://t.me/{bot_username}"

    from src.pay import create_wata_payment_traffic_renewal
    result = await create_wata_payment_traffic_renewal(
        access_token=str(access_token),
        user_id=user_id,
        price=price,
        traffic_to_add_gb=float(tariff_gb),
        return_url=return_url,
        currency=currency,
        tariff_id=tariff_id,
        terminal_public_id=str(terminal_public_id),
        channel=channel,
    )

    if not result:
        await query.message.edit_text(
            app_conf.get('text_error_general', 'Не удалось получить ссылку оплаты.'),
            reply_markup=keyboards.get_back_to_main_keyboard(),
        )
        await query.answer()
        return

    payment_id, pay_url = result
    price_str = int(price) if price == int(price) else f"{price:.2f}"

    kbd = InlineKeyboardMarkup(inline_keyboard=[
        [btn('btn_payment_pay_link', url=pay_url)],
        [btn('btn_back_to_main', callback_data='back_to_main')]
    ])
    await query.message.edit_text(
        _traffic_renewal_payment_text(tariff_gb, price_str, currency, description=tariff_description),
        reply_markup=kbd,
        parse_mode="HTML",
        disable_web_page_preview=True,
    )
    logger.info(
        f"{ch['label']}: создан платеж {payment_id} для продления трафика "
        f"пользователя {user_id} (+{tariff_gb} GB). Ожидаем webhook."
    )
    await safe_answer_callback(query)


@dp.callback_query((F.data == "traffic_renewal_choose_cryptobot") | (F.data.startswith("traffic_renewal_tariff_") & F.data.endswith("_cryptobot")))
async def cq_traffic_renewal_choose_cryptobot(query: CallbackQuery):
    """Создание платежа CryptoBot для продления трафика"""
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
    
    user_id = query.from_user.id
    
    # Проверяем условия
    if not await _traffic_topup_available(user_id):
        await query.answer("Продление трафика временно недоступно", show_alert=True)
        return
    if not await _guard_bot_pay_method(query, 'cryptobot'):
        return
    
    user_data = await db_helpers.get_user(user_id)
    if not user_data:
        await query.answer("Пользователь не найден", show_alert=True)
        return
    
    # Преобразуем Row в словарь
    user_dict = dict(user_data)
    if not user_dict.get('xui_client_uuid'):
        await query.answer("Для покупки трафика нужна активная подписка", show_alert=True)
        return
    
    token = app_conf.get('cryptobot_token')
    if not token:
        await query.answer("CryptoBot не настроен", show_alert=True)
        return
    
    # Проверяем, есть ли ID тарифа в callback_data
    tariff_id = None
    tariff_gb = None
    tariff_price = None
    tariff_description = ''
    
    if query.data.startswith("traffic_renewal_tariff_"):
        # Новый формат с тарифом
        try:
            parts = query.data.split("_")
            tariff_id = int(parts[3])
            tariff = await db_helpers.get_traffic_topup_tariff_by_id(tariff_id)
            if not tariff:
                await query.answer("Тариф не найден", show_alert=True)
                return
            tariff_dict = dict(tariff)
            if not tariff_dict.get('is_active'):
                await query.answer("Тариф неактивен", show_alert=True)
                return
            tariff_gb = tariff_dict.get('traffic_gb', 0)
            tariff_price = tariff_dict.get('price', 0)
            tariff_description = _traffic_topup_description(tariff_dict)
        except Exception as e:
            logger.error(f"Ошибка при получении тарифа: {e}")
            await query.answer("Ошибка при получении тарифа", show_alert=True)
            return
    
    if tariff_id is None:
        # Старая логика - используем настройки
        default_traffic_limit_gb = get_default_limit_gb()
        
        if default_traffic_limit_gb <= 0:
            await query.answer("Лимит трафика по умолчанию не установлен", show_alert=True)
            return
        
        tariff_gb = default_traffic_limit_gb
        tariff_price = float('100')
    
    price = tariff_price

    # CryptoBot — только RUB-инвойсы.
    from src.pay import cryptobot_fiat_invoice_body
    invoice_amount_part = cryptobot_fiat_invoice_body(price)

    # Формируем payload с учетом тарифа
    if tariff_id:
        payload = f"{user_id}|traffic_renewal_tariff_{tariff_id}|0|0"
    else:
        payload = f"{user_id}|traffic_renewal|0|0"
    
    try:
        import httpx
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(
                'https://pay.crypt.bot/api/createInvoice',
                headers={'Crypto-Pay-API-Token': token},
                json={
                    **invoice_amount_part,
                    'description': f'Продление трафика (+{tariff_gb} GB)',
                    'payload': payload,
                    # CryptoBot допускает только viewItem|openChannel|openBot|callback.
                    'paid_btn_name': 'openBot',
                    'paid_btn_url': app_conf.get('connect_page_url', 'https://t.me/your_bot')
                }
            )
            response.raise_for_status()
            data = response.json()
            
        if data.get('ok') and data.get('result'):
            invoice = data['result']
            invoice_id = invoice.get('invoice_id')
            pay_url = invoice.get('pay_url')
            
            payment_id = f"CRYPTO_TRAFFIC_RENEWAL_{invoice_id}"
            payment_metadata = {
                "payment_type": "traffic_renewal",
                "telegram_user_id": user_id,
                "price": price,
                "traffic_to_add_gb": tariff_gb,
                "payment_method": "CryptoBot",
                "payload": payload,
            }
            if tariff_id:
                payment_metadata["tariff_id"] = tariff_id
            
            await db_helpers.add_payment(
                payment_id, user_id, float(price), 'RUB',
                json.dumps(payment_metadata, ensure_ascii=False)
            )
            
            price_str = int(price) if price == int(price) else f"{price:.2f}"
            await query.message.edit_text(
                _traffic_renewal_payment_text(tariff_gb, price_str, 'RUB', description=tariff_description),
                reply_markup=keyboards.get_cryptobot_payment_keyboard(pay_url, invoice_id),
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
            await safe_answer_callback(query)
        else:
            await query.answer("Ошибка создания платежа", show_alert=True)
    except Exception as e:
        logger.error(f"Ошибка создания платежа CryptoBot для продления трафика: {e}")
        await query.answer("Ошибка создания платежа. Попробуйте позже.", show_alert=True)


@dp.callback_query((F.data == "traffic_renewal_choose_yoomoney") | (F.data.startswith("traffic_renewal_tariff_") & F.data.endswith("_yoomoney")))
async def cq_traffic_renewal_choose_yoomoney(query: CallbackQuery):
    """Создание платежа YooMoney для продления трафика"""
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
    
    user_id = query.from_user.id
    
    # Проверяем условия
    if not await _traffic_topup_available(user_id):
        await query.answer("Продление трафика временно недоступно", show_alert=True)
        return
    if not await _guard_bot_pay_method(query, 'yoomoney'):
        return
    
    user_data = await db_helpers.get_user(user_id)
    if not user_data:
        await query.answer("Пользователь не найден", show_alert=True)
        return
    
    # Преобразуем Row в словарь
    user_dict = dict(user_data)
    if not user_dict.get('xui_client_uuid'):
        await query.answer("Для покупки трафика нужна активная подписка", show_alert=True)
        return
    
    account = app_conf.get('yoomoney_account')
    if not account:
        await query.answer("YooMoney не настроен", show_alert=True)
        return
    
    # Проверяем, есть ли ID тарифа в callback_data
    tariff_id = None
    tariff_gb = None
    tariff_price = None
    tariff_description = ''
    
    if query.data.startswith("traffic_renewal_tariff_"):
        # Новый формат с тарифом
        try:
            parts = query.data.split("_")
            tariff_id = int(parts[3])
            tariff = await db_helpers.get_traffic_topup_tariff_by_id(tariff_id)
            if not tariff:
                await query.answer("Тариф не найден", show_alert=True)
                return
            tariff_dict = dict(tariff)
            if not tariff_dict.get('is_active'):
                await query.answer("Тариф неактивен", show_alert=True)
                return
            tariff_gb = tariff_dict.get('traffic_gb', 0)
            tariff_price = tariff_dict.get('price', 0)
            tariff_description = _traffic_topup_description(tariff_dict)
        except Exception as e:
            logger.error(f"Ошибка при получении тарифа: {e}")
            await query.answer("Ошибка при получении тарифа", show_alert=True)
            return
    
    if tariff_id is None:
        # Старая логика - используем настройки
        default_traffic_limit_gb = get_default_limit_gb()
        
        if default_traffic_limit_gb <= 0:
            await query.answer("Лимит трафика по умолчанию не установлен", show_alert=True)
            return
        
        tariff_gb = default_traffic_limit_gb
        tariff_price = float('100')
    
    price = tariff_price
    currency = 'RUB'
    
    payment_id = f"YOOMONEY_TRAFFIC_RENEWAL_{int(time.time())}_{user_id}"
    
    payment_metadata = {
        "payment_type": "traffic_renewal",
        "telegram_user_id": user_id,
        "price": price,
        "traffic_to_add_gb": tariff_gb,
        "payment_method": "YooMoney"
    }
    if tariff_id:
        payment_metadata["tariff_id"] = tariff_id
    
    from src.pay import create_yoomoney_quickpay
    payment_url = await create_yoomoney_quickpay(
        account=account,
        telegram_id=user_id,
        payment_id=payment_id,
        amount=float(price),
        currency=currency,
        target_text=f"Продление трафика (+{tariff_gb} GB)",
        metadata=payment_metadata,
    )
    if not payment_url:
        await query.answer("Ошибка создания платежа. Попробуйте позже.", show_alert=True)
        return

    price_str = int(price) if price == int(price) else f"{price:.2f}"
    await query.message.edit_text(
        _traffic_renewal_payment_text(tariff_gb, price_str, currency, description=tariff_description),
        reply_markup=keyboards.get_yoomoney_payment_keyboard(payment_url, payment_id),
        parse_mode="HTML",
        disable_web_page_preview=True,
    )
    await safe_answer_callback(query)


@dp.callback_query((F.data == "traffic_renewal_choose_tgstar") | (F.data.startswith("traffic_renewal_tariff_") & F.data.endswith("_tgstar")))
async def cq_traffic_renewal_choose_tgstar(query: CallbackQuery):
    """Создание платежа TG Star для продления трафика"""
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
    
    user_id = query.from_user.id
    
    # Проверяем условия
    if not await _traffic_topup_available(user_id):
        await query.answer("Продление трафика временно недоступно", show_alert=True)
        return
    if not await _guard_bot_pay_method(query, 'tgstar'):
        return
    
    user_data = await db_helpers.get_user(user_id)
    if not user_data:
        await query.answer("Пользователь не найден", show_alert=True)
        return
    
    # Преобразуем Row в словарь
    user_dict = dict(user_data)
    if not user_dict.get('xui_client_uuid'):
        await query.answer("Для покупки трафика нужна активная подписка", show_alert=True)
        return
    
    # provider_token для XTR (Telegram Stars) НЕ требуется с осени 2024 —
    # Telegram принимает Stars-инвойсы напрямую. Поле в админке оставляем
    # опциональным; если пусто — отправляем пустую строку, send_invoice примет.
    # См. также src/device_upgrade_handlers.py:172 (там та же логика).
    provider_token = app_conf.get('tgstar_provider_token') or ''

    # Проверяем, есть ли ID тарифа в callback_data
    tariff_id = None
    tariff_gb = None
    tariff_price = None
    tariff_description = ''
    
    if query.data.startswith("traffic_renewal_tariff_"):
        # Новый формат с тарифом
        try:
            parts = query.data.split("_")
            tariff_id = int(parts[3])
            tariff = await db_helpers.get_traffic_topup_tariff_by_id(tariff_id)
            if not tariff:
                await query.answer("Тариф не найден", show_alert=True)
                return
            tariff_dict = dict(tariff)
            if not tariff_dict.get('is_active'):
                await query.answer("Тариф неактивен", show_alert=True)
                return
            tariff_gb = tariff_dict.get('traffic_gb', 0)
            tariff_price = tariff_dict.get('price', 0)
            tariff_description = _traffic_topup_description(tariff_dict)
        except Exception as e:
            logger.error(f"Ошибка при получении тарифа: {e}")
            await query.answer("Ошибка при получении тарифа", show_alert=True)
            return
    
    if tariff_id is None:
        # Старая логика - используем настройки
        default_traffic_limit_gb = get_default_limit_gb()
        
        if default_traffic_limit_gb <= 0:
            await query.answer("Лимит трафика по умолчанию не установлен", show_alert=True)
            return
        
        tariff_gb = default_traffic_limit_gb
        tariff_price = float('100')
    
    price = tariff_price
    # traffic_topup_tariffs цены хранятся в ₽ — конвертируем по курсу.
    from src.pay import rub_to_stars
    price_xtr = rub_to_stars(price, app_conf)
    rub_str = int(float(price)) if float(price) == int(float(price)) else f"{float(price):.2f}"

    # Формируем payload с учетом тарифа
    if tariff_id:
        payload = f"tgstar_traffic_renewal_tariff_{tariff_id}_{user_id}"
    else:
        payload = f"tgstar_traffic_renewal_{user_id}"
    
    try:
        await query.message.delete()
    except Exception:
        pass
    
    await bot.send_invoice(
        chat_id=user_id,
        title=f"Продление трафика (+{tariff_gb} GB)",
        description=(
            f"Продление трафика (+{tariff_gb} GB)\n\n"
            f"{rub_str} ₽ ≈ {price_xtr} ⭐"
        ),
        payload=payload,
        provider_token=provider_token,
        currency='XTR',
        prices=[LabeledPrice(label=f"Продление трафика (+{tariff_gb} GB)", amount=price_xtr)],
        start_parameter="traffic_renewal"
    )
    
    await bot.send_message(
        chat_id=user_id,
        text="⬆️ Счет для оплаты создан.\n\nЕсли вы передумали, нажмите кнопку ниже, чтобы вернуться.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [btn('btn_back', callback_data='traffic_renewal_choose_payment')]
        ])
    )
    await query.answer()


@dp.callback_query((F.data == "traffic_renewal_choose_manual") | (F.data.startswith("traffic_renewal_tariff_") & F.data.endswith("_manual")))
async def cq_traffic_renewal_choose_manual(query: CallbackQuery):
    """Инструкции для ручной оплаты продления трафика"""
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
    
    user_id = query.from_user.id
    
    # Проверяем условия
    if not await _traffic_topup_available(user_id):
        await query.answer("Продление трафика временно недоступно", show_alert=True)
        return
    if not await _guard_bot_pay_method(query, 'manual'):
        return
    
    user_data = await db_helpers.get_user(user_id)
    if not user_data:
        await query.answer("Пользователь не найден", show_alert=True)
        return
    
    # Преобразуем Row в словарь
    user_dict = dict(user_data)
    if not user_dict.get('xui_client_uuid'):
        await query.answer("Для покупки трафика нужна активная подписка", show_alert=True)
        return
    
    # Получаем количество трафика для добавления
    default_traffic_limit_gb = get_default_limit_gb()
    
    if default_traffic_limit_gb <= 0:
        await query.answer("Лимит трафика по умолчанию не установлен", show_alert=True)
        return
    
    price = float('100')
    price_str = int(price) if price == int(price) else f"{price:.2f}"
    support_link = app_conf.get('support_link', '')
    
    text = txt_manual_traffic_renewal(default_traffic_limit_gb, price_str, user_id)
    
    kb_rows = [
        [btn('btn_i_paid', callback_data="traffic_renewal_manual_i_paid")],
        [btn('btn_back', callback_data='traffic_renewal_choose_payment')]
    ]
    
    await query.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows), parse_mode="HTML")
    await query.answer()


@dp.callback_query(F.data == "traffic_renewal_manual_i_paid")
async def cq_traffic_renewal_manual_i_paid(query: CallbackQuery):
    """Подтверждение ручной оплаты продления трафика"""
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
    
    user_id = query.from_user.id
    support_link = app_conf.get('support_link', '')
    
    msg = (
        "✅ Заявка принята!\n\n"
        "Ожидайте обработки в течение 30 минут.\n"
    )
    if support_link:
        msg += f"Если обработка не произошла — обратитесь в поддержку: {support_link}"
    else:
        msg += "Если обработка не произошла — обратитесь в поддержку."
    
    try:
        await query.message.edit_text(msg, reply_markup=keyboards.get_back_to_main_keyboard())
    except Exception:
        await bot.send_message(user_id, msg, reply_markup=keyboards.get_back_to_main_keyboard())
    await query.answer()


@dp.callback_query(F.data.startswith("rd:"))
async def cq_renew_choose_devices(query: CallbackQuery):
    # Упразднено: больше не группируем по лимиту устройств. Перенаправляем на выбор метода.
    method = 'yookassa'
    try:
        _, method, _ = query.data.split(":", 2)
    except Exception:
        pass
    await cq_renew_choose_method.__wrapped__(query)  # type: ignore

@dp.callback_query(F.data.startswith("renew_tariff_tgstar_"))
async def cq_renew_tariff_tgstar(query: CallbackQuery):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
        
    tariff_id = int(query.data.split("_")[-1])
    tariffs = await db_helpers.get_active_tariffs()
    tariff = next((t for t in tariffs if t['id'] == tariff_id), None)

    if not tariff:
        await query.answer("Тариф не найден", show_alert=True)
        return

    if not await _guard_renew_pay(query, tariff, 'tgstar'):
        return

    provider_token = app_conf.get('tgstar_provider_token')

    # TG Stars — цена тарифа всегда в ₽, конвертируем по курсу tgstar_rub_per_star.
    from src.pay import rub_to_stars
    from src.return_discount import format_price as _rd_fmt
    consume_id = f"TGSTAR_INV_{query.from_user.id}_{tariff_id}_{py_uuid.uuid4()}"
    rub_value, rd_extra = await _renewal_charge(query.from_user.id, float(tariff['price']), consume_id)
    rd_percent = int(rd_extra.get('return_discount_percent') or 0)
    stars_amount = rub_to_stars(rub_value, app_conf)
    prices = [LabeledPrice(label=tariff['name'], amount=stars_amount)]

    description = tariff.get('description') or tariff.get('name') or 'Оплата тарифа'
    rub_str = _rd_fmt(rub_value)
    description = f"{description}\n\n{rub_str} ₽ ≈ {stars_amount} ⭐"

    try:
        await query.message.delete()
    except Exception as e:
        logger.warning(f"Не удалось удалить сообщение перед отправкой инвойса: {e}")


    await bot.send_invoice(
        chat_id=query.from_user.id,
        title=tariff['name'],
        description=description,
        payload=f"tgstar_{tariff_id}_{query.from_user.id}_{rd_percent}",
        provider_token=provider_token,
        currency='XTR',
        prices=prices,
        start_parameter="tgstar"
    )

    await bot.send_message(
        chat_id=query.from_user.id,
        text="⬆️ Счет для оплаты создан.\n\nЕсли вы передумали, нажмите кнопку ниже, чтобы вернуться к выбору способа оплаты.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [btn('btn_back', callback_data=f"renew_pick_tariff_{tariff_id}")]
        ])
    )
    
    await query.answer()
    

@dp.callback_query(F.data.startswith("renew_tariff_yoomoney_"))
async def cq_renew_tariff_yoomoney(query: CallbackQuery):
    """Создает счет в YooMoney и показывает кнопки для оплаты и проверки."""
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
        
    account = app_conf.get('yoomoney_account')
    
    logger.info(f"Используется YooMoney счет: '{account}'" if account else "YooMoney счет НЕ НАЙДЕН")

    if not account:
        logger.error("YooMoney: номер счета не найден в настройках!")
        await query.answer("Оплата через YooMoney временно недоступна.", show_alert=True)
        return

    try:
        tariff_id = int(query.data.split("_")[-1])
        tariff = await db_helpers.get_tariff_by_id(tariff_id)
        if not tariff: raise ValueError("Тариф не найден")
    except (ValueError, IndexError):
        logger.error(f"Неверный формат callback_data для YooMoney: {query.data}")
        await query.answer("Ошибка в параметрах кнопки.", show_alert=True)
        return

    if not await _guard_renew_pay(query, tariff, 'yoomoney'):
        return

    # Создаем уникальный ID для платежа
    payment_id = f"YOOMONEY_{int(time.time())}_{query.from_user.id}_{tariff_id}"
    price, rd_extra = await _renewal_charge(query.from_user.id, float(tariff['price']), payment_id)

    # Формируем данные для платежа
    payment_data = {
        'amount': price,
        'currency': tariff['currency'],
        'payment_id': payment_id,
        'description': f"Подписка : {tariff['name']} на {tariff['days']} дней",
        'user_id': query.from_user.id,
        'tariff_id': tariff_id,
        'days': tariff['days'],
        'limit_ip': tariff.get('limit_ip', 0),
        'price': price,
    }
    payment_data.update(rd_extra)

    from src.pay import create_yoomoney_quickpay
    payment_url = await create_yoomoney_quickpay(
        account=account,
        telegram_id=query.from_user.id,
        payment_id=payment_id,
        amount=float(price),
        currency=tariff['currency'],
        target_text=f"Подписка {tariff['name']}",
        metadata=payment_data,
    )
    if not payment_url:
        await query.answer("Не удалось создать счет. Попробуйте позже.", show_alert=True)
        await query.answer()
        return

    # Формируем переменные для отображения, как в YooKassa и Platega
    days = tariff['days']
    currency = tariff['currency']
    price_str = int(price) if price == int(price) else f"{price:.2f}"
    limit_ip = int(tariff.get('limit_ip', 0) or 0)
    limit_ip_display = "∞" if limit_ip == 0 else str(limit_ip)
    description_text = ""
    if tariff.get('description') and tariff['description'].strip():
        description_text = f"\n{tariff['description'].strip()}\n"

    await query.message.edit_text(
        txt_payment_renewal(days, limit_ip_display, price_str, currency, description_text),
        reply_markup=keyboards.get_yoomoney_payment_keyboard(payment_url, payment_id),
        parse_mode="HTML",
        disable_web_page_preview=True
    )

    # Для YooMoney НЕ запускаем автопроверку - платежи обрабатываются через webhook
    logger.info("YooMoney: автопроверка не запускается, платеж будет обработан через webhook")

    await query.answer()

@dp.callback_query(F.data.startswith("check_yoomoney_payment_"))
async def cq_check_yoomoney_payment(query: CallbackQuery):
    """Проверяет статус платежа в YooMoney по запросу пользователя."""
    logger.info(f"YooMoney: Начало проверки платежа для пользователя {query.from_user.id}")
    
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
        
    payment_id = query.data.replace("check_yoomoney_payment_", "")
    logger.info(f"YooMoney: Проверяем платеж {payment_id}")
    await query.answer("🔍 Проверяем статус платежа...", show_alert=False)

    token = app_conf.get('yoomoney_token')
    logger.info(f"YooMoney: Токен получен: {'Да' if token else 'Нет'}")
    if not token:
        logger.error("YooMoney: API-ключ не найден в настройках!")
        await query.answer("Ошибка: сервис оплаты временно недоступен.", show_alert=True)
        return

    try:
        # Получаем информацию о платеже из БД
        logger.info(f"YooMoney: Получаем информацию о платеже {payment_id} из БД")
        db_payment = await db_helpers.get_payment(payment_id)
        if not db_payment:
            logger.error(f"YooMoney: Платеж {payment_id} не найден в БД")
            await query.answer("Платеж не найден.", show_alert=True)
            return

        logger.info(f"YooMoney: Платеж найден в БД, статус: {db_payment[4]}")
        if db_payment[4] == 'succeeded':
            logger.info(f"YooMoney: Платеж {payment_id} уже был зачислен")
            await query.answer("✅ Этот платеж уже был зачислен.", show_alert=True)
            return

        # Поскольку API YooMoney не работает, используем упрощенную проверку
        # Пользователь должен подтвердить, что оплата прошла
        logger.info(f"YooMoney: API недоступен, используем упрощенную проверку для платежа {payment_id}")
        
        # Показываем пользователю инструкции
        text = txt_yoomoney_check(payment_id, db_payment)
        
        # Создаем клавиатуру с кнопкой проверки статуса
        builder = InlineKeyboardBuilder()
        builder.row(btn(
            'btn_check_payment_status',
            callback_data=f"confirm_yoomoney_payment_{payment_id}",
        ))
        builder.row(btn('btn_back_to_main', callback_data='back_to_main'))
        
        await query.message.edit_text(text, reply_markup=builder.as_markup())
        await query.answer()

    except Exception as e:
        logger.error(f"Критическая ошибка проверки платежа YooMoney {payment_id}: {e}")
        await query.answer("Ошибка проверки платежа. Попробуйте позже.", show_alert=True)


@dp.callback_query(F.data.startswith("confirm_yoomoney_payment_"))
async def cq_confirm_yoomoney_payment(query: CallbackQuery):
    """Проверяет статус платежа YooMoney (только для платежей, оплаченных через webhook)"""
    logger.info(f"YooMoney: Проверка статуса платежа для пользователя {query.from_user.id}")
    
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
    
    payment_id = query.data.replace("confirm_yoomoney_payment_", "")
    logger.info(f"YooMoney: Проверяем статус платежа {payment_id}")
    
    try:
        # Получаем информацию о платеже из БД
        db_payment = await db_helpers.get_payment(payment_id)
        if not db_payment:
            logger.error(f"YooMoney: Платеж {payment_id} не найден в БД")
            await query.answer("Платеж не найден.", show_alert=True)
            return
        
        if db_payment[4] == 'succeeded':
            logger.info(f"YooMoney: Платеж {payment_id} уже был зачислен")
            await query.answer("✅ Этот платеж уже был зачислен.", show_alert=True)
            return
        
        # Проверяем, был ли платеж действительно оплачен через webhook
        if db_payment[4] == 'pending':
            await query.answer("⚠️ Платеж еще не получен. Пожалуйста, завершите оплату и подождите несколько минут.", show_alert=True)
            return
        
        # Если платеж был обработан через webhook, показываем успех
        await query.message.edit_text(
            f"✅ Оплата через YooMoney прошла успешно! Подписка активирована.",
            reply_markup=keyboards.get_success_with_referral_keyboard()
        )
        logger.info(f"YooMoney: Платеж {payment_id} уже обработан через webhook.")
        
    except Exception as e:
        logger.error(f"Ошибка проверки платежа YooMoney {payment_id}: {e}")
        await query.answer("Ошибка проверки платежа. Попробуйте позже.", show_alert=True)


# YooMoney-хелперы перенесены в src.pay.yoomoney
from src.pay import (
    verify_yoomoney_payment_via_api as _verify_yoomoney_via_api,
    verify_yoomoney_signature as _verify_yoomoney_signature,
)


# Webhook обработчик для YooMoney
async def yoomoney_webhook_handler(request):
    """Обрабатывает webhook уведомления от YooMoney"""
    try:
        # Читаем СЫРОЕ тело ДО парсинга, чтобы можно было проверить подпись от raw-body
        # (если такой формат когда-нибудь будет задокументирован). После `request.post()`
        # сырое тело уже недоступно.
        raw_body_bytes = await request.read()
        try:
            raw_body_str = raw_body_bytes.decode("utf-8", errors="replace")
        except Exception:
            raw_body_str = ""

        from urllib.parse import parse_qsl
        from multidict import MultiDict
        form_data = MultiDict(parse_qsl(raw_body_str, keep_blank_values=True))

        payment_id = form_data.get('label')
        operation_id = form_data.get('operation_id')
        amount = form_data.get('amount')
        currency = form_data.get('currency')
        notification_type = form_data.get('notification_type')

        logger.info(
            f"YooMoney webhook: {notification_type} | label={payment_id} | "
            f"op={operation_id} | amount={amount} {currency}"
        )

        signature_valid = _verify_yoomoney_signature(
            form_data,
            secret=app_conf.get('yoomoney_notification_secret', '') or '',
        )

        if not signature_valid:
            # Подпись не сошлась (или это новый SHA-256 формат). Подтверждаем оплату
            # через YooMoney API (`operation-history` под OAuth-токеном) — это
            # самый надёжный источник истины.
            expected_amount_for_api = None
            try:
                if payment_id:
                    db_payment_for_api = await db_helpers.get_payment(payment_id)
                    if db_payment_for_api:
                        expected_amount_for_api = db_payment_for_api[2]
            except Exception as e:
                logger.error(f"YooMoney webhook: не удалось получить сумму из БД: {e}")

            api_ok = None
            if payment_id and expected_amount_for_api is not None:
                api_ok = await _verify_yoomoney_via_api(
                    token=app_conf.get('yoomoney_token'),
                    label=payment_id,
                    operation_id=operation_id,
                    expected_amount=expected_amount_for_api,
                )

            if api_ok is True:
                logger.success(f"YooMoney webhook: платёж {payment_id} подтверждён через API")
                signature_valid = True
            else:
                logger.error(
                    f"YooMoney webhook: 403 (подпись неверна, API-fallback не подтвердил, api_ok={api_ok}). "
                    f"Raw body: {raw_body_str}"
                )
                return web.Response(status=403, text="Invalid signature")

        if operation_id == 'test-notification':
            logger.info("YooMoney webhook: тестовое уведомление, игнорируем")
            return web.Response(status=200, text="OK")

        if not payment_id:
            logger.warning("YooMoney webhook: отсутствует label, игнорируем")
            return web.Response(status=200, text="OK")

        if notification_type in ['p2p-incoming', 'card-incoming']:
            await process_yoomoney_webhook_payment(payment_id, operation_id, amount, currency)
        else:
            logger.info(f"YooMoney webhook: неизвестный тип уведомления: {notification_type}")

        return web.Response(status=200, text="OK")

    except Exception as e:
        logger.error(f"YooMoney webhook: ошибка обработки: {e}", exc_info=True)
        return web.Response(status=500, text="Internal error")


async def process_yoomoney_webhook_payment(payment_id, operation_id, amount, currency):
    """Обрабатывает успешный платеж от YooMoney webhook"""
    try:
        db_payment = await db_helpers.get_payment(payment_id)
        if not db_payment:
            logger.error(f"YooMoney webhook: платеж {payment_id} не найден в БД")
            return

        if db_payment[4] == 'succeeded':
            logger.info(f"YooMoney webhook: платеж {payment_id} уже обработан")
            return

        # Атомарно помечаем платеж как обрабатываемый, чтобы предотвратить race condition
        if not await db_helpers.try_mark_payment_as_processing(payment_id):
            logger.info(f"YooMoney webhook: платеж {payment_id} уже обрабатывается")
            return

        # Проверяем сумму платежа (учитываем комиссию YooMoney ~3%)
        expected_amount = db_payment[2]
        received_amount = float(amount)
        expected_min = expected_amount * 0.97

        if received_amount < expected_min:
            logger.error(
                f"YooMoney webhook: неверная сумма для {payment_id} "
                f"(ожидалось ≥{expected_min}, получено {received_amount}); откатываем в pending"
            )
            await db_helpers.update_payment_status(payment_id, 'pending')
            return

        payment_metadata = json.loads(db_payment[6])
        
        # Проверяем тип платежа
        payment_type = payment_metadata.get('payment_type')
        
        if payment_type in ('traffic_renewal', 'device_limit_upgrade'):
            # device_limit_upgrade: НЕ трогаем дни/лимит подписки — внутри
            # process_successful_payment вызовется apply_upgrade (идемпотентно).
            try:
                await db_helpers.update_payment_status(payment_id, 'succeeded')
                await process_successful_payment(
                    int(payment_metadata['telegram_user_id']),
                    payment_id,
                    payment_metadata
                )
            except Exception as e:
                logger.error(
                    f"YooMoney webhook: ошибка обработки {payment_type} {payment_id}: {e}",
                    exc_info=True,
                )
                await db_helpers.update_payment_status(payment_id, 'failed')
                raise
        else:
            user_id = int(payment_metadata.get('telegram_user_id') or payment_metadata.get('user_id'))
            days = int(payment_metadata.get('REDACTED_CONFIG_VALUE_days') or payment_metadata.get('days', 30))

            # Получаем traffic_gb из тарифа, если указан tariff_id
            traffic_gb_to_add = None
            if 'tariff_id' in payment_metadata:
                tariff_id = payment_metadata.get('tariff_id')
                if tariff_id:
                    try:
                        tariff = await db_helpers.get_tariff_by_id(tariff_id)
                        if tariff:
                            traffic_gb_to_add = tariff.get('traffic_gb', 0) or 0
                    except Exception as e:
                        logger.warning(f"YooMoney webhook: не удалось получить traffic_gb из тарифа {tariff_id}: {e}")
            
            try:
                subscription_data = await grant_subscription(
                    user_id, 
                    days, 
                    is_trial=False, 
                    limit_ip=int(payment_metadata.get('limit_ip', 0)),
                    traffic_gb_to_add=traffic_gb_to_add
                )
                if subscription_data:
                    await db_helpers.update_payment_status(payment_id, 'succeeded')

                    # Уведомление пользователю
                    try:
                        expiry_date = subscription_data.get('expiry_date')
                        if expiry_date and isinstance(expiry_date, datetime):
                            expiry_date_str = format_msk_date(expiry_date)
                        else:
                            logger.warning(
                                f"YooMoney webhook: expiry_date отсутствует/некорректна для {payment_id}, "
                                f"используется fallback дата"
                            )
                            expiry_date_str = format_msk_date(datetime.now(timezone.utc) + timedelta(days=days))
                        
                        remnawave_traffic_info = subscription_data.get('remnawave_traffic_info')
                        traffic_info_text = ""
                        if remnawave_traffic_info:
                            added_gb = remnawave_traffic_info.get('added_gb')
                            if added_gb:
                                traffic_info_text = f"\n\n📊 Трафик: добавлено {added_gb} GB"
                        
                        tpl = (app_conf.get('text_payment_success') or '').replace('{sub_link}', '')
                        success_message = tpl.format(days=days, expiry_date=expiry_date_str) + traffic_info_text
                        
                        await bot.send_message(
                            user_id,
                            success_message,
                            reply_markup=keyboards.get_back_to_main_keyboard()
                        )
                    except Exception as e:
                        logger.error(f"YooMoney webhook: ошибка отправки уведомления пользователю {user_id}: {e}", exc_info=True)
                        try:
                            await bot.send_message(
                                user_id,
                                f"✅ Платеж успешно обработан! Подписка продлена на {days} дней.",
                                reply_markup=keyboards.get_back_to_main_keyboard()
                            )
                        except Exception as e2:
                            logger.error(f"YooMoney webhook: не удалось отправить даже базовое сообщение пользователю {user_id}: {e2}")
                else:
                    logger.error(
                        f"YooMoney webhook: grant_REDACTED_CONFIG_VALUE вернул None для {payment_id} "
                        f"(оплачен, подписка не выдана) → failed"
                    )
                    await db_helpers.update_payment_status(payment_id, 'failed')
                    await _notify_payment_grant_failed(
                        user_id,
                        registration_type=payment_metadata.get('registration_type'),
                    )
            except Exception as e:
                current = await db_helpers.get_payment(payment_id)
                current_status = current[4] if current and len(current) > 4 else None
                if current_status != 'succeeded':
                    logger.error(f"YooMoney webhook: ошибка обработки платежа {payment_id}: {e}", exc_info=True)
                    await db_helpers.update_payment_status(payment_id, 'failed')
                    await _notify_payment_grant_failed(
                        user_id,
                        registration_type=payment_metadata.get('registration_type'),
                    )
                else:
                    logger.warning(f"YooMoney webhook: ошибка после succeeded для платежа {payment_id} (статус не откатываем): {e}")
                raise
        
        # Партнёрка + реферальный бонус — единый хелпер.
        try:
            payer_uid = int(payment_metadata['user_id'])
            amount_rub = float(payment_metadata.get('amount') or db_payment[2] or 0)
            currency = (payment_metadata.get('currency') or db_payment[3] or 'RUB').upper()
            await _apply_partner_and_referral(
                payer_user_id=payer_uid,
                payment_id=payment_id,
                amount_rub=amount_rub,
                currency=currency,
                log_prefix="YooMoney",
            )
        except Exception as e:
            logger.error(f"Партнёрка/реферал (YooMoney) ошибка: {e}")
        
        logger.success(
            f"YooMoney webhook: платеж {payment_id} обработан для пользователя {payment_metadata['user_id']}"
        )

    except Exception as e:
        logger.error(f"YooMoney webhook: ошибка обработки платежа {payment_id}: {e}", exc_info=True)


async def cryptobot_webhook_handler(request: web.Request):
    """Crypto Pay API: событие ``invoice_paid`` с заголовком ``crypto-pay-api-signature``."""
    raw = await request.read()
    sig = (
        request.headers.get("Crypto-Pay-API-Signature")
        or request.headers.get("crypto-pay-api-signature")
        or ""
    )
    token = (app_conf.get("cryptobot_token") or "").strip()
    if not token:
        logger.warning("CryptoBot webhook: токен не задан")
        return web.Response(status=503, text="CryptoBot token not configured")

    from src.pay.cryptobot import verify_cryptobot_webhook_signature

    if not verify_cryptobot_webhook_signature(token, raw, sig):
        logger.warning("CryptoBot webhook: неверная подпись")
        return web.Response(status=401, text="invalid signature")

    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return web.Response(status=400, text="bad json")

    if data.get("update_type") != "invoice_paid":
        return web.Response(text="OK")

    inv = data.get("payload") or data.get("invoice_payload") or {}
    if not isinstance(inv, dict):
        return web.Response(text="OK")

    invoice_id_raw = inv.get("invoice_id")
    if invoice_id_raw is None:
        return web.Response(text="OK")
    try:
        invoice_id = int(invoice_id_raw)
    except (TypeError, ValueError):
        return web.Response(text="OK")

    merchant_payload = inv.get("payload") or ""

    from src.pay.cryptobot import resolve_cryptobot_payment_row

    payment_id, row, payload_eff = await resolve_cryptobot_payment_row(
        invoice_id, str(merchant_payload or "")
    )
    if not payment_id or not row:
        logger.warning(f"CryptoBot webhook: invoice_id={invoice_id} нет в нашей БД")
        return web.Response(text="OK")

    if row[4] == "succeeded":
        return web.Response(text="OK")

    try:
        await handle_cryptobot_invoice_paid(payment_id, payload_eff)
    except Exception as e:
        logger.error(f"CryptoBot webhook: ошибка {payment_id}: {e}", exc_info=True)
        current = await db_helpers.get_payment(payment_id)
        current_status = current[4] if current and len(current) > 4 else None
        if current_status != "succeeded":
            await db_helpers.update_payment_status(payment_id, "failed")
            try:
                tg_uid = int(row[1] or 0)
            except (TypeError, ValueError):
                tg_uid = 0
            await _notify_payment_grant_failed(tg_uid)
        return web.Response(status=500, text="handler error")

    return web.Response(text="OK")


# CORS middleware для API запросов из Mini App
@web.middleware
async def cors_middleware(request: web.Request, handler):
    if request.method == 'OPTIONS':
        response = web.Response()
    else:
        response = await handler(request)
    
    # Добавляем CORS заголовки
    response.headers['Access-Control-Allow-Origin'] = '*'
    response.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
    response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization'
    response.headers['Access-Control-Max-Age'] = '3600'
    
    return response

# Создаем web приложение для webhook
web_app = web.Application(
    middlewares=[cors_middleware],
    client_max_size=64 * 1024 * 1024,  # remnawave.db (node-traffic exporter), до 64 МБ
)
web_app.router.add_post('/yoomoney/', yoomoney_webhook_handler)
web_app.router.add_post('/cryptobot/', cryptobot_webhook_handler)

# Platega callback
async def platega_callback_handler(request: web.Request):
    try:
        merchant_id = request.headers.get('X-MerchantId')
        api_secret = request.headers.get('X-Secret')
        if not merchant_id or not api_secret:
            return web.Response(status=401, text='Unauthorized')

        req_merchant = str(merchant_id)
        req_secret   = str(api_secret)

        bot_merchant = str(app_conf.get('platega_merchant_id', ''))
        bot_secret   = str(app_conf.get('platega_api_secret', ''))

        web_merchant = str(os.getenv('WEBSITE_PLATEGA_MERCHANT_ID', '')).strip()
        web_secret   = str(os.getenv('WEBSITE_PLATEGA_API_SECRET', '')).strip()

        is_bot_valid = bool(bot_merchant and req_merchant == bot_merchant and req_secret == bot_secret)
        is_web_valid = bool(web_merchant and req_merchant == web_merchant and req_secret == web_secret)

        if not (is_bot_valid or is_web_valid):
            return web.Response(status=401, text='Unauthorized')
        data = await request.json()
        tx_id = data.get('id')
        status = (data.get('status') or '').upper()
        # Наш payment_id имеет вид PLATEGA_<uuid> где uuid == tx_id
        payment_id = f"PLATEGA_{tx_id}" if tx_id else None
        if not payment_id:
            return web.Response(status=400, text='Bad Request')
        db_payment = await db_helpers.get_payment(payment_id)
        if not db_payment:
            return web.Response(status=200, text='OK')
        refund_status = str(data.get('refundStatus') or '').strip().lower()
        if status in ('CHARGEBACKED', 'PARTIALLY_REFUNDED'):
            if refund_status == 'declined':
                logger.info(f"Platega webhook: возврат отклонён для {payment_id}")
                return web.Response(status=200, text='OK')
            if db_payment[4] != 'refunded':
                await db_helpers.update_payment_status(payment_id, 'refunded')
                logger.info(f"Platega webhook: {payment_id} → refunded ({status})")
            return web.Response(status=200, text='OK')
        if status == 'CONFIRMED':
            try:
                from src.pay.paid_instrument import instrument_from_platega
                paid_method = data.get('paymentMethod', data.get('payment_method'))
                paid_slug = instrument_from_platega(paid_method)
                if paid_slug:
                    await db_helpers.set_payment_paid_instrument(
                        payment_id, paid_slug, raw=str(paid_method),
                    )
            except Exception as e:
                logger.warning(f"Platega webhook: не записан способ оплаты {payment_id}: {e}")
        if db_payment[4] == 'succeeded':
            return web.Response(status=200, text='OK')
        # success
        if status == 'CONFIRMED':
            # Атомарно помечаем платеж как обрабатываемый, чтобы предотвратить race condition
            if not await db_helpers.try_mark_payment_as_processing(payment_id):
                logger.info(f"Platega webhook: платеж {payment_id} уже обрабатывается или обработан другим webhook'ом")
                return web.Response(status=200, text='OK')
            
            try:
                meta = json.loads(db_payment[6]) if db_payment[6] else {}
                user_id = int(meta.get('telegram_user_id') or db_payment[1])
                
                # Проверяем тип платежа
                payment_type = meta.get('payment_type')
                
                if payment_type == 'traffic_renewal':
                    # Обработка продления трафика
                    logger.info(f"Platega webhook: обработка продления трафика для платежа {payment_id}")
                    # НЕ обновляем статус здесь - process_successful_payment сам обновит статус после успешной обработки
                    await process_successful_payment(user_id, payment_id, meta)
                elif payment_type == 'device_limit_upgrade':
                    # Расширение лимита устройств — НЕ трогаем дни, НЕ обнуляем лимит.
                    logger.info(f"Platega webhook: обработка device_limit_upgrade для платежа {payment_id}")
                    await process_successful_payment(user_id, payment_id, meta)
                else:
                    # Обработка продления подписки (существующая логика)
                    days = int(meta.get('REDACTED_CONFIG_VALUE_days') or app_conf.get('REDACTED_CONFIG_VALUE_days', 30))
                    limit_ip = int(meta.get('limit_ip') or 0)
                    
                    # Получаем traffic_gb из тарифа, если указан tariff_id
                    traffic_gb_to_add = None
                    if 'tariff_id' in meta:
                        tariff_id = meta.get('tariff_id')
                        if tariff_id:
                            try:
                                tariff = await db_helpers.get_tariff_by_id(tariff_id)
                                if tariff:
                                    traffic_gb_to_add = tariff.get('traffic_gb', 0) or 0
                                    if traffic_gb_to_add > 0:
                                        logger.info(f"Platega webhook: при продлении подписки будет добавлено {traffic_gb_to_add} GB из тарифа {tariff_id}")
                            except Exception as e:
                                logger.warning(f"Platega webhook: не удалось получить traffic_gb из тарифа {tariff_id}: {e}")
                    
                    subscription_data = await grant_subscription(user_id, days, is_trial=False, limit_ip=limit_ip, traffic_gb_to_add=traffic_gb_to_add)
                    if subscription_data:
                        await db_helpers.update_payment_status(payment_id, 'succeeded')
                        
                        # Останавливаем polling, если он запущен
                        if payment_id in active_payment_checkers:
                            try:
                                task = active_payment_checkers[payment_id]
                                task.cancel()
                                del active_payment_checkers[payment_id]
                                logger.info(f"Platega webhook: остановлен polling для платежа {payment_id}")
                            except Exception as e:
                                logger.debug(f"Platega webhook: ошибка при остановке polling: {e}")
                        
                        # Партнёрка + реферальный бонус — единый хелпер.
                        try:
                            amount_rub = float((db_payment or [None, None, 0])[2] or 0)
                            currency = str((db_payment or [None, None, None, ''])[3] or '').upper()
                            await _apply_partner_and_referral(
                                payer_user_id=user_id,
                                payment_id=payment_id,
                                amount_rub=amount_rub,
                                currency=currency or 'RUB',
                                log_prefix="Platega, webhook",
                            )
                        except Exception as e:
                            logger.error(f"Партнёрка/реферал (Platega, webhook) ошибка: {e}")
                        
                        # Уведомление пользователю
                        try:
                            if subscription_data:
                                expiry_date = subscription_data.get('expiry_date')
                                if expiry_date and isinstance(expiry_date, datetime):
                                    expiry_date_str = format_msk_date(expiry_date)
                                else:
                                    if expiry_date:
                                        logger.warning(f"Platega webhook: expiry_date не является datetime объектом: {type(expiry_date)}")
                                    else:
                                        logger.warning(f"Platega webhook: expiry_date отсутствует в REDACTED_CONFIG_VALUE_data для платежа {payment_id}")
                                    expiry_date_str = format_msk_date(datetime.now(timezone.utc) + timedelta(days=days))
                                    logger.warning(f"Platega webhook: используется fallback дата для платежа {payment_id}")
                                
                                remnawave_traffic_info = subscription_data.get('remnawave_traffic_info')
                                traffic_info_text = ""
                                if remnawave_traffic_info:
                                    added_gb = remnawave_traffic_info.get('added_gb')
                                    if added_gb:
                                        traffic_info_text = f"\n\n📊 Трафик: добавлено {added_gb} GB"
                                
                                tpl = (app_conf.get('text_payment_success') or '').replace('{sub_link}', '')
                                success_message = tpl.format(days=days, expiry_date=expiry_date_str) + traffic_info_text
                                
                                await bot.send_message(
                                    user_id,
                                    success_message,
                                    reply_markup=keyboards.get_back_to_main_keyboard()
                                )
                                logger.info(f"Platega webhook: сообщение об успешной оплате отправлено пользователю {user_id}")
                            else:
                                logger.warning(f"Platega webhook: REDACTED_CONFIG_VALUE_data отсутствует для платежа {payment_id}, отправляем базовое сообщение")
                                await bot.send_message(
                                    user_id,
                                    f"✅ Платеж успешно обработан! Подписка продлена на {days} дней.",
                                    reply_markup=keyboards.get_back_to_main_keyboard()
                                )
                        except Exception as e:
                            logger.error(f"Platega webhook: ошибка отправки уведомления пользователю {user_id}: {e}", exc_info=True)
                            try:
                                await bot.send_message(
                                    user_id,
                                    f"✅ Платеж успешно обработан! Подписка продлена на {days} дней.",
                                    reply_markup=keyboards.get_back_to_main_keyboard()
                                )
                            except Exception as e2:
                                logger.error(f"Platega webhook: не удалось отправить даже базовое сообщение пользователю {user_id}: {e2}")
                    else:
                        logger.error(
                            f"Platega webhook: grant_REDACTED_CONFIG_VALUE вернул None для {payment_id} "
                            f"(оплачен, подписка не выдана) → failed"
                        )
                        await db_helpers.update_payment_status(payment_id, 'failed')
                        await _notify_payment_grant_failed(
                            user_id,
                            registration_type=meta.get('registration_type'),
                        )
            except Exception as e:
                current = await db_helpers.get_payment(payment_id)
                current_status = current[4] if current and len(current) > 4 else None
                if current_status != 'succeeded':
                    logger.error(f"Platega webhook: ошибка обработки платежа {payment_id}: {e}", exc_info=True)
                    await db_helpers.update_payment_status(payment_id, 'failed')
                    await _notify_payment_grant_failed(
                        user_id,
                        registration_type=meta.get('registration_type'),
                    )
                else:
                    logger.warning(f"Platega webhook: ошибка после succeeded для платежа {payment_id} (статус не откатываем): {e}")
                raise
        elif status in ('CANCELED', 'FAILED', 'EXPIRED'):
            await db_helpers.update_payment_status(payment_id, 'canceled')
            # Останавливаем polling для отменённых платежей
            if payment_id in active_payment_checkers:
                try:
                    task = active_payment_checkers[payment_id]
                    task.cancel()
                    del active_payment_checkers[payment_id]
                    logger.info(f"Platega webhook: остановлен polling для отменённого платежа {payment_id}")
                except Exception as e:
                    logger.debug(f"Platega webhook: ошибка при остановке polling: {e}")
        return web.Response(status=200, text='OK')
    except Exception as e:
        logger.error(f"Platega callback error: {e}")
        return web.Response(status=500, text='Internal error')

async def _yookassa_apply_payment_event(
    event_type: str,
    payment_id: str,
    payment_object: dict,
    db_payment,
) -> None:
    """Зачисление / отмена по событию ЮKassa, уже подтверждённому через API."""
    if event_type == 'payment.succeeded':
        try:
            from src.pay.paid_instrument import instrument_from_yookassa
            paid_method = payment_object.get('payment_method')
            paid_slug = instrument_from_yookassa(paid_method)
            if paid_slug:
                raw_type = paid_method.get('type') if isinstance(paid_method, dict) else ''
                await db_helpers.set_payment_paid_instrument(
                    payment_id, paid_slug, raw=str(raw_type or ''),
                )
        except Exception as e:
            logger.warning(f"YooKassa webhook: не записан способ оплаты {payment_id}: {e}")

    # Обрабатываем события
    if event_type == 'payment.succeeded':
        payment_status = payment_object.get('status', '').lower()
        if payment_status == 'succeeded':
            # Атомарно помечаем платеж как обрабатываемый, чтобы предотвратить race condition
            if not await db_helpers.try_mark_payment_as_processing(payment_id):
                logger.info(f"YooKassa webhook: платеж {payment_id} уже обрабатывается или обработан другим webhook'ом")
                return

            try:
                meta = json.loads(db_payment[6]) if db_payment[6] else {}
                user_id = int(meta.get('telegram_user_id') or db_payment[1])

                # Проверяем тип платежа
                payment_type = meta.get('payment_type')

                if payment_type == 'traffic_renewal':
                    # Обработка продления трафика
                    logger.info(f"YooKassa webhook: обработка продления трафика для платежа {payment_id}")
                    # НЕ обновляем статус здесь - process_successful_payment сам обновит статус после успешной обработки
                    await process_successful_payment(user_id, payment_id, meta)
                elif payment_type == 'device_limit_upgrade':
                    # Расширение лимита устройств — НЕ трогаем дни, НЕ обнуляем лимит.
                    # process_successful_payment сам вызовет apply_upgrade и обновит статус.
                    logger.info(f"YooKassa webhook: обработка device_limit_upgrade для платежа {payment_id}")
                    await process_successful_payment(user_id, payment_id, meta)
                else:
                    # Обработка продления подписки (существующая логика)
                    days = int(meta.get('REDACTED_CONFIG_VALUE_days') or app_conf.get('REDACTED_CONFIG_VALUE_days', 30))
                    limit_ip = int(meta.get('limit_ip') or 0)

                    # Получаем traffic_gb из тарифа, если указан tariff_id
                    traffic_gb_to_add = None
                    if 'tariff_id' in meta:
                        tariff_id = meta.get('tariff_id')
                        if tariff_id:
                            try:
                                tariff = await db_helpers.get_tariff_by_id(tariff_id)
                                if tariff:
                                    traffic_gb_to_add = tariff.get('traffic_gb', 0) or 0
                                    if traffic_gb_to_add > 0:
                                        logger.info(f"YooKassa webhook: при продлении подписки будет добавлено {traffic_gb_to_add} GB из тарифа {tariff_id}")
                            except Exception as e:
                                logger.warning(f"YooKassa webhook: не удалось получить traffic_gb из тарифа {tariff_id}: {e}")

                    subscription_data = await grant_subscription(user_id, days, is_trial=False, limit_ip=limit_ip, traffic_gb_to_add=traffic_gb_to_add)
                    if subscription_data:
                        await db_helpers.update_payment_status(payment_id, 'succeeded')

                        # Останавливаем polling, если он запущен (на случай, если webhook пришел раньше)
                        if payment_id in active_payment_checkers:
                            try:
                                task = active_payment_checkers[payment_id]
                                task.cancel()
                                del active_payment_checkers[payment_id]
                                logger.info(f"YooKassa webhook: остановлен polling для платежа {payment_id}")
                            except Exception as e:
                                logger.debug(f"YooKassa webhook: ошибка при остановке polling: {e}")

                        # Партнёрка + реферальный бонус — единый хелпер.
                        try:
                            amount_rub = float((db_payment or [None, None, 0])[2] or 0)
                            currency = str((db_payment or [None, None, None, ''])[3] or '').upper()
                            await _apply_partner_and_referral(
                                payer_user_id=user_id,
                                payment_id=payment_id,
                                amount_rub=amount_rub,
                                currency=currency or 'RUB',
                                log_prefix="YooKassa, webhook",
                            )
                        except Exception as e:
                            logger.error(f"Партнёрка/реферал (YooKassa, webhook) ошибка: {e}")

                        # Уведомление пользователю
                        try:
                            if subscription_data:
                                expiry_date = subscription_data.get('expiry_date')
                                # Формируем сообщение об успехе
                                if expiry_date and isinstance(expiry_date, datetime):
                                    expiry_date_str = format_msk_date(expiry_date)
                                else:
                                    if expiry_date:
                                        logger.warning(f"YooKassa webhook: expiry_date не является datetime объектом: {type(expiry_date)}")
                                    else:
                                        logger.warning(f"YooKassa webhook: expiry_date отсутствует в REDACTED_CONFIG_VALUE_data для платежа {payment_id}")
                                    expiry_date_str = format_msk_date(datetime.now(timezone.utc) + timedelta(days=days))
                                    logger.warning(f"YooKassa webhook: используется fallback дата для платежа {payment_id}")

                                # Добавляем информацию о трафике Remnawave, если есть
                                remnawave_traffic_info = subscription_data.get('remnawave_traffic_info')
                                traffic_info_text = ""
                                if remnawave_traffic_info:
                                    added_gb = remnawave_traffic_info.get('added_gb')
                                    if added_gb:
                                        traffic_info_text = f"\n\n📊 Трафик: добавлено {added_gb} GB"

                                tpl = (app_conf.get('text_payment_success') or '').replace('{sub_link}', '')
                                success_message = tpl.format(days=days, expiry_date=expiry_date_str) + traffic_info_text

                                try:
                                    await bot.send_message(
                                        user_id,
                                        success_message,
                                        reply_markup=keyboards.get_back_to_main_keyboard()
                                    )
                                except Exception:
                                    pass
                                logger.info(f"YooKassa webhook: уведомление отправлено пользователю {user_id}")
                            else:
                                logger.warning(f"YooKassa webhook: REDACTED_CONFIG_VALUE_data отсутствует для платежа {payment_id}, отправляем базовое сообщение")
                                if meta.get('registration_type') != 'site':
                                    await bot.send_message(
                                        user_id,
                                        f"✅ Платеж успешно обработан! Подписка продлена на {days} дней.",
                                        reply_markup=keyboards.get_back_to_main_keyboard()
                                    )
                        except Exception as e:
                            logger.error(f"YooKassa webhook: ошибка отправки уведомления пользователю {user_id}: {e}", exc_info=True)
                            try:
                                if meta.get('registration_type') != 'site':
                                    await bot.send_message(
                                        user_id,
                                        f"✅ Платеж успешно обработан! Подписка продлена на {days} дней.",
                                        reply_markup=keyboards.get_back_to_main_keyboard()
                                    )
                            except Exception as e2:
                                logger.error(f"YooKassa webhook: не удалось отправить базовое сообщение: {e2}")
                    else:
                        logger.error(
                            f"YooKassa webhook: grant_REDACTED_CONFIG_VALUE вернул None для {payment_id} "
                            f"(оплачен, подписка не выдана) → failed"
                        )
                        await db_helpers.update_payment_status(payment_id, 'failed')
                        await _notify_payment_grant_failed(
                            user_id,
                            registration_type=meta.get('registration_type'),
                        )
            except Exception as e:
                current = await db_helpers.get_payment(payment_id)
                current_status = current[4] if current and len(current) > 4 else None
                if current_status != 'succeeded':
                    logger.error(
                        f"YooKassa webhook: ошибка обработки платежа {payment_id}: {e}",
                        exc_info=True,
                    )
                    await db_helpers.update_payment_status(payment_id, 'failed')
                    await _notify_payment_grant_failed(
                        user_id,
                        registration_type=meta.get('registration_type'),
                    )
                else:
                    logger.warning(
                        f"YooKassa webhook: ошибка после succeeded для {payment_id} "
                        f"(статус не меняем): {e}"
                    )

    elif event_type == 'payment.canceled':
        payment_status = payment_object.get('status', '').lower()
        if payment_status in ('canceled', 'failed'):
            await db_helpers.update_payment_status(payment_id, 'canceled')
            # Останавливаем polling для отменённых платежей
            if payment_id in active_payment_checkers:
                try:
                    task = active_payment_checkers[payment_id]
                    task.cancel()
                    del active_payment_checkers[payment_id]
                    logger.info(f"YooKassa webhook: остановлен polling для отменённого платежа {payment_id}")
                except Exception as e:
                    logger.debug(f"YooKassa webhook: ошибка при остановке polling: {e}")


async def yookassa_webhook_handler(request: web.Request):
    """
    Обработчик webhook уведомлений от YooKassa.
    YooKassa отправляет уведомления в формате JSON с объектом события.
    """
    try:
        data = await request.json()
        logger.info(f"YooKassa webhook: получено уведомление: {json.dumps(data, ensure_ascii=False)}")
        
        # YooKassa отправляет объект события с типом и объектом платежа
        event_type = data.get('event')
        payment_object = data.get('object', {})
        
        if not event_type or not payment_object:
            logger.warning(f"YooKassa webhook: некорректный формат уведомления")
            return web.Response(status=400, text='Bad Request')
        
        payment_id = payment_object.get('id')
        if not payment_id:
            logger.warning(f"YooKassa webhook: нет payment_id в уведомлении")
            return web.Response(status=400, text='Bad Request')

        if event_type == 'refund.succeeded':
            refund_id = str(payment_id)
            original_id = str(payment_object.get('payment_id') or '').strip()
            refund_state = str(payment_object.get('status') or '').lower()
            if refund_state != 'succeeded' or not original_id:
                return web.Response(status=200, text='OK')
            db_refund_payment = await db_helpers.get_payment(original_id)
            if not db_refund_payment:
                logger.info(f"YooKassa webhook: возврат {refund_id}, платёж {original_id} не найден")
                return web.Response(status=200, text='OK')
            if db_refund_payment[4] == 'refunded':
                return web.Response(status=200, text='OK')
            refund_meta: dict = {}
            if db_refund_payment[6]:
                try:
                    refund_meta = json.loads(db_refund_payment[6]) or {}
                except (json.JSONDecodeError, TypeError):
                    refund_meta = {}
            from src.pay.yookassa import (
                get_site_yookassa_credentials_from_env,
                verify_yookassa_refund_webhook,
            )
            site_shop, site_secret = get_site_yookassa_credentials_from_env()
            refund_ok = await verify_yookassa_refund_webhook(
                refund_id,
                original_id,
                metadata=refund_meta,
                bot_shop_id=app_conf.get('yookassa_shop_id', '') or '',
                bot_secret_key=app_conf.get('yookassa_secret_key', '') or '',
                site_shop_id=site_shop,
                site_secret_key=site_secret,
            )
            if not refund_ok:
                logger.warning(
                    f"YooKassa webhook: API не подтвердил refund.succeeded {refund_id} для {original_id}"
                )
                return web.Response(status=403, text='Refund not verified')
            await db_helpers.update_payment_status(original_id, 'refunded')
            logger.info(f"YooKassa webhook: {original_id} → refunded (refund {refund_id})")
            return web.Response(status=200, text='OK')
        
        # Проверяем, существует ли платеж в БД
        db_payment = await db_helpers.get_payment(payment_id)
        if not db_payment:
            logger.warning(f"YooKassa webhook: платеж {payment_id} не найден в БД")
            return web.Response(status=200, text='OK')  # Возвращаем 200, чтобы YooKassa не повторял запрос

        meta_preview: dict = {}
        if db_payment[6]:
            try:
                meta_preview = json.loads(db_payment[6]) or {}
            except (json.JSONDecodeError, TypeError):
                meta_preview = {}
        webhook_meta = payment_object.get('metadata') or {}
        if isinstance(webhook_meta, dict):
            for key, val in webhook_meta.items():
                if key not in meta_preview or meta_preview.get(key) in (None, ''):
                    meta_preview[key] = val
        recipient_account_id = (payment_object.get('recipient') or {}).get('account_id')

        current_db_status = db_payment[4] if len(db_payment) > 4 else None
        if current_db_status == 'succeeded':
            logger.info(f"YooKassa webhook: платеж {payment_id} уже обработан")
            return web.Response(status=200, text='OK')
        if event_type == 'payment.canceled' and current_db_status == 'canceled':
            return web.Response(status=200, text='OK')

        # Подлинность webhook — через API ЮKassa (разные shop_id бот / сайт).
        if event_type in ('payment.succeeded', 'payment.canceled'):
            from src.pay import (
                get_site_yookassa_credentials_from_env,
                verify_yookassa_payment_webhook,
            )
            site_shop, site_secret = get_site_yookassa_credentials_from_env()
            if event_type == 'payment.succeeded':
                expected_statuses = ('succeeded',)
            else:
                expected_statuses = ('canceled', 'failed')
            api_ok = await verify_yookassa_payment_webhook(
                payment_id,
                expected_statuses=expected_statuses,
                metadata=meta_preview,
                bot_shop_id=app_conf.get('yookassa_shop_id', '') or '',
                bot_secret_key=app_conf.get('yookassa_secret_key', '') or '',
                site_shop_id=site_shop,
                site_secret_key=site_secret,
                webhook_recipient_account_id=recipient_account_id,
            )
            if not api_ok:
                logger.warning(
                    f"YooKassa webhook: API не подтвердил {event_type} для {payment_id}"
                )
                return web.Response(status=403, text='Payment not verified')

        await _yookassa_apply_payment_event(event_type, payment_id, payment_object, db_payment)
        
        return web.Response(status=200, text='OK')
    except Exception as e:
        logger.error(f"YooKassa webhook error: {e}", exc_info=True)
        return web.Response(status=500, text='Internal error')

# Путь к агрегированной БД трафика Remnawave (рядом с vpn_bot.db, заливается вебхуком)


async def _handle_remnawave_node_usage_upload(request: web.Request, body: bytes):
    """Приём агрегированного SQLite ``remnawave.db`` от скрипта на сервере Remnawave.

    Поток: скрипт (в docker-сети Remnawave) читает Postgres, агрегирует трафик по
    ``user_id`` (сумма по всем нодам: за сутки и за всё время), упаковывает в SQLite,
    gzip + HMAC-подпись тем же ``remnawave_webhook_secret`` и POST-ит сюда.

    Здесь: проверяем подпись → (опц.) распаковываем gzip → проверяем магию SQLite →
    атомарно сохраняем в ``remnawave.db`` (рядом с ``vpn_bot.db``). Читатели открывают файл read-only.
    """
    import hmac as _hmac
    import gzip as _gzip
    import tempfile as _tempfile

    await app_conf.load_settings()
    if app_conf.get('remnawave_webhook_enabled', '0') != '1':
        logger.debug("Remnawave node-usage: вебхуки отключены в настройках")
        return web.Response(status=200, text='OK')

    secret = app_conf.get('remnawave_webhook_secret', '')
    if not secret:
        logger.warning("Remnawave node-usage: секрет не настроен")
        return web.Response(status=500, text='Webhook secret not configured')

    # Подпись считается по сырому телу запроса (как пришло, т.е. по gzip-байтам)
    received_sig = (request.headers.get('X-Node-Usage-Signature', '') or '').strip().lower()
    expected_sig = _hmac.new(secret.encode('utf-8'), body, hashlib.sha256).hexdigest().lower()
    if not received_sig or not _hmac.compare_digest(received_sig, expected_sig):
        logger.warning("Remnawave node-usage: неверная подпись")
        return web.Response(status=401, text='Invalid signature')

    # Распаковка gzip (по заголовку или по магии 1f 8b)
    data = body
    is_gzip = request.headers.get('X-Node-Usage-Gzip') == '1' or (len(body) >= 2 and body[:2] == b'\x1f\x8b')
    if is_gzip:
        try:
            data = _gzip.decompress(body)
        except Exception as e:
            logger.error(f"Remnawave node-usage: ошибка распаковки gzip: {e}")
            return web.Response(status=400, text='Bad gzip')

    # Проверка, что это действительно файл SQLite
    if not data.startswith(b'SQLite format 3\x00'):
        logger.warning("Remnawave node-usage: тело не является SQLite-файлом")
        return web.Response(status=400, text='Bad payload')

    # Атомарная запись в remnawave.db (рядом с vpn_bot.db)
    target = REMNAWAVE_DB_PATH
    try:
        fd, tmp_path = _tempfile.mkstemp(dir=os.path.dirname(target), suffix='.tmp')
        try:
            with os.fdopen(fd, 'wb') as f:
                f.write(data)
            os.replace(tmp_path, target)
        except Exception:
            try:
                os.unlink(tmp_path)
            except Exception:
                pass
            raise
    except Exception as e:
        logger.error(f"Remnawave node-usage: не удалось сохранить файл: {e}", exc_info=True)
        return web.Response(status=500, text='Write failed')

    logger.info(f"Remnawave node-usage: сохранён remnawave.db ({len(data)} байт) → {target}")
    db_helpers.schedule_sync_remnawave_traffic_to_users()
    return web.Response(status=200, text='OK')


class _RemnawaveWebhookUser:
    """Поля user.* webhook — идентификация только по numeric ``id`` (Remnawave 3.0)."""

    def __init__(self, raw: dict):
        self.id = raw.get('id')
        self.traffic_limit_bytes = int(
            raw.get('trafficLimitBytes') or raw.get('traffic_limit_bytes') or 0
        )
        ut = raw.get('userTraffic') or raw.get('user_traffic') or {}
        used = 0
        if isinstance(ut, dict):
            used = int(ut.get('usedTrafficBytes') or ut.get('used_traffic_bytes') or 0)
        self.user_traffic = SimpleNamespace(used_traffic_bytes=used)

    @property
    def used_traffic_bytes(self) -> int:
        return int(getattr(self.user_traffic, 'used_traffic_bytes', 0) or 0)


def _validate_remnawave_webhook_signature(body_str: str, headers: dict, secret: str) -> bool:
    from remnawave.controllers.webhooks import WebhookUtility
    try:
        return WebhookUtility.validate_webhook_with_headers(body_str, headers, secret)
    except ValueError:
        return False


def _parse_remnawave_user_webhook(body_str: str) -> tuple[str, _RemnawaveWebhookUser] | None:
    try:
        raw = json.loads(body_str)
    except (json.JSONDecodeError, TypeError):
        return None
    event = str(raw.get('event') or '').strip()
    data = raw.get('data')
    if not event or not isinstance(data, dict):
        return None
    if data.get('id') is None:
        return None
    return event, _RemnawaveWebhookUser(data)


async def _remnawave_webhook_resolve_local_user(user_data) -> Optional[dict]:
    """Клиент из webhook принадлежит этому боту — ищем по Remnawave user id (UserDto.id).

    Сопоставление: webhook ``user_data.id`` → ``users.remnawave_user_id``.
    При одной панели и нескольких ботах webhook уходит во все инстансы; обрабатывает
    только тот, у кого есть эта запись в vpn_bot.db.
    """
    rw_user_id = getattr(user_data, 'id', None)
    if rw_user_id is None:
        return None
    return await db_helpers.get_user_by_remnawave_user_id(rw_user_id)


# Обработчик вебхуков от Remnawave
async def remnawave_webhook_handler(request: web.Request):
    """Обработчик вебхуков от Remnawave.

    Две ветки на одном пути:
      • X-Node-Usage: 1 → приём агрегированного SQLite-файла remnawave.db
        (трафик по user_id, см. _handle_remnawave_node_usage_upload).
      • иначе → официальный вебхук Remnawave (``user.limited``, ``user.first_connected``).
    """
    try:
        body = await request.read()

        # Ветка приёма remnawave.db (бинарный SQLite/gzip) — ДО decode,
        # потому что бинарь не декодируется в utf-8.
        if request.headers.get('X-Node-Usage') == '1':
            return await _handle_remnawave_node_usage_upload(request, body)

        body_str = body.decode('utf-8')
        
        # Ранний выход: извлекаем event из JSON без полной валидации
        _HANDLED_EVENTS = frozenset({"user.limited", "user.first_connected"})
        try:
            raw = json.loads(body_str)
            event = raw.get('event', '')
            if event not in _HANDLED_EVENTS:
                logger.debug(f"Remnawave webhook: событие {event} — игнорируем")
                return web.Response(status=200, text='OK')
        except (json.JSONDecodeError, TypeError):
            pass  # Невалидный JSON — пойдём в полную обработку, там будет 401
        
        # Только для обрабатываемых событий: загружаем настройки и валидируем
        await app_conf.load_settings()
        webhook_enabled = app_conf.get('remnawave_webhook_enabled', '0') == '1'
        if not webhook_enabled:
            logger.debug("Remnawave webhook: вебхуки отключены в настройках")
            return web.Response(status=200, text='OK')
        
        webhook_secret = app_conf.get('remnawave_webhook_secret', '')
        if not webhook_secret:
            logger.warning("Remnawave webhook: секретный ключ не настроен")
            return web.Response(status=500, text='Webhook secret not configured')
        
        headers = dict(request.headers)

        if not _validate_remnawave_webhook_signature(body_str, headers, webhook_secret):
            logger.warning("Remnawave webhook: невалидная подпись вебхука")
            return web.Response(status=401, text='Invalid signature')

        parsed = _parse_remnawave_user_webhook(body_str)
        if not parsed:
            logger.warning("Remnawave webhook: не удалось разобрать user.* payload (нужен data.id)")
            return web.Response(status=400, text='Bad payload')

        event, user_data = parsed

        local_user = await _remnawave_webhook_resolve_local_user(user_data)
        if not local_user:
            logger.info(
                f"Remnawave webhook: {event} для rw_user_id={user_data.id} — "
                f"клиент не найден в БД этого бота, пропуск"
            )
            return web.Response(status=200, text='OK')

        telegram_id = local_user.get('telegram_id')
        if not telegram_id:
            logger.warning(
                f"Remnawave webhook: rw_user_id={user_data.id} найден в БД, "
                f"но telegram_id пуст — пропуск"
            )
            return web.Response(status=200, text='OK')
        telegram_id = int(telegram_id)
        
        if event == "user.first_connected":
            logger.info(f"Remnawave webhook: обработка user.first_connected для {telegram_id}")
            await _apply_referral_join_bonus(
                telegram_id,
                log_prefix="Remnawave, user.first_connected",
            )
            return web.Response(status=200, text='OK')
        
        logger.info(f"Remnawave webhook: обработка user.limited для {telegram_id}")
        await handle_traffic_exhausted(local_user, user_data)
        
        return web.Response(status=200, text='OK')
        
    except Exception:
        logger.exception("Remnawave webhook error")
        return web.Response(status=500, text='Internal error')


async def handle_traffic_exhausted(local_user: dict, user_data):
    """Обработка события окончания трафика"""
    try:
        telegram_id = int(local_user['telegram_id'])
        user_ref = local_user.get('remnawave_user_id')
        if not user_ref:
            logger.warning(
                f"Remnawave webhook: у telegram_id={telegram_id} нет remnawave_user_id — пропуск NO LIMIT+"
            )
            return

        logger.info(
            f"Remnawave webhook: обработка окончания трафика для пользователя {telegram_id} "
            f"(user_ref={user_ref}, rw_user_id={local_user.get('remnawave_user_id')})"
        )

        has_subscription_payment = await db_helpers.user_has_succeeded_subscription_payment(telegram_id)
        exhausted_squad_uuid = app_conf.get('remnawave_traffic_exhausted_squad_uuid', '').strip()
        trial_nl_enabled = str(app_conf.get('remnawave_no_limit_plus_on_trial', '0')).strip().lower() in (
            '1', 'true', 'yes', 'on',
        )
        apply_no_limit_plus = bool(exhausted_squad_uuid) and (
            has_subscription_payment or trial_nl_enabled
        )

        if not apply_no_limit_plus:
            if not has_subscription_payment and not trial_nl_enabled:
                logger.info(
                    f"Remnawave webhook: у {telegram_id} нет успешного продления подписки — "
                    f"NO LIMIT+ не применяем, уведомление text_remnawave_traffic_trial"
                )
            else:
                logger.info(
                    f"Remnawave webhook: squad UUID не указан, отправляем только уведомление "
                    f"пользователю {telegram_id} без изменения трафика"
                )
        else:
            # Если squad UUID указан, выполняем полную обработку: сброс трафика, безлимит, смена squad
            logger.info(f"Remnawave webhook: squad UUID указан ({exhausted_squad_uuid}), выполняем полную обработку для пользователя {telegram_id}")
            
            # Сбрасываем трафик на 0
            reset_result = await remnawave_manager_instance.reset_user_traffic(user_ref, apply_default_squad=False)
            if not reset_result:
                logger.error(f"Remnawave webhook: не удалось сбросить трафик для пользователя {telegram_id}")
            
            try:
                import re
                from uuid import UUID
                from remnawave.models import UpdateUserBodyDto
                
                current_user = await remnawave_manager_instance._get_user_model(user_ref)
                if not current_user:
                    logger.error(f"Remnawave webhook: не удалось получить пользователя {user_ref} после сброса трафика")
                    return
                
                update_data = {
                    "id": current_user.id,
                    "expire_at": current_user.expire_at,
                    "traffic_limit_strategy": current_user.traffic_limit_strategy,
                    "description": current_user.description,
                    "email": current_user.email,
                    "telegram_id": current_user.telegram_id,
                    "hwid_device_limit": current_user.hwid_device_limit,
                }
                
                # Устанавливаем трафик в безлимит (0 = безлимит)
                update_data["traffic_limit_bytes"] = 0
                
                # Убираем статус LIMITED, если он есть
                if current_user.status in ["EXPIRED", "LIMITED"]:
                    update_data["status"] = None
                else:
                    update_data["status"] = current_user.status
                
                # Обрабатываем tag
                if current_user.tag and re.match(r"^[A-Z0-9_]+$", current_user.tag):
                    update_data["tag"] = current_user.tag
                else:
                    update_data["tag"] = None
                
                # Применяем squad для окончания трафика
                squad_uuids_list = []
                try:
                    squad_uuids_str = [s.strip() for s in exhausted_squad_uuid.split(',')]
                    for squad_uuid_str in squad_uuids_str:
                        if squad_uuid_str:
                            squad_uuid_obj = UUID(squad_uuid_str)
                            squad_uuids_list.append(squad_uuid_obj)
                    
                    if squad_uuids_list:
                        update_data["active_internal_squads"] = squad_uuids_list
                        logger.info(f"Remnawave webhook: будет применен squad {exhausted_squad_uuid} для пользователя {telegram_id}")
                except ValueError as e:
                    logger.warning(f"Remnawave webhook: неверный формат UUID для exhausted squad: {exhausted_squad_uuid}, ошибка: {e}")
                
                # Обновляем пользователя
                update_request = UpdateUserBodyDto(**update_data)
                updated_user = await remnawave_manager_instance._sdk.users.update_user(update_request)
                logger.info(f"Remnawave webhook: обновлен пользователь {telegram_id} - трафик установлен в безлимит, статус сброшен, squad изменен")
                
            except Exception as e:
                logger.error(f"Remnawave webhook: ошибка обновления пользователя при окончании трафика: {e}", exc_info=True)
        
        # Форматируем информацию о трафике
        # Получаем использованный трафик из user_traffic (правильный способ для новой структуры Remnawave)
        used_traffic_bytes = 0
        try:
            # Пробуем получить через свойство used_traffic_bytes (backward compatibility property)
            if hasattr(user_data, 'used_traffic_bytes'):
                used_bytes_value = user_data.used_traffic_bytes
                used_traffic_bytes = float(used_bytes_value) if used_bytes_value else 0
            # Или через user_traffic объект напрямую
            elif hasattr(user_data, 'user_traffic'):
                user_traffic = getattr(user_data, 'user_traffic', None)
                if user_traffic:
                    used_bytes_value = getattr(user_traffic, 'used_traffic_bytes', 0)
                    used_traffic_bytes = float(used_bytes_value) if used_bytes_value else 0
            # Или напрямую (старый способ)
            else:
                used_bytes_value = getattr(user_data, 'traffic_used_bytes', 0)
                used_traffic_bytes = float(used_bytes_value) if used_bytes_value else 0
        except Exception as e:
            logger.warning(f"Remnawave webhook: ошибка получения used_traffic_bytes: {e}, используем 0")
            used_traffic_bytes = 0
        
        used_gb = used_traffic_bytes / (1024 ** 3) if used_traffic_bytes > 0 else 0
        limit_gb = user_data.traffic_limit_bytes / (1024 ** 3) if user_data.traffic_limit_bytes > 0 else 0
        
        if has_subscription_payment or apply_no_limit_plus:
            message_template = app_conf.get(
                'text_remnawave_traffic_exhausted',
                '⚠️ <b>Трафик закончился</b>\n\n📊 Использовано: {used_gb:.2f} GB из {limit_gb:.2f} GB\n\nБезлимитные серверы все равно доступны.\n\nДля продолжения пользования:\n• Докупите GB\n• Продлите подписку\n\nДля продления вернитесь на главную.'
            )
            try:
                message = message_template.format(used_gb=used_gb, limit_gb=limit_gb)
            except (KeyError, ValueError) as e:
                logger.warning(f"Remnawave webhook: ошибка форматирования сообщения: {e}, используем шаблон по умолчанию")
                message = (
                    f"⚠️ <b>Трафик закончился</b>\n\n"
                    f"📊 Использовано: {used_gb:.2f} GB из {limit_gb:.2f} GB\n\n"
                    f"Безлимитные серверы все равно доступны.\n\n"
                    f"Для продолжения пользования:\n"
                    f"• Докупите GB\n"
                    f"• Продлите подписку\n\n"
                    f"Для продления вернитесь на главную."
                )
            keyboard = InlineKeyboardMarkup(inline_keyboard=[
                [btn('btn_traffic_renewal', callback_data='traffic_renewal_choose_payment')],
                [btn('btn_back_to_main', callback_data='back_to_main')],
            ])
        else:
            message_template = app_conf.get(
                'text_remnawave_traffic_trial',
                '⚠️ <b>Трафик закончился</b>\n\n📊 Использовано: {used_gb:.2f} GB из {limit_gb:.2f} GB\n\nЧтобы продолжить пользоваться сервисом, продлите подписку.',
            )
            try:
                message = message_template.format(used_gb=used_gb, limit_gb=limit_gb)
            except (KeyError, ValueError) as e:
                logger.warning(f"Remnawave webhook: ошибка форматирования trial-сообщения: {e}, используем шаблон по умолчанию")
                message = (
                    f"⚠️ <b>Трафик закончился</b>\n\n"
                    f"📊 Использовано: {used_gb:.2f} GB из {limit_gb:.2f} GB\n\n"
                    f"Чтобы продолжить пользоваться сервисом, продлите подписку."
                )
            keyboard = InlineKeyboardMarkup(inline_keyboard=[
                [btn('btn_renew_sub', callback_data='renew_choose_payment')],
                [btn('btn_back_to_main', callback_data='back_to_main')],
            ])
        
        # Отправляем сообщение пользователю
        await bot.send_message(
            telegram_id,
            message,
            reply_markup=keyboard,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        logger.info(f"Remnawave webhook: отправлено уведомление об окончании трафика пользователю {telegram_id}")
        
    except Exception as e:
        logger.error(f"Remnawave webhook: ошибка обработки окончания трафика для пользователя {telegram_id}: {e}", exc_info=True)


async def wata_webhook_handler(request: web.Request):
    """Wata H2H: webhook оплаты/отказа. Сырое тело JSON + заголовок X-Signature (RSA-SHA512)."""
    try:
        raw = await request.read()
    except Exception as e:
        logger.error(f"WATA webhook: не удалось прочитать тело: {e}")
        return web.Response(status=400, text="bad request")

    sig = (
        request.headers.get("X-Signature")
        or request.headers.get("x-signature")
        or ""
    ).strip()

    skip_verify = os.getenv("WATA_WEBHOOK_SKIP_VERIFY", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )

    try:
        from src.pay.wata import (
            decode_wata_webhook_json,
            fetch_wata_public_key_pem,
            verify_wata_webhook_signature,
        )

        if skip_verify:
            logger.warning(
                "WATA webhook: WATA_WEBHOOK_SKIP_VERIFY — подпись не проверяется"
            )
        else:
            pem = await fetch_wata_public_key_pem()
            if not pem or not verify_wata_webhook_signature(raw, sig, pem):
                logger.warning(
                    "WATA webhook: неверная подпись или не удалось получить public-key"
                )
                return web.Response(status=401, text="invalid signature")

        data, dec_err = decode_wata_webhook_json(raw)
        if not data:
            logger.warning(f"WATA webhook: некорректный JSON: {dec_err}")
            return web.Response(status=400, text="bad json")

        kind = (data.get("kind") or "").strip()
        tx_status = (data.get("transactionStatus") or "").strip()
        order_id = (data.get("orderId") or "").strip()

        logger.info(
            "WATA webhook: "
            f"kind={kind!r} status={tx_status!r} orderId={order_id!r} "
            f"transactionId={data.get('transactionId')!r}"
        )

        if kind == "Refund":
            if tx_status == "Paid" and order_id:
                db_payment = await db_helpers.get_payment(order_id)
                if db_payment and db_payment[4] != "refunded":
                    await db_helpers.update_payment_status(order_id, "refunded")
                    logger.info(
                        f"WATA webhook: {order_id} → refunded "
                        f"(transactionId={data.get('transactionId')!r})"
                    )
            elif tx_status == "Declined":
                logger.info(
                    f"WATA webhook: возврат отклонён orderId={order_id!r} "
                    f"error={data.get('errorCode')!r}"
                )
            return web.Response(status=200, text="OK")

        if kind != "Payment":
            return web.Response(status=200, text="OK")

        if tx_status in ("Created", "Pending"):
            return web.Response(status=200, text="OK")

        if not order_id:
            logger.warning("WATA webhook: пустой orderId — пропуск")
            return web.Response(status=200, text="OK")

        payment_id = order_id
        db_payment = await db_helpers.get_payment(payment_id)
        if not db_payment:
            return web.Response(status=200, text="OK")

        if db_payment[4] == "succeeded":
            return web.Response(status=200, text="OK")

        if tx_status == "Declined":
            await db_helpers.update_payment_status(payment_id, "canceled")
            if payment_id in active_payment_checkers:
                try:
                    task = active_payment_checkers[payment_id]
                    task.cancel()
                    del active_payment_checkers[payment_id]
                except Exception:
                    pass
            return web.Response(status=200, text="OK")

        if tx_status != "Paid":
            return web.Response(status=200, text="OK")

        if not await db_helpers.try_mark_payment_as_processing(payment_id):
            logger.info(
                f"WATA webhook: платеж {payment_id} уже обрабатывается или обработан"
            )
            return web.Response(status=200, text="OK")

        try:
            meta = json.loads(db_payment[6]) if db_payment[6] else {}
            user_id = int(meta.get("telegram_user_id") or db_payment[1])

            payment_type = meta.get("payment_type")

            if payment_type == "traffic_renewal":
                logger.info(
                    f"WATA webhook: продление трафика payment_id={payment_id}"
                )
                await process_successful_payment(user_id, payment_id, meta)
            elif payment_type == "device_limit_upgrade":
                logger.info(
                    f"WATA webhook: device_limit_upgrade payment_id={payment_id}"
                )
                await process_successful_payment(user_id, payment_id, meta)
            else:
                days = int(
                    meta.get("REDACTED_CONFIG_VALUE_days")
                    or app_conf.get("REDACTED_CONFIG_VALUE_days", 30)
                )
                limit_ip = int(meta.get("limit_ip") or 0)

                traffic_gb_to_add = None
                if "tariff_id" in meta:
                    tariff_id = meta.get("tariff_id")
                    if tariff_id:
                        try:
                            tariff = await db_helpers.get_tariff_by_id(tariff_id)
                            if tariff:
                                traffic_gb_to_add = (
                                    tariff.get("traffic_gb", 0) or 0
                                )
                                if traffic_gb_to_add > 0:
                                    logger.info(
                                        f"WATA webhook: тариф {tariff_id} "
                                        f"+{traffic_gb_to_add} GB"
                                    )
                        except Exception as e:
                            logger.warning(
                                f"WATA webhook: tariff {tariff_id}: {e}"
                            )

                subscription_data = await grant_subscription(
                    user_id,
                    days,
                    is_trial=False,
                    limit_ip=limit_ip,
                    traffic_gb_to_add=traffic_gb_to_add,
                )
                if subscription_data:
                    await db_helpers.update_payment_status(
                        payment_id, "succeeded"
                    )

                    if payment_id in active_payment_checkers:
                        try:
                            task = active_payment_checkers[payment_id]
                            task.cancel()
                            del active_payment_checkers[payment_id]
                            logger.info(
                                f"WATA webhook: остановлен polling для {payment_id}"
                            )
                        except Exception as e:
                            logger.debug(
                                f"WATA webhook: остановка polling: {e}"
                            )

                    try:
                        amount_rub = float((db_payment or [None, None, 0])[2] or 0)
                        currency = str(
                            (db_payment or [None, None, None, ""])[3] or ""
                        ).upper()
                        await _apply_partner_and_referral(
                            payer_user_id=user_id,
                            payment_id=payment_id,
                            amount_rub=amount_rub,
                            currency=currency or "RUB",
                            log_prefix="Wata, webhook",
                        )
                    except Exception as e:
                        logger.error(
                            f"Партнёрка/реферал (Wata, webhook) ошибка: {e}"
                        )

                    try:
                        if subscription_data:
                            expiry_date = subscription_data.get("expiry_date")
                            if expiry_date and isinstance(
                                expiry_date, datetime
                            ):
                                expiry_date_str = format_msk_date(expiry_date)
                            else:
                                if expiry_date:
                                    logger.warning(
                                        "WATA webhook: expiry_date не datetime"
                                    )
                                else:
                                    logger.warning(
                                        "WATA webhook: нет expiry_date в REDACTED_CONFIG_VALUE_data"
                                    )
                                expiry_date_str = format_msk_date(
                                    datetime.now(timezone.utc)
                                    + timedelta(days=days)
                                )

                            remnawave_traffic_info = subscription_data.get(
                                "remnawave_traffic_info"
                            )
                            traffic_info_text = ""
                            if remnawave_traffic_info:
                                added_gb = remnawave_traffic_info.get(
                                    "added_gb"
                                )
                                if added_gb:
                                    traffic_info_text = (
                                        f"\n\n📊 Трафик: добавлено {added_gb} GB"
                                    )

                            tpl = (
                                app_conf.get("text_payment_success") or ""
                            ).replace("{sub_link}", "")
                            success_message = (
                                tpl.format(
                                    days=days, expiry_date=expiry_date_str
                                )
                                + traffic_info_text
                            )

                            await bot.send_message(
                                user_id,
                                success_message,
                                reply_markup=keyboards.get_back_to_main_keyboard(),
                            )
                            logger.info(
                                f"WATA webhook: уведомление отправлено user={user_id}"
                            )
                        else:
                            await bot.send_message(
                                user_id,
                                f"✅ Платеж успешно обработан! Подписка продлена на {days} дней.",
                                reply_markup=keyboards.get_back_to_main_keyboard(),
                            )
                    except Exception as e:
                        logger.error(
                            f"WATA webhook: ошибка уведомления user={user_id}: {e}",
                            exc_info=True,
                        )
                        try:
                            await bot.send_message(
                                user_id,
                                f"✅ Платеж успешно обработан! Подписка продлена на {days} дней.",
                                reply_markup=keyboards.get_back_to_main_keyboard(),
                            )
                        except Exception as e2:
                            logger.error(
                                f"WATA webhook: fallback сообщение не отправлено: {e2}"
                            )
                else:
                    logger.error(
                        f"WATA webhook: grant_REDACTED_CONFIG_VALUE вернул None для {payment_id} "
                        f"(оплачен, подписка не выдана) → failed"
                    )
                    await db_helpers.update_payment_status(
                        payment_id, "failed"
                    )
                    await _notify_payment_grant_failed(
                        user_id,
                        registration_type=meta.get('registration_type'),
                    )
        except Exception as e:
            current = await db_helpers.get_payment(payment_id)
            current_status = (
                current[4] if current and len(current) > 4 else None
            )
            if current_status != "succeeded":
                logger.error(
                    f"WATA webhook: ошибка обработки {payment_id}: {e}",
                    exc_info=True,
                )
                await db_helpers.update_payment_status(
                    payment_id, "failed"
                )
                await _notify_payment_grant_failed(
                    user_id,
                    registration_type=meta.get('registration_type'),
                )
            else:
                logger.warning(
                    f"WATA webhook: ошибка после succeeded {payment_id}: {e}"
                )
            raise

        return web.Response(status=200, text="OK")
    except Exception as e:
        logger.error(f"WATA webhook: {e}", exc_info=True)
        return web.Response(status=500, text="Internal error")


async def paydex_webhook_handler(request: web.Request):
    """Вебхук Paydex: invoice.paid выдаёт услугу, refund.succeeded ставит «Возврат»."""
    try:
        raw = await request.read()
        secret = str(app_conf.get('paydex_webhook_secret') or '').strip()
        signature = request.headers.get('X-Paydex-Signature', '')
        timestamp = request.headers.get('X-Paydex-Timestamp', '')
        from src.pay.paydex import (
            fetch_paydex_invoice,
            paydex_webhook_fresh,
            verify_paydex_webhook_signature,
        )
        if not paydex_webhook_fresh(timestamp) or not verify_paydex_webhook_signature(raw, signature, secret):
            logger.warning("Paydex webhook: подпись или время не прошли проверку")
            return web.Response(status=401, text='Unauthorized')
        try:
            data = json.loads(raw.decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return web.Response(status=400, text='Bad Request')
        event = str(data.get('event') or request.headers.get('X-Paydex-Event') or '').strip()
        payload = data.get('data') if isinstance(data.get('data'), dict) else {}
        invoice = payload.get('invoice') if isinstance(payload.get('invoice'), dict) else {}
        order_id = str(invoice.get('orderId') or '').strip()
        invoice_id = str(invoice.get('id') or '').strip()
        logger.info(f"Paydex webhook: event={event} orderId={order_id} invoice={invoice_id}")

        if event.startswith('payout.'):
            return web.Response(status=200, text='OK')
        if not order_id:
            return web.Response(status=200, text='OK')
        db_payment = await db_helpers.get_payment(order_id)
        if not db_payment:
            logger.info(f"Paydex webhook: платёж {order_id} не найден")
            return web.Response(status=200, text='OK')

        if event == 'refund.failed':
            logger.info(f"Paydex webhook: возврат не прошёл для {order_id}")
            return web.Response(status=200, text='OK')

        if event == 'refund.succeeded':
            if db_payment[4] != 'refunded':
                await db_helpers.update_payment_status(order_id, 'refunded')
                logger.info(f"Paydex webhook: {order_id} → refunded")
            return web.Response(status=200, text='OK')

        if event in ('invoice.failed', 'invoice.expired'):
            if db_payment[4] not in ('succeeded', 'refunded', 'processing'):
                await db_helpers.update_payment_status(order_id, 'canceled')
            return web.Response(status=200, text='OK')

        if event != 'invoice.paid':
            return web.Response(status=200, text='OK')
        if db_payment[4] in ('succeeded', 'refunded'):
            return web.Response(status=200, text='OK')

        api_key = str(app_conf.get('paydex_secret_key') or '').strip()
        confirmed = await fetch_paydex_invoice(api_key, invoice_id)
        if not confirmed or str(confirmed.get('orderId') or '').strip() != order_id:
            logger.warning(f"Paydex webhook: сверка счёта не удалась для {order_id}")
            return web.Response(status=500, text='verify failed')
        if str(confirmed.get('status') or '').lower() != 'paid':
            logger.info(f"Paydex webhook: счёт {order_id} ещё не paid ({confirmed.get('status')})")
            return web.Response(status=200, text='OK')

        try:
            from src.pay.paid_instrument import instrument_from_paydex
            paid_slug = instrument_from_paydex(confirmed.get('method'))
            if paid_slug:
                await db_helpers.set_payment_paid_instrument(
                    order_id, paid_slug, raw=str(confirmed.get('method') or ''),
                )
        except Exception as e:
            logger.warning(f"Paydex webhook: способ оплаты не записан {order_id}: {e}")

        if not await db_helpers.try_mark_payment_as_processing(order_id):
            return web.Response(status=200, text='OK')
        meta = {}
        if db_payment[6]:
            try:
                meta = json.loads(db_payment[6]) or {}
            except (json.JSONDecodeError, TypeError):
                meta = {}
        user_id = int(meta.get('telegram_user_id') or db_payment[1])
        await process_successful_payment(user_id, order_id, meta)
        return web.Response(status=200, text='OK')
    except Exception as e:
        logger.error(f"Paydex webhook error: {e}", exc_info=True)
        return web.Response(status=500, text='Internal error')


web_app.router.add_post('/platega/callback', platega_callback_handler)
web_app.router.add_post('/paydex/webhook', paydex_webhook_handler)
web_app.router.add_post('/wata/webhook', wata_webhook_handler)
web_app.router.add_get('/yoomoney/test', lambda r: web.Response(text="YooMoney webhook server is running!"))
web_app.router.add_post('/yookassa/webhook', yookassa_webhook_handler)
web_app.router.add_post('/remnawave/webhook', remnawave_webhook_handler)


# API endpoint для перезагрузки настроек (только локально)
async def api_reload_settings(request: web.Request):
    """Перезагрузка настроек бота через API (только для localhost)"""
    try:
        # Проверяем, что запрос приходит только с localhost
        # Учитываем как прямой доступ, так и доступ через nginx proxy
        remote_host = request.remote
        x_real_ip = request.headers.get('X-Real-IP', '')
        x_forwarded_for = request.headers.get('X-Forwarded-For', '')
        
        # Разрешенные IP адреса для localhost
        allowed_hosts = ('REDACTED_CONFIG_VALUE', '::1', 'localhost')
        
        # Проверяем remote_host (прямой доступ)
        # Проверяем X-Real-IP (если запрос через nginx)
        # Проверяем первый IP в X-Forwarded-For (если запрос через цепочку прокси)
        is_localhost = (
            remote_host in allowed_hosts or
            x_real_ip in allowed_hosts or
            (x_forwarded_for and x_forwarded_for.split(',')[0].strip() in allowed_hosts)
        )
        
        if not is_localhost:
            logger.warning(f"API reload-settings: отклонен запрос - remote={remote_host}, X-Real-IP={x_real_ip}, X-Forwarded-For={x_forwarded_for} (разрешен только localhost)")
            return web.json_response({'success': False, 'error': 'Access denied. Only localhost allowed.'}, status=403)
        
        logger.info(f"API reload-settings: получен запрос на перезагрузку настроек от localhost (remote={remote_host}, X-Real-IP={x_real_ip})")
        await app_conf.load_settings()
        await apply_bot_session_from_settings(dp)
        logger.success("API reload-settings: настройки успешно перезагружены")
        return web.json_response({'success': True, 'message': 'Settings reloaded successfully'})
    except Exception as e:
        logger.error(f"API reload-settings: ошибка при перезагрузке настроек: {e}")
        return web.json_response({'success': False, 'error': str(e)}, status=500)

web_app.router.add_post('/api/reload-settings', api_reload_settings)


# API endpoint для выдачи пробного периода от website (только локально)
async def api_grant_trial(request: web.Request):
    """Выдаёт пробный период пользователю. Вызывается с website по loopback."""
    try:
        remote_host = request.remote
        x_real_ip = request.headers.get('X-Real-IP', '')
        x_forwarded_for = request.headers.get('X-Forwarded-For', '')
        allowed_hosts = ('REDACTED_CONFIG_VALUE', '::1', 'localhost')
        is_localhost = (
            remote_host in allowed_hosts or
            x_real_ip in allowed_hosts or
            (x_forwarded_for and x_forwarded_for.split(',')[0].strip() in allowed_hosts)
        )
        if not is_localhost:
            logger.warning(f"API grant-trial: отклонен запрос от {remote_host}")
            return web.json_response({'ok': False, 'error': 'Access denied'}, status=403)

        data = await request.json()
        user_id = data.get('user_id')
        if not user_id or not isinstance(user_id, int):
            return web.json_response({'ok': False, 'error': 'Неверный user_id'}, status=400)

        # Читаем настройки триала из app_conf (те же что использует бот)
        trial_days = int(app_conf.get('trial_days', 3) or 3)
        trial_limit_ip = int(app_conf.get('trial_limit_ip', 1) or 1)

        if trial_days <= 0:
            return web.json_response({'ok': False, 'error': 'Триал отключён'}, status=400)

        # Проверяем что пользователь существует и триал ещё не выдавался
        user_row = await db_helpers.get_user(user_id)
        if not user_row:
            return web.json_response({'ok': False, 'error': 'Пользователь не найден'}, status=404)
        if user_row.get('is_trial_used'):
            logger.info(f"[TRIAL-API] user={user_id} — триал уже использован, пропускаем")
            return web.json_response({'ok': False, 'error': 'Триал уже использован'}, status=409)
        if await db_helpers.get_active_subscription(user_id):
            logger.info(f"[TRIAL-API] user={user_id} — активная подписка уже есть")
            return web.json_response({'ok': False, 'error': 'Подписка уже активна'}, status=409)

        result = await grant_subscription(
            user_id=user_id,
            days_to_add=trial_days,
            is_trial=True,
            limit_ip=trial_limit_ip,
        )
        if result:
            logger.success(f"[TRIAL-API] Триал {trial_days}д выдан user={user_id} limit_ip={trial_limit_ip}")
            return web.json_response({'ok': True, 'trial_days': trial_days})
        else:
            logger.error(f"[TRIAL-API] grant_REDACTED_CONFIG_VALUE вернул None для user={user_id}")
            return web.json_response({'ok': False, 'error': 'Ошибка выдачи триала'}, status=500)

    except Exception as e:
        logger.error(f"[TRIAL-API] Ошибка: {e}", exc_info=True)
        return web.json_response({'ok': False, 'error': str(e)}, status=500)

web_app.router.add_post('/api/grant-trial', api_grant_trial)


async def api_redeem_promo_code(request: web.Request):
    """Активация промокода для website (loopback). Та же логика, что в Telegram-боте."""
    try:
        if not _api_is_localhost(request):
            logger.warning(f"API redeem-promo-code: отклонен запрос от {request.remote}")
            return web.json_response({'ok': False, 'error': 'Access denied'}, status=403)

        if app_conf.get('show_payment_promo_code', '1') != '1':
            return web.json_response({'ok': False, 'error': 'disabled', 'error_message': 'Оплата кодом временно недоступна.'}, status=403)

        data = await request.json()
        user_id = data.get('user_id')
        code = str(data.get('code') or '').strip().upper()
        if not user_id or not isinstance(user_id, int):
            return web.json_response({'ok': False, 'error': 'invalid_user'}, status=400)
        if not code:
            return web.json_response({'ok': False, 'error': 'empty_code', 'error_message': 'Введите код оплаты'}, status=400)

        user_row = await db_helpers.get_user(user_id)
        if not user_row:
            return web.json_response({'ok': False, 'error': 'user_not_found'}, status=404)
        if user_row.get('is_blocked'):
            return web.json_response({'ok': False, 'error': 'blocked', 'error_message': 'Аккаунт заблокирован'}, status=403)

        redeem = await db_helpers.redeem_promo_code(code, user_id)
        if not redeem.get('ok'):
            reason = redeem.get('error')
            if reason == 'not_found':
                msg = app_conf.get('text_promo_code_invalid', 'Неверный промокод')
            elif reason in ('inactive', 'limit_reached', 'already_used_by_user'):
                msg = app_conf.get('text_promo_code_already_used', 'Промокод уже использован')
            else:
                msg = 'Не удалось применить код. Попробуйте позже.'
            return web.json_response({'ok': False, 'error': reason, 'error_message': msg}, status=400)

        days_to_add = redeem.get('days') or app_conf.get('promo_code_REDACTED_CONFIG_VALUE_days', 30)
        try:
            days_to_add = int(days_to_add)
        except (TypeError, ValueError):
            days_to_add = 30
        traffic_gb = _promo_traffic_gb(redeem)

        subscription_data = await _grant_promo_subscription(user_id, days_to_add, traffic_gb)
        if not subscription_data:
            logger.error(f"[PROMO-API] grant_REDACTED_CONFIG_VALUE вернул None для user={user_id} code={code}")
            return web.json_response(
                {'ok': False, 'error': 'grant_failed', 'error_message': 'Не удалось активировать подписку. Обратитесь в поддержку.'},
                status=500,
            )

        expiry_fmt = format_msk_date(subscription_data['expiry_date'])
        message = _promo_success_text(code, days_to_add, subscription_data['expiry_date'], traffic_gb)

        logger.success(
            f"[PROMO-API] Код {code} активирован user={user_id} +{days_to_add}d"
            + (f" +{traffic_gb}GB" if traffic_gb else "")
        )
        return web.json_response({
            'ok': True,
            'message': message,
            'days': days_to_add,
            'traffic_gb': traffic_gb,
            'expiry_date': expiry_fmt,
            'code': code,
        })

    except Exception as e:
        logger.error(f"[PROMO-API] Ошибка: {e}", exc_info=True)
        return web.json_response({'ok': False, 'error': 'exception', 'error_message': str(e)}, status=500)


web_app.router.add_post('/api/redeem-promo-code', api_redeem_promo_code)


def _api_is_localhost(request: web.Request) -> bool:
    """True если запрос пришёл с loopback (как у /api/grant-trial)."""
    remote_host = request.remote
    x_real_ip = request.headers.get('X-Real-IP', '')
    x_forwarded_for = request.headers.get('X-Forwarded-For', '')
    allowed_hosts = ('REDACTED_CONFIG_VALUE', '::1', 'localhost')
    return (
        remote_host in allowed_hosts or
        x_real_ip in allowed_hosts or
        (x_forwarded_for and x_forwarded_for.split(',')[0].strip() in allowed_hosts)
    )


async def _attach_monthly_tariff_fields(options, log_tag: str = 'DEVICE-LIMIT-API'):
    """Добавляет к вариантам лимита поля «Подписка далее» (RUB-тариф)."""
    from src.device_upgrade_service import get_monthly_price_for_limit

    enabled_rub_methods = set()
    if str(app_conf.get('show_payment_yookassa', '1')) == '1' \
            and app_conf.get('yookassa_shop_id') and app_conf.get('yookassa_secret_key'):
        enabled_rub_methods.add('yookassa')
    if str(app_conf.get('show_payment_platega', '1')) == '1' \
            and app_conf.get('platega_merchant_id') and app_conf.get('platega_api_secret'):
        enabled_rub_methods.add('platega')
    if str(app_conf.get('show_payment_paydex', '0')) == '1' \
            and app_conf.get('paydex_secret_key') and app_conf.get('paydex_webhook_secret'):
        enabled_rub_methods.add('paydex')
    if str(app_conf.get('show_payment_wata', '1')) == '1' and app_conf.get('REDACTED_CONFIG_VALUE'):
        enabled_rub_methods.add('wata')
    if str(app_conf.get('show_payment_wata2', '0')) == '1' and app_conf.get('REDACTED_CONFIG_VALUE'):
        enabled_rub_methods.add('wata2')
    if str(app_conf.get('show_payment_yoomoney', '1')) == '1' and app_conf.get('yoomoney_account'):
        enabled_rub_methods.add('yoomoney')

    for opt in options or []:
        try:
            monthly = await get_monthly_price_for_limit(
                int(opt.get('new_limit') or 0),
                enabled_rub_methods,
            )
        except Exception as e:
            monthly = None
            logger.debug(f"[{log_tag}] monthly tariff lookup failed: {e}")

        if monthly and monthly.get('price') and int(monthly.get('days') or 0) > 0:
            opt['monthly_price'] = float(monthly.get('price') or 0)
            opt['monthly_days'] = int(monthly.get('days') or 0)
            opt['monthly_name'] = monthly.get('name') or ''
            m_traffic = float(monthly.get('traffic_gb') or 0)
            opt['monthly_traffic_gb'] = m_traffic if m_traffic > 0 else None
        else:
            opt['monthly_price'] = None
            opt['monthly_days'] = None
            opt['monthly_name'] = ''
            opt['monthly_traffic_gb'] = None


async def api_device_upgrade_options(request: web.Request):
    """Возвращает доступные варианты расширения лимита для пользователя.

    Вызывается с website по loopback. Бизнес-логика и настройки берутся из
    bot-процесса (app_conf), поэтому это единый источник истины.
    """
    try:
        if not _api_is_localhost(request):
            logger.warning(f"API device-upgrade/options: отклонён запрос от {request.remote}")
            return web.json_response({'ok': False, 'error': 'Access denied'}, status=403)

        data = await request.json()
        user_id = data.get('user_id')
        if not isinstance(user_id, int):
            return web.json_response({'ok': False, 'error': 'Неверный user_id'}, status=400)

        from src.device_upgrade_service import get_available_options
        info = await get_available_options(user_id)
        await _attach_monthly_tariff_fields(info.get('options'), 'DEVICE-UPGRADE-API')

        return web.json_response({'ok': True, **info})
    except Exception as e:
        logger.error(f"[DEVICE-UPGRADE-API] options error: {e}", exc_info=True)
        return web.json_response({'ok': False, 'error': str(e)}, status=500)


async def api_device_upgrade_create_payment(request: web.Request):
    """Создаёт платёж на расширение лимита устройств (для website).

    Защита от понижения лимита: new_limit валидируется через
    calculate_upgrade_price против актуального users.limit_ip в БД —
    значение клиента игнорируется, если оно не является апгрейдом.
    """
    try:
        if not _api_is_localhost(request):
            logger.warning(f"API device-upgrade/create-payment: отклонён запрос от {request.remote}")
            return web.json_response({'ok': False, 'error': 'Access denied'}, status=403)

        data = await request.json()
        user_id = data.get('user_id')
        method = str(data.get('method') or '').strip().lower()
        return_url = str(data.get('return_url') or '').strip()
        email = str(data.get('email') or '').strip()
        try:
            new_limit = int(data.get('new_limit') or 0)
        except (ValueError, TypeError):
            new_limit = 0

        if not isinstance(user_id, int):
            return web.json_response({'ok': False, 'error': 'Неверный user_id'}, status=400)
        if new_limit <= 0:
            return web.json_response({'ok': False, 'error': 'Неверный new_limit'}, status=400)
        if method not in ('yookassa', 'platega', 'paydex', 'yoomoney', 'wata', 'wata2'):
            return web.json_response({'ok': False, 'error': 'Неизвестный метод оплаты'}, status=400)

        # Блокировка
        user_row = await db_helpers.get_user(user_id)
        if not user_row:
            return web.json_response({'ok': False, 'error': 'Пользователь не найден'}, status=404)
        if int((user_row.get('is_blocked') if isinstance(user_row, dict) else user_row['is_blocked']) or 0) == 1:
            return web.json_response({'ok': False, 'error': 'Аккаунт заблокирован'}, status=403)

        # ── Валидация апгрейда (защита от понижения/превышения/мало дней) ──
        from src.device_upgrade_service import calculate_upgrade_price, build_payment_metadata
        calc = await calculate_upgrade_price(user_id, new_limit)
        if not calc.get('allowed'):
            reason = calc.get('reason') or 'not_allowed'
            return web.json_response(
                {'ok': False, 'error': 'upgrade_not_allowed', 'reason': reason},
                status=403,
            )

        upgrade_meta = build_payment_metadata(user_id, new_limit, calc)
        if not return_url:
            return_url = (app_conf.get('website_url', '') or '').rstrip('/') + '/cabinet?paid=1'

        payment_id = None
        pay_url = None

        if method == 'yookassa':
            from src.pay import (
                create_yookassa_payment_device_upgrade,
                get_site_yookassa_credentials_from_env,
            )
            site_shop, site_secret = get_site_yookassa_credentials_from_env()
            shop_id = site_shop or str(app_conf.get('yookassa_shop_id') or '')
            secret = site_secret or str(app_conf.get('yookassa_secret_key') or '')
            if not shop_id or not secret:
                return web.json_response({'ok': False, 'error': 'YooKassa не настроена'}, status=503)
            if site_shop and site_secret:
                upgrade_meta['registration_type'] = 'site'
            res = await create_yookassa_payment_device_upgrade(
                shop_id=shop_id, secret_key=secret,
                user_id=user_id, new_limit=new_limit,
                upgrade_meta=upgrade_meta, return_url=return_url, email=email,
            )
            if res:
                payment_id, pay_url = res

        elif method == 'platega':
            merchant_id = app_conf.get('platega_merchant_id')
            api_secret = app_conf.get('platega_api_secret')
            if not merchant_id or not api_secret:
                return web.json_response({'ok': False, 'error': 'Platega не настроена'}, status=503)
            from src.pay import create_platega_payment_device_upgrade
            res = await create_platega_payment_device_upgrade(
                merchant_id=str(merchant_id), api_secret=str(api_secret),
                user_id=user_id, new_limit=new_limit,
                upgrade_meta=upgrade_meta, return_url=return_url,
            )
            if res:
                payment_id, pay_url = res

        elif method == 'paydex':
            secret_key = (app_conf.get('paydex_secret_key') or '').strip()
            if not secret_key:
                return web.json_response({'ok': False, 'error': 'Paydex не настроена'}, status=503)
            from src.pay import create_paydex_payment_device_upgrade
            res = await create_paydex_payment_device_upgrade(
                secret_key,
                user_id=user_id, new_limit=new_limit,
                upgrade_meta=upgrade_meta, return_url=return_url, email=email,
            )
            if res:
                payment_id, pay_url = res

        elif method in ('wata', 'wata2'):
            from src.pay.wata import get_wata_creds
            access_token, terminal_public_id = get_wata_creds(method)
            if not access_token:
                label = 'Wata 2' if method == 'wata2' else 'Wata'
                return web.json_response({'ok': False, 'error': f'{label} не настроена'}, status=503)
            from src.pay import create_wata_payment_device_upgrade
            res = await create_wata_payment_device_upgrade(
                str(access_token),
                user_id=user_id, new_limit=new_limit,
                upgrade_meta=upgrade_meta, return_url=return_url,
                terminal_public_id=str(terminal_public_id),
                channel=method,
            )
            if res:
                payment_id, pay_url = res

        elif method == 'yoomoney':
            account = app_conf.get('yoomoney_account')
            notif_secret = app_conf.get('yoomoney_notification_secret')
            if not account or not notif_secret:
                return web.json_response({'ok': False, 'error': 'YooMoney не настроена'}, status=503)
            from src.pay import create_yoomoney_quickpay_device_upgrade
            res = await create_yoomoney_quickpay_device_upgrade(
                account=str(account),
                user_id=user_id, new_limit=new_limit,
                upgrade_meta=upgrade_meta,
            )
            if res:
                payment_id, pay_url = res

        if not pay_url:
            return web.json_response({'ok': False, 'error': 'Не удалось создать платёж'}, status=500)

        logger.info(
            f"[DEVICE-UPGRADE-API] user={user_id} method={method} payment={payment_id} "
            f"limit {calc.get('old_limit')}->{new_limit} = {calc.get('price')}₽"
        )
        return web.json_response({'ok': True, 'redirect': pay_url, 'payment_id': payment_id})

    except Exception as e:
        logger.error(f"[DEVICE-UPGRADE-API] create-payment error: {e}", exc_info=True)
        return web.json_response({'ok': False, 'error': str(e)}, status=500)


async def api_device_downgrade_options(request: web.Request):
    """Варианты бесплатного понижения лимита устройств для website.

    Вызывается с кабинета по loopback. Лимиты и пол (trial_limit_ip) —
    из bot-процесса, чтобы кабинет не дублировал расчёт.
    """
    try:
        if not _api_is_localhost(request):
            logger.warning(f"API device-downgrade/options: отклонён запрос от {request.remote}")
            return web.json_response({'ok': False, 'error': 'Access denied'}, status=403)

        data = await request.json()
        user_id = data.get('user_id')
        if not isinstance(user_id, int):
            return web.json_response({'ok': False, 'error': 'Неверный user_id'}, status=400)

        from src.device_upgrade_service import count_hwid_devices, get_downgrade_options
        info = await get_downgrade_options(user_id)
        occupied = await count_hwid_devices(info.get('uuid'))
        await _attach_monthly_tariff_fields(info.get('options'), 'DEVICE-DOWNGRADE-API')
        return web.json_response({'ok': True, 'occupied': occupied, **info})
    except Exception as e:
        logger.error(f"[DEVICE-DOWNGRADE-API] options error: {e}", exc_info=True)
        return web.json_response({'ok': False, 'error': str(e)}, status=500)


async def api_device_downgrade_apply(request: web.Request):
    """Применяет понижение лимита (website). new_limit валидируется сервисом."""
    try:
        if not _api_is_localhost(request):
            logger.warning(f"API device-downgrade/apply: отклонён запрос от {request.remote}")
            return web.json_response({'ok': False, 'error': 'Access denied'}, status=403)

        data = await request.json()
        user_id = data.get('user_id')
        try:
            new_limit = int(data.get('new_limit') or 0)
        except (ValueError, TypeError):
            new_limit = 0

        if not isinstance(user_id, int):
            return web.json_response({'ok': False, 'error': 'Неверный user_id'}, status=400)
        if new_limit <= 0:
            return web.json_response({'ok': False, 'error': 'Неверный new_limit'}, status=400)

        user_row = await db_helpers.get_user(user_id)
        if not user_row:
            return web.json_response({'ok': False, 'error': 'Пользователь не найден'}, status=404)
        if int((user_row.get('is_blocked') if isinstance(user_row, dict) else user_row['is_blocked']) or 0) == 1:
            return web.json_response({'ok': False, 'error': 'Аккаунт заблокирован'}, status=403)

        from src.device_upgrade_service import apply_downgrade
        result = await apply_downgrade(user_id, new_limit)
        payload = {
            'ok': bool(result.get('applied')),
            'applied': bool(result.get('applied')),
            'reason': result.get('reason'),
            'old_limit': result.get('old_limit'),
            'new_limit': result.get('new_limit'),
            'occupied': result.get('occupied'),
            'min_limit': result.get('min_limit'),
        }
        if result.get('applied'):
            logger.info(
                f"[DEVICE-DOWNGRADE-API] user={user_id} "
                f"{result.get('old_limit')}->{result.get('new_limit')} "
                f"occupied={result.get('occupied')}"
            )
            return web.json_response(payload)
        status = 409 if result.get('reason') == 'devices_busy' else 400
        return web.json_response(payload, status=status)
    except Exception as e:
        logger.error(f"[DEVICE-DOWNGRADE-API] apply error: {e}", exc_info=True)
        return web.json_response({'ok': False, 'error': str(e)}, status=500)


async def api_renew_create_payment(request: web.Request):
    """Создаёт платёж продления (YooKassa / Platega) для xuiweb API.

    Loopback only. Выдача подписки — существующий webhook, этот хендлер
    только кладёт pending в ``payments`` и отдаёт URL оплаты.
    """
    try:
        if not _api_is_localhost(request):
            logger.warning(f"API renew/create-payment: отклонён запрос от {request.remote}")
            return web.json_response({'ok': False, 'error': 'Access denied'}, status=403)

        try:
            data = await request.json()
        except Exception:
            return web.json_response({'ok': False, 'error': 'json body required'}, status=400)
        if not isinstance(data, dict):
            return web.json_response({'ok': False, 'error': 'json body required'}, status=400)

        from src.pay.api_renew import _as_int, create_api_renew_payment

        user_id = _as_int(data.get('user_id'))
        tariff_id = _as_int(data.get('tariff_id'))
        if user_id is None:
            return web.json_response({'ok': False, 'error': 'user_id is required'}, status=400)
        if tariff_id is None or tariff_id <= 0:
            return web.json_response({'ok': False, 'error': 'tariff_id is required'}, status=400)

        method = str(data.get('method') or data.get('payment_method') or '').strip().lower()
        return_url = str(data.get('return_url') or '').strip()
        email = str(data.get('email') or '').strip()

        body, status = await create_api_renew_payment(
            user_id=user_id,
            tariff_id=tariff_id,
            method=method,
            return_url=return_url,
            email=email,
        )
        return web.json_response(body, status=status)
    except Exception as e:
        logger.error(f"[API-RENEW] create-payment error: {e}", exc_info=True)
        return web.json_response({'ok': False, 'error': str(e)}, status=500)


web_app.router.add_post('/api/device-upgrade/options', api_device_upgrade_options)
web_app.router.add_post('/api/device-upgrade/create-payment', api_device_upgrade_create_payment)
web_app.router.add_post('/api/device-downgrade/options', api_device_downgrade_options)
web_app.router.add_post('/api/device-downgrade/apply', api_device_downgrade_apply)
web_app.router.add_post('/api/renew/create-payment', api_renew_create_payment)

# REST перезагрузки настроек удален по запросу


@dp.callback_query(F.data.startswith("renew_tariff_cryptobot_"))
async def cq_renew_tariff_cryptobot(query: CallbackQuery):
    """Создаёт CryptoBot-счёт; после оплаты приходит webhook ``invoice_paid``."""
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
        
    token = app_conf.get('cryptobot_token')
    
    logger.info(f"Используется CryptoBot ключ: '{token[:5]}...{token[-5:]}'" if token else "CryptoBot ключ НЕ НАЙДЕН")

    if not token:
        logger.error("CryptoBot: API-ключ не найден в настройках!")
        await query.answer("Оплата через CryptoBot временно недоступна.", show_alert=True)
        return

    try:
        tariff_id = int(query.data.split("_")[-1])
        tariff = await db_helpers.get_tariff_by_id(tariff_id)
        if not tariff: raise ValueError("Тариф не найден")
    except (ValueError, IndexError):
        logger.error(f"Неверный формат callback_data для CryptoBot: {query.data}")
        await query.answer("Ошибка в параметрах кнопки.", show_alert=True)
        return

    if not await _guard_renew_pay(query, tariff, 'cryptobot'):
        return

    payload = f"{query.from_user.id}|{tariff_id}|{tariff['days']}|{tariff.get('limit_ip', 0)}"
    consume_id = f"CRYPTO_{query.from_user.id}_{tariff_id}_{py_uuid.uuid4()}"
    price, rd_extra = await _renewal_charge(query.from_user.id, float(tariff['price']), consume_id)
    # CryptoBot — только RUB. Цена тарифа считается в рублях, CryptoBot сам
    # конвертит в крипту по своему курсу (currency_type='fiat', fiat='RUB').
    from src.pay import cryptobot_fiat_invoice_body
    invoice_amount_part = cryptobot_fiat_invoice_body(price)

    try:
        async with httpx.AsyncClient() as client:
            response = await client.post(
                'https://pay.crypt.bot/api/createInvoice',
                headers={'Crypto-Pay-API-Token': token},
                json={
                    **invoice_amount_part,
                    'payload': payload,
                    'allow_comments': False,
                }
            )
            response.raise_for_status() 
            data = response.json()

        if data.get('ok'):
            invoice = data['result']
            invoice_id = invoice['invoice_id']
            pay_url = invoice['pay_url']
            
            payment_metadata = {
                "telegram_user_id": query.from_user.id,
                "REDACTED_CONFIG_VALUE_days": tariff['days'],
                "price": price,
                "limit_ip": tariff.get('limit_ip', 0),
                "tariff_id": tariff_id,
                "payment_method": "CryptoBot",
                "payload": payload
            }
            payment_metadata.update(rd_extra)
            
            await db_helpers.add_payment(
                payment_id=f"CRYPTO_{invoice_id}",
                telegram_id=query.from_user.id,
                amount=price,
                currency='RUB',
                metadata_json=json.dumps(payment_metadata, ensure_ascii=False)
            )
            
            # Формируем переменные для отображения, как в YooKassa, Platega и YooMoney
            days = tariff['days']
            currency = 'RUB'
            price_str = int(price) if price == int(price) else f"{price:.2f}"
            limit_ip = int(tariff.get('limit_ip', 0) or 0)
            limit_ip_display = "∞" if limit_ip == 0 else str(limit_ip)
            description_text = ""
            if tariff.get('description') and tariff['description'].strip():
                description_text = f"\n{tariff['description'].strip()}\n"
            
            # Обновляем сообщение, показывая кнопку оплаты (в том же формате, что и другие методы)
            await query.message.edit_text(
                txt_payment_renewal(days, limit_ip_display, price_str, currency, description_text),
                reply_markup=keyboards.get_cryptobot_payment_keyboard(pay_url, invoice_id),
                parse_mode="HTML",
                disable_web_page_preview=True
            )
            logger.info(
                f"CryptoBot: создан счёт CRYPTO_{invoice_id}, ожидаем webhook invoice_paid"
            )
        else:
            raise Exception(f"CryptoBot API error: {data.get('error', 'Unknown error')}")

    except Exception as e:
        logger.error(f"Критическая ошибка создания инвойса CryptoBot для user {query.from_user.id}: {e}", exc_info=True)
        await query.answer("Не удалось создать счет. Попробуйте позже.", show_alert=True)
    
    await query.answer()


@dp.callback_query(F.data.startswith("check_crypto_payment_"))
async def cq_check_crypto_payment(query: CallbackQuery):
    """Ручная проверка счёта CryptoBot (fallback; основной путь — webhook invoice_paid)."""
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return

    invoice_id = int(query.data.split("_")[-1])
    await query.answer("🔍 Проверяем статус платежа...", show_alert=False)

    token = app_conf.get('cryptobot_token')
    if not token:
        logger.error("CryptoBot: API-ключ не найден в настройках!")
        await query.message.edit_text("Ошибка: сервис оплаты временно недоступен.")
        return

    try:
        from src.pay.cryptobot import resolve_cryptobot_payment_row

        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.get(
                "https://pay.crypt.bot/api/getInvoices",
                headers={"Crypto-Pay-API-Token": token},
                params={"invoice_ids": str(invoice_id)},
            )
            response.raise_for_status()
            data = response.json()

        if not data.get("ok"):
            raise Exception(f"CryptoBot API error: {data.get('error')}")

        items = (data.get("result") or {}).get("items") or []
        if not items:
            await query.answer("Счёт не найден в CryptoBot.", show_alert=True)
            return

        invoice = items[0]
        status = invoice.get("status")

        if status == "paid":
            payload_str = invoice.get("payload") or ""
            payment_id, row, payload_eff = await resolve_cryptobot_payment_row(
                invoice_id, str(payload_str or "")
            )
            if not payment_id or not row:
                logger.error(f"CryptoBot: оплаченный invoice_id={invoice_id} не сопоставлен с БД")
                await query.message.edit_text(
                    "❌ Платёж не найден в базе. Обратитесь в поддержку.",
                    reply_markup=keyboards.get_back_to_main_keyboard(),
                )
                return
            if row[4] == "succeeded":
                await query.answer("✅ Этот платёж уже был зачислен.", show_alert=True)
                return

            await handle_cryptobot_invoice_paid(payment_id, payload_eff)
            await query.answer("✅ Оплата зачислена.", show_alert=True)
            return

        if status == "active":
            await query.answer(
                "⏳ Платеж еще не получен. Пожалуйста, завершите оплату и попробуйте снова.",
                show_alert=True,
            )
            return

        await query.answer(
            f"Статус счета: '{status}'. Если вы считаете, что это ошибка, обратитесь в поддержку.",
            show_alert=True,
        )

    except Exception as e:
        logger.error(
            f"Ошибка проверки инвойса CryptoBot {invoice_id} для user {query.from_user.id}: {e}",
            exc_info=True,
        )
        await query.answer("Не удалось проверить статус счета. Попробуйте позже.", show_alert=True)



# --- Обработка успешной оплаты TG Star ---
@dp.message(F.successful_payment)
async def process_tgstar_payment(message: Message):
    # Проверяем блокировку
    if await check_user_blocked(message.from_user.id):
        await send_blocked_message(message.from_user.id)
        return
        
    payload = message.successful_payment.invoice_payload
    if not payload.startswith("tgstar_"):
        return

    # ── Расширение лимита устройств (device_upgrade) ─────────────────────
    if payload.startswith("tgstar_device_upgrade:"):
        try:
            # payload = "tgstar_device_upgrade:{user_id}:{new_limit}" → 3 части
            # см. src/device_upgrade_handlers.py:366
            _, user_id_str, new_limit_str = payload.split(":")
            telegram_user_id = int(user_id_str)
            new_limit = int(new_limit_str)
        except (ValueError, IndexError):
            logger.error(f"TG Star: некорректный device_upgrade payload: {payload}")
            await message.answer(
                "❌ Произошла внутренняя ошибка. Обратитесь в поддержку.",
                reply_markup=keyboards.get_back_to_main_keyboard(),
            )
            return

        try:
            from src.device_upgrade_service import calculate_upgrade_price, build_payment_metadata
            calc = await calculate_upgrade_price(telegram_user_id, new_limit)
            if not calc.get('allowed'):
                logger.error(
                    f"TG Star: device_upgrade недоступен для user={telegram_user_id} "
                    f"new_limit={new_limit}, причина={calc.get('reason')}"
                )
                await message.answer(
                    "❌ Не удалось применить расширение лимита. Обратитесь в поддержку.",
                    reply_markup=keyboards.get_back_to_main_keyboard(),
                )
                return
            upgrade_meta = build_payment_metadata(telegram_user_id, new_limit, calc)
        except Exception as e:
            logger.error(f"TG Star: device_upgrade build_meta failed: {e}", exc_info=True)
            await message.answer(
                "❌ Внутренняя ошибка при применении лимита. Обратитесь в поддержку.",
                reply_markup=keyboards.get_back_to_main_keyboard(),
            )
            return

        paid_stars = int(getattr(message.successful_payment, 'total_amount', 0) or 0)
        rub_price = float(upgrade_meta.get('price') or 0)

        payment_id = f"TGSTAR_DEVICE_UPGRADE_{message.successful_payment.telegram_payment_charge_id}"
        meta_for_db = dict(upgrade_meta)
        meta_for_db.update({
            'payment_method': 'tgstar',
            'paid_stars': paid_stars,
        })

        try:
            await db_helpers.add_payment(
                payment_id=payment_id,
                telegram_id=telegram_user_id,
                amount=rub_price,
                currency='RUB',
                metadata_json=json.dumps(meta_for_db, ensure_ascii=False),
            )
            # Платёж создаётся со статусом 'pending'. Не помечаем 'succeeded'
            # ЗДЕСЬ — иначе process_successful_payment уйдёт в retry-ветку
            # (line ~813) и НЕ отправит пользователю сообщение об успешном
            # расширении лимита. Статус выставит сам process_successful_payment
            # в основном пути (line ~978).
        except Exception as e:
            logger.error(f"TG Star: device_upgrade add_payment failed для {payment_id}: {e}")

        try:
            await process_successful_payment(telegram_user_id, payment_id, meta_for_db)
        except Exception as e:
            logger.error(
                f"TG Star: device_upgrade process_successful_payment упал для "
                f"{payment_id}: {e}",
                exc_info=True,
            )
            await message.answer(
                "✅ Платёж получен, но при применении нового лимита возникла "
                "ошибка. Обратитесь в поддержку — ваш лимит будет восстановлен.",
                reply_markup=keyboards.get_back_to_main_keyboard(),
            )
        return

    # Проверяем, это продление трафика или продление подписки
    # ('traffic_reset' через отдельную кнопку удалён.)
    if "traffic_renewal" in payload:
        # Обработка продления трафика
        # Проверяем, есть ли тариф в payload
        tariff_id = None
        tariff_gb = None
        tariff_price = None
        
        if "traffic_renewal_tariff_" in payload:
            # Новый формат с тарифом: tgstar_traffic_renewal_tariff_{tariff_id}_{user_id}
            # split("_") → ["tgstar","traffic","renewal","tariff",tariff_id,user_id]
            #   индексы:        0        1         2        3         4         5
            try:
                parts = payload.split("_")
                tariff_id = int(parts[4])
                user_id = int(parts[5])
                telegram_user_id = user_id
                
                # Получаем тариф из базы данных
                tariff = await db_helpers.get_traffic_topup_tariff_by_id(tariff_id)
                if tariff:
                    tariff_dict = dict(tariff)
                    tariff_gb = tariff_dict.get('traffic_gb', 0)
                    tariff_price = tariff_dict.get('price', 0)
            except (ValueError, IndexError, Exception) as e:
                logger.error(f"TG Star: Ошибка при парсинге payload с тарифом: {e}")
                telegram_user_id = None
        else:
            # Старый формат: tgstar_traffic_renewal_{user_id}
            try:
                parts = payload.split("_")
                user_id = int(parts[-1])
                telegram_user_id = user_id
            except (ValueError, IndexError):
                logger.error(f"TG Star: Неверный user_id в payload: {payload}")
                await message.answer(
                    "❌ Произошла внутренняя ошибка (неверный ID пользователя). Обратитесь в поддержку.",
                    reply_markup=keyboards.get_back_to_main_keyboard()
                )
                return
        
        if telegram_user_id is None:
            logger.error(f"TG Star: Не удалось определить user_id из payload: {payload}")
            await message.answer(
                "❌ Произошла внутренняя ошибка (неверный ID пользователя). Обратитесь в поддержку.",
                reply_markup=keyboards.get_back_to_main_keyboard()
            )
            return
        
        # Получаем количество трафика для добавления
        if tariff_id and tariff_gb:
            # Используем данные из тарифа
            traffic_to_add_gb = tariff_gb
            price = tariff_price
        else:
            # Старая логика - используем настройки
            default_traffic_limit_gb = get_default_limit_gb()
            traffic_to_add_gb = default_traffic_limit_gb
            price = float('100')
        
        payment_id = f"TGSTAR_TRAFFIC_RENEWAL_{message.successful_payment.telegram_payment_charge_id}"
        paid_stars = int(getattr(message.successful_payment, 'total_amount', 0) or 0)
        payment_metadata = {
            "payment_type": "traffic_renewal",
            "telegram_user_id": telegram_user_id,
            "price": price,
            "traffic_to_add_gb": traffic_to_add_gb,
            "payment_method": "TG Star",
            "paid_stars": paid_stars,
        }
        if tariff_id:
            payment_metadata["tariff_id"] = tariff_id
        
        try:
            await db_helpers.add_payment(
                payment_id=payment_id,
                telegram_id=telegram_user_id,
                amount=price,
                currency='RUB',
                metadata_json=json.dumps(payment_metadata)
            )
            # Не выставляем 'succeeded' заранее: иначе process_successful_payment
            # уйдёт в retry-ветку и запишет в лог обманчивое «уже был обработан».
            # Реальное применение трафика и нормальный путь — в основном
            # обработчике (line ~1003), статус ставится там после успеха.
            logger.info(f"TG Star: Платеж продления трафика {payment_id} сохранен в БД для пользователя {telegram_user_id}")
        except Exception as e:
            logger.error(f"TG Star: Ошибка сохранения платежа в БД: {e}")
        
        # Обрабатываем продление трафика
        await process_successful_payment(telegram_user_id, payment_id, payment_metadata)
        return
        
    # Обработка продления подписки (существующая логика)
    parts = payload.split("_")
    try:
        tariff_id = parts[1]
        user_id = parts[2]
        rd_percent = int(parts[3]) if len(parts) > 3 else 0
    except (IndexError, ValueError):
        _, tariff_id, user_id = payload.split("_")
        rd_percent = 0
    tariffs = await db_helpers.get_active_tariffs()
    tariff = next((t for t in tariffs if str(t['id']) == tariff_id), None)
    
    if not tariff:
        await message.answer(
            "Ошибка: тариф не найден",
            reply_markup=keyboards.get_back_to_main_keyboard()
        )
        return
        
    days = int(tariff['days'])
    limit_ip = int(tariff.get('limit_ip', 0))
    traffic_gb_to_add = tariff.get('traffic_gb', 0) or 0
    
    # Убедимся, что user_id - это целое число для функции grant_REDACTED_CONFIG_VALUE
    try:
        telegram_user_id = int(user_id)
    except ValueError:
        logger.error(f"TG Star: Неверный user_id в payload: {user_id}")
        await message.answer(
            "❌ Произошла внутренняя ошибка (неверный ID пользователя). Обратитесь в поддержку.",
            reply_markup=keyboards.get_back_to_main_keyboard()
        )
        return

    from src.return_discount import apply_percent as _rd_apply
    amount_rub = float(tariff['price'])
    if rd_percent > 0:
        amount_rub = _rd_apply(amount_rub, rd_percent)

    # Сохраняем платеж в БД. TG Stars — только RUB: цена тарифа в ₽,
    # реально списанные звёзды кладём в metadata для отчётности.
    payment_id = f"TGSTAR_{message.successful_payment.telegram_payment_charge_id}"
    paid_stars = int(getattr(message.successful_payment, 'total_amount', 0) or 0)
    payment_metadata = {
        "telegram_user_id": telegram_user_id,
        "REDACTED_CONFIG_VALUE_days": days,
        "limit_ip": limit_ip,
        "payment_method": "tgstar",
        "tariff_id": tariff_id,
        "paid_stars": paid_stars,
        "price": amount_rub,
    }
    if rd_percent > 0:
        payment_metadata["return_discount_percent"] = rd_percent
        payment_metadata["return_discount_original_price"] = float(tariff['price'])

    try:
        await db_helpers.add_payment(
            payment_id=payment_id,
            telegram_id=telegram_user_id,
            amount=amount_rub,
            currency='RUB',
            metadata_json=json.dumps(payment_metadata)
        )
        logger.info(f"TG Star: Платеж {payment_id} сохранен в БД для пользователя {telegram_user_id}")
    except Exception as e:
        logger.error(f"TG Star: Ошибка сохранения платежа в БД: {e}")

    result = await grant_subscription(telegram_user_id, days, is_trial=False, limit_ip=limit_ip, traffic_gb_to_add=traffic_gb_to_add)
    
    if result:
        await db_helpers.update_payment_status(payment_id, "succeeded")
        # Партнёрка + реферальный бонус — единый хелпер.
        try:
            await _apply_partner_and_referral(
                payer_user_id=telegram_user_id,
                payment_id=payment_id,
                amount_rub=amount_rub,
                currency='RUB',
                log_prefix="TG Star",
            )
        except Exception as e:
            logger.error(f"Партнёрка/реферал (TG Star) ошибка: {e}")

        
        # Используем настройку text_payment_success, как в других методах оплаты
        try:
            expiry_date = result.get('expiry_date')
            if expiry_date and isinstance(expiry_date, datetime):
                expiry_date_str = format_msk_date(expiry_date)
            else:
                if expiry_date:
                    logger.warning(f"TG Star: expiry_date не является datetime объектом: {type(expiry_date)}")
                else:
                    logger.warning(f"TG Star: expiry_date отсутствует в result для платежа {payment_id}")
                expiry_date_str = format_msk_date(datetime.now(timezone.utc) + timedelta(days=days))
                logger.warning(f"TG Star: используется fallback дата для платежа {payment_id}")
            
            remnawave_traffic_info = result.get('remnawave_traffic_info')
            traffic_info_text = ""
            if remnawave_traffic_info:
                added_gb = remnawave_traffic_info.get('added_gb')
                if added_gb:
                    traffic_info_text = f"\n\n📊 Трафик: добавлено {added_gb} GB"
            
            tpl = (app_conf.get('text_payment_success') or '').replace('{sub_link}', '')
            success_message = tpl.format(days=days, expiry_date=expiry_date_str) + traffic_info_text
            
            await message.answer(
                success_message,
                reply_markup=keyboards.get_success_with_referral_keyboard()
            )
            logger.info(f"TG Star: подписка активирована для user_id={telegram_user_id} на {days} дней.")
        except Exception as e:
            logger.error(f"TG Star: ошибка отправки уведомления пользователю {telegram_user_id}: {e}", exc_info=True)
            try:
                await message.answer(
                    f"✅ Платеж успешно обработан! Подписка продлена на {days} дней.",
                    reply_markup=keyboards.get_back_to_main_keyboard()
                )
            except Exception as e2:
                logger.error(f"TG Star: не удалось отправить даже базовое сообщение пользователю {telegram_user_id}: {e2}")
    else:
        await db_helpers.update_payment_status(payment_id, "failed")
        await _notify_payment_grant_failed(telegram_user_id)
        logger.error(f"TG Star: ошибка активации подписки для user_id={telegram_user_id} на {days} дней!")

@dp.pre_checkout_query()
async def process_pre_checkout_query(pre_checkout_query: PreCheckoutQuery):
    await bot.answer_pre_checkout_query(pre_checkout_query.id, ok=True)
    logger.info(f"TG Star: pre_checkout_query подтвержден для user_id={pre_checkout_query.from_user.id}")


@dp.callback_query(F.data == "website_access")
async def cq_website_access(query: CallbackQuery, state: FSMContext):
    """Доступ к личному кабинету на сайте."""
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return

    site_url = os.getenv('SITE_URL', '').strip() or (app_conf.get('website_url') or '').strip()
    if not site_url:
        await query.answer("Сайт не настроен", show_alert=True)
        return

    user = await db_helpers.get_user(query.from_user.id)
    email = (user.get('email') or '').strip() if user else ''

    # 1. Если email не привязан — просим привязку
    if not email or email.startswith('tg:'):
        kb_rows = [
            [btn('btn_website_link_email', callback_data='website_link_email')],
        ]
        kb_rows.append([btn('btn_back_to_main', callback_data='back_to_main')])
        kb = InlineKeyboardMarkup(inline_keyboard=kb_rows)
        text = setting_text(
            app_conf.get('text_website_cabinet_no_email'),
            DEFAULT_TEXT_WEBSITE_CABINET_NO_EMAIL,
        )
        await query.message.edit_text(
            text,
            parse_mode="HTML",
            reply_markup=kb,
            disable_web_page_preview=True,
        )
        await query.answer()
        return

    # 2. Если email есть — генерируем magic link (одноразовый токен на 10 минут)
    magic_token = secrets.token_urlsafe(32)
    expires_at = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
    try:
        await db_helpers.save_web_auth_token(email, magic_token, expires_at)
        magic_url = f"{site_url}/auth/magic/{magic_token}"
    except Exception as e:
        logger.warning(f"[MAGIC] Ошибка генерации magic link: {e}")
        magic_url = site_url

    # Проверяем активность подписки
    sub_end = user.get('REDACTED_CONFIG_VALUE_end_date') if user else None
    if sub_end:
        try:
            if isinstance(sub_end, str):
                sub_end = datetime.fromisoformat(sub_end)
            tz = sub_end.tzinfo
            sub_active = sub_end > datetime.now(tz) if tz else sub_end > datetime.now()
        except Exception:
            sub_active = False
    else:
        sub_active = False

    kb_rows = [
        [btn('btn_website_open', url=magic_url)],
    ]

    if not sub_active:
        # Подписка истекла или отсутствует
        kb_rows.append([btn('btn_renew_sub', callback_data='renew_choose_payment')])
        kb_rows.append([btn('btn_back_to_main', callback_data='back_to_main')])
        await query.message.edit_text(
            setting_text(
                app_conf.get('text_website_cabinet_expired'),
                DEFAULT_TEXT_WEBSITE_CABINET_EXPIRED,
            ),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows),
            disable_web_page_preview=True,
        )
        await query.answer()
        return

    kb_rows.append([btn('btn_back_to_main', callback_data='back_to_main')])

    await query.message.edit_text(
        setting_text(
            app_conf.get('text_website_cabinet_active'),
            DEFAULT_TEXT_WEBSITE_CABINET_ACTIVE,
        ),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows),
        disable_web_page_preview=True,
    )
    await query.answer()


# ── Мои устройства (HWID) ─────────────────────────────────────────────────────

_MY_DEVICES_PAGE_SIZE = 5


# Имя клиента на кнопке. Более длинные маркеры — раньше коротких.
_MY_DEVICES_CLIENTS = (
    ('brn-node', 'BRN-Node'),
    ('brnnode', 'BRN-Node'),
    ('tutnet', 'TutNet'),
    ('titan', 'Titan'),
    ('incy', 'INCY'),
    ('happ', 'Happ'),
)


def _my_devices_ua_prefix(dev: dict) -> str:
    """Клиент из user-agent: известное имя или часть до `/`, максимум 8 символов."""
    ua = (dev.get('user_agent') or '').strip()
    if not ua:
        return ''
    blob = ua.lower()
    for needle, label in _MY_DEVICES_CLIENTS:
        if needle in blob:
            return label
    slash = ua.find('/')
    if slash > 0:
        ua = ua[:slash]
    else:
        ua = ua.split()[0] if ua.split() else ua
    return ua[:8]


def _my_devices_short_label(dev: dict) -> str:
    """Модель для кнопки, максимум 20 символов. Без модели — ОС."""
    model = (dev.get('model') or '').strip()
    if model and model != (dev.get('os') or ''):
        return model[:20]

    os_name = (dev.get('os') or '').strip()
    if os_name:
        ver = (dev.get('os_version') or '').strip()
        return f"{os_name} {ver}".strip()[:20]
    return ''


def _parse_device_dt(value) -> datetime | None:
    if not value:
        return None
    s = str(value).strip()
    if not s:
        return None
    try:
        s = s.replace('Z', '+00:00')
        if ' ' in s and 'T' not in s:
            s = s.replace(' ', 'T', 1)
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def _fmt_device_ago(dt: datetime | None) -> str:
    if dt is None:
        return '—'
    sec = int((datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds())
    if sec < 0:
        sec = 0
    if sec < 60:
        return 'только что'
    mins = sec // 60
    hours = mins // 60
    days = hours // 24
    hours %= 24
    mins %= 60
    parts = []
    if days:
        parts.append(f'{days} дн.')
    if hours:
        parts.append(f'{hours} ч.')
    if mins:
        parts.append(f'{mins} мин.')
    return ' '.join(parts) or 'только что'


def _device_time_vars(dev: dict) -> dict:
    """created_at — первое добавление, access_time — последнее обновление подписки."""
    created = _parse_device_dt(dev.get('created_at') or dev.get('first_access'))
    updated = _parse_device_dt(dev.get('access_time') or dev.get('last_access'))
    return {
        'added_at': format_msk_date(created, '%d.%m.%Y %H:%M') if created else '—',
        'added_ago': _fmt_device_ago(created),
        'updated_at': format_msk_date(updated, '%d.%m.%Y %H:%M') if updated else '—',
        'updated_ago': _fmt_device_ago(updated),
    }


async def _my_devices_fetch(uuid: str) -> list:
    base = os.getenv('XUIWEB_INTERNAL_URL', 'REDACTED_CONFIG_VALUE').rstrip('/')
    try:
        async with httpx.AsyncClient(timeout=6) as cl:
            r = await cl.get(f"{base}/devices/{uuid}")
        if r.status_code == 200:
            return r.json().get('devices', [])
    except Exception as e:
        logger.warning(f"[my_devices] fetch error for {uuid}: {e}")
    return []


async def _my_devices_delete(uuid: str, hwid: str) -> bool:
    base = os.getenv('XUIWEB_INTERNAL_URL', 'REDACTED_CONFIG_VALUE').rstrip('/')
    try:
        async with httpx.AsyncClient(timeout=6) as cl:
            r = await cl.delete(f"{base}/devices/{uuid}/{hwid}")
        return r.status_code == 200
    except Exception as e:
        logger.warning(f"[my_devices] delete error: {e}")
    return False


_MY_DEVICE_NAME_MAX = 15


def _sanitize_my_device_name(raw: str) -> str:
    """Чистим имя устройства перед отправкой: без управляющих символов и <>, ≤15."""
    s = re.sub(r'[\x00-\x1f\x7f]', ' ', str(raw or ''))
    s = s.replace('<', '').replace('>', '')
    s = re.sub(r'\s+', ' ', s).strip()
    return s[:_MY_DEVICE_NAME_MAX]


async def _my_devices_set_name(uuid: str, hwid: str, custom_name: str) -> bool:
    base = os.getenv('XUIWEB_INTERNAL_URL', 'REDACTED_CONFIG_VALUE').rstrip('/')
    try:
        async with httpx.AsyncClient(timeout=6) as cl:
            r = await cl.post(
                f"{base}/devices/{uuid}/{hwid}/name",
                json={"custom_name": custom_name},
            )
        return r.status_code == 200
    except Exception as e:
        logger.warning(f"[my_devices] set_name error: {e}")
    return False


def _my_devices_display_name(dev: dict) -> str:
    """Кнопка списка: модель (до 20) и клиент из UA до `/` (до 8). Имя, если задано, вместо модели."""
    custom = (dev.get('custom_name') or '').strip()
    name = custom[:20] if custom else _my_devices_short_label(dev)
    ua = _my_devices_ua_prefix(dev)
    if name and ua:
        return f"{name} {ua}"
    return name or ua or 'Неизвестное устройство'


def _my_devices_os_emoji(dev: dict) -> str:
    """Эмодзи по ОС устройства: 💻 для Windows/macOS, 📱 для остального
    (Android, iOS, iPadOS и неизвестной/пустой ОС).

    macOS / «Mac OS X» содержат подстроку «mac»; iOS и iPadOS — нет,
    поэтому мобильные Apple-устройства сюда не попадают.
    """
    os_name = (dev.get('os') or '').lower()
    if 'windows' in os_name or 'mac' in os_name or 'os x' in os_name:
        return '💻'
    return '📱'


def _my_devices_text(devices: list, page: int, can_delete: bool = True, extra: dict | None = None) -> str:
    total = len(devices)
    pages = max(1, (total + _MY_DEVICES_PAGE_SIZE - 1) // _MY_DEVICES_PAGE_SIZE)
    extra = extra or {}
    return txt_my_devices_list(
        devices_used=extra.get('devices_used', total),
        limit_ip=extra.get('limit_ip', ''),
        sub_link=extra.get('sub_link', ''),
        page=page + 1,
        pages=pages,
        can_delete=can_delete,
        template=app_conf.get('text_my_devices'),
        template_locked=app_conf.get('text_my_devices_locked'),
    )


def _my_device_manage_text(dev: dict, can_delete: bool = True, extra: dict | None = None) -> str:
    """Экран «Управление устройством»: инфо об устройстве в цитате + подсказка."""
    app = (dev.get('app') or '').strip()
    if not app:
        ua = dev.get('user_agent') or ''
        app = (ua.split('/')[0][:20] if ua else '') or 'Неизвестно'
    model = (dev.get('model') or '').strip() or '—'
    custom = (dev.get('custom_name') or '').strip()
    hwid = (dev.get('hwid') or '').strip() or '—'
    extra = extra or {}
    name_esc = html.escape(custom)
    name_line = f"Имя устройства: {name_esc}\n" if custom else ""
    return txt_my_device_manage(
        app=html.escape(app),
        model=html.escape(model),
        hwid=html.escape(hwid),
        name=name_esc,
        name_line=name_line,
        devices_used=extra.get('devices_used', ''),
        limit_ip=extra.get('limit_ip', ''),
        sub_link=extra.get('sub_link', ''),
        max_len=_MY_DEVICE_NAME_MAX,
        can_delete=can_delete,
        template=app_conf.get('text_my_device_manage'),
        template_locked=app_conf.get('text_my_device_manage_locked'),
        **_device_time_vars(dev),
    )


def _my_device_manage_kb(idx: int, can_delete: bool = True) -> InlineKeyboardMarkup:
    page = idx // _MY_DEVICES_PAGE_SIZE
    rows = [
        [btn('btn_my_device_rename', callback_data=f"my_dev_name_{idx}")],
    ]
    if can_delete:
        rows.append([btn('btn_my_device_delete', callback_data=f"my_dev_del_{idx}")])
    rows.append([btn('btn_back', callback_data=f"my_devices_p_{page}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _my_devices_kb(devices: list, page: int, trash_count: int = 0) -> InlineKeyboardMarkup:
    total = len(devices)
    pages = max(1, (total + _MY_DEVICES_PAGE_SIZE - 1) // _MY_DEVICES_PAGE_SIZE)
    start = page * _MY_DEVICES_PAGE_SIZE
    end = min(start + _MY_DEVICES_PAGE_SIZE, total)
    rows = [[btn('btn_add_device', callback_data='add_device')]]
    for i, dev in enumerate(devices[start:end]):
        label = _my_devices_display_name(dev)[:32]
        emoji = _my_devices_os_emoji(dev)
        rows.append([InlineKeyboardButton(
            text=f"{emoji} {label}",
            callback_data=f"my_dev_manage_{start + i}",
            style="primary"
        )])
    if pages > 1:
        pager = []
        if page > 0:
            pager.append(btn('btn_page_prev', callback_data=f"my_devices_p_{page - 1}"))
        pager.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="noop"))
        if page < pages - 1:
            pager.append(btn('btn_page_next', callback_data=f"my_devices_p_{page + 1}"))
        rows.append(pager)
    if trash_count > 0:
        rows.append([btn('btn_my_trash', callback_data='my_trash', text_vars={'count': trash_count})])
    rows.append([btn('btn_back_to_main', callback_data='back_to_main')])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _my_devices_show(query, state: FSMContext, page: int, refresh: bool = False):
    user = await db_helpers.get_user(query.from_user.id)
    uuid = (user or {}).get('xui_client_uuid', '')
    if not uuid:
        await query.answer("UUID не найден", show_alert=True)
        return
    data = await state.get_data()
    devices = data.get('my_devices') if not refresh else None
    if devices is None:
        devices = await _my_devices_fetch(uuid)
        await state.update_data(my_devices=devices, my_devices_uuid=uuid)
    total = len(devices)
    extra = await _add_device_payload(query.from_user.id, user, devices)
    trash_count = len(await _my_trash_fetch(uuid))
    if total == 0:
        await query.message.edit_text(
            txt_my_devices_empty(
                devices_used=extra.get('devices_used', 0),
                limit_ip=extra.get('limit_ip', ''),
                sub_link=extra.get('sub_link', ''),
                template=app_conf.get('text_my_devices_empty'),
            ),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [btn('btn_add_device', callback_data='add_device')],
                *([[btn('btn_my_trash', callback_data='my_trash', text_vars={'count': trash_count})]] if trash_count else []),
                [btn('btn_back_to_main', callback_data='back_to_main')],
            ])
        )
        return
    can_delete = await db_helpers.user_can_delete_own_devices(query.from_user.id)
    await query.message.edit_text(
        _my_devices_text(devices, page, can_delete=can_delete, extra=extra),
        parse_mode="HTML",
        reply_markup=_my_devices_kb(devices, page, trash_count=trash_count)
    )


@dp.callback_query(F.data == "my_devices")
async def cq_my_devices(query: CallbackQuery, state: FSMContext):
    await _my_devices_show(query, state, page=0, refresh=True)
    await query.answer()


def _client_sub_link(uuid: str) -> str:
    base_sub = (app_conf.get('sub_page_url') or '').strip().rstrip('/')
    uuid = (uuid or '').strip()
    if base_sub and uuid:
        return f"{base_sub}/sub/{uuid}"
    return ""


async def _add_device_payload(user_id: int, user: dict | None, devices: list | None) -> dict:
    uuid = (user or {}).get('xui_client_uuid') or ''
    try:
        limit_ip = await _resolve_limit_ip_for_user(user_id)
    except Exception:
        try:
            limit_ip = int((user or {}).get('limit_ip') or 0)
        except (TypeError, ValueError):
            limit_ip = 0
    limit_ip_display = str(limit_ip) if limit_ip and limit_ip > 0 else 'Без лимита'
    devices_used = len(devices or [])
    return {
        'limit_ip': limit_ip_display,
        'devices_used': devices_used,
        'sub_link': _client_sub_link(uuid),
    }


@dp.callback_query(F.data == "add_device")
async def cq_add_device(query: CallbackQuery, state: FSMContext):
    user = await db_helpers.get_user(query.from_user.id)
    uuid = (user or {}).get('xui_client_uuid', '')
    if not uuid:
        await query.answer("UUID не найден", show_alert=True)
        return
    data = await state.get_data()
    devices = data.get('my_devices')
    if devices is None:
        devices = await _my_devices_fetch(uuid)
        await state.update_data(my_devices=devices, my_devices_uuid=uuid)
    payload = await _add_device_payload(query.from_user.id, user, devices)
    text = txt_add_device(
        payload['limit_ip'],
        payload['devices_used'],
        payload['sub_link'],
        template=app_conf.get('text_add_device'),
    )
    kb_rows = []
    sub_link = payload['sub_link']
    if sub_link and len(sub_link) <= 256:
        kb_rows.append([btn('btn_referral_copy', copy_text=CopyTextButton(text=sub_link))])
    kb_rows.append([btn('btn_back', callback_data='my_devices')])
    await query.message.edit_text(
        text,
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows),
        disable_web_page_preview=True,
    )
    await query.answer()


@dp.callback_query(F.data.startswith("my_devices_p_"))
async def cq_my_devices_page(query: CallbackQuery, state: FSMContext):
    page = int(query.data.split("_")[-1])
    await _my_devices_show(query, state, page=page, refresh=False)
    await query.answer()


@dp.callback_query(F.data.startswith("my_dev_manage_"))
async def cq_my_dev_manage(query: CallbackQuery, state: FSMContext):
    """Экран управления одним устройством (удалить / назначить имя)."""
    await state.set_state(None)  # выйти из режима ввода имени, если он был активен
    idx = int(query.data.split("_")[-1])
    data = await state.get_data()
    devices = data.get('my_devices', [])
    if idx >= len(devices):
        await query.answer("Устройство не найдено", show_alert=True)
        return
    dev = devices[idx]
    user = await db_helpers.get_user(query.from_user.id)
    extra = await _add_device_payload(query.from_user.id, user, devices)
    can_delete = await db_helpers.user_can_delete_own_devices(query.from_user.id)
    await query.message.edit_text(
        _my_device_manage_text(dev, can_delete=can_delete, extra=extra),
        parse_mode="HTML",
        reply_markup=_my_device_manage_kb(idx, can_delete=can_delete),
    )
    await query.answer()


@dp.callback_query(F.data.startswith("my_dev_name_"))
async def cq_my_dev_name(query: CallbackQuery, state: FSMContext):
    """Запрос нового имени устройства."""
    idx = int(query.data.split("_")[-1])
    data = await state.get_data()
    devices = data.get('my_devices', [])
    if idx >= len(devices):
        await query.answer("Устройство не найдено", show_alert=True)
        return
    hwid = devices[idx].get('hwid', '')
    await state.update_data(rename_idx=idx, rename_hwid=hwid)
    await state.set_state(MyDeviceRename.waiting_name)
    user = await db_helpers.get_user(query.from_user.id)
    extra = await _add_device_payload(query.from_user.id, user, devices)
    dev = devices[idx]
    app = (dev.get('app') or '').strip()
    if not app:
        ua = dev.get('user_agent') or ''
        app = (ua.split('/')[0][:20] if ua else '') or ''
    await query.message.edit_text(
        txt_my_device_rename(
            max_len=_MY_DEVICE_NAME_MAX,
            devices_used=extra.get('devices_used', len(devices)),
            limit_ip=extra.get('limit_ip', ''),
            sub_link=extra.get('sub_link', ''),
            app=html.escape(app),
            model=html.escape((dev.get('model') or '').strip()),
            name=html.escape((dev.get('custom_name') or '').strip()),
            template=app_conf.get('text_my_device_rename'),
            **_device_time_vars(dev),
        ),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [btn('btn_back', callback_data=f"my_dev_manage_{idx}")]
        ]),
    )
    await query.answer()


@dp.callback_query(F.data.startswith("my_dev_del_"))
async def cq_my_dev_del(query: CallbackQuery, state: FSMContext):
    """Удаление устройства (с экрана управления)."""
    await state.set_state(None)
    idx = int(query.data.split("_")[-1])
    data = await state.get_data()
    devices = data.get('my_devices', [])
    uuid = data.get('my_devices_uuid', '')
    if idx >= len(devices) or not uuid:
        await query.answer("Устройство не найдено", show_alert=True)
        return
    if not await db_helpers.user_can_delete_own_devices(query.from_user.id):
        await query.answer(TXT_DEVICES_MANAGE_REQUIRES_PAYMENT, show_alert=True)
        return
    hwid = devices[idx].get('hwid', '')
    ok = await _my_devices_delete(uuid, hwid)
    if not ok:
        await query.answer("❌ Не удалось удалить устройство", show_alert=True)
        return
    devices.pop(idx)
    await state.update_data(my_devices=devices)
    await query.answer(
        txt_my_trash_moved(app_conf.get('text_my_trash_moved')),
        show_alert=True,
    )
    page = min(idx // _MY_DEVICES_PAGE_SIZE, max(0, (len(devices) - 1) // _MY_DEVICES_PAGE_SIZE))
    await state.update_data(my_trash=None)
    await _my_devices_show(query, state, page=page, refresh=True)


# ── Корзина устройств ────────────────────────────────────────────────────
_MY_TRASH_PAGE_SIZE = 8


async def _my_trash_fetch(uuid: str) -> list:
    base = os.getenv('XUIWEB_INTERNAL_URL', 'REDACTED_CONFIG_VALUE').rstrip('/')
    try:
        async with httpx.AsyncClient(timeout=6) as cl:
            r = await cl.get(f"{base}/devices/{uuid}/trash")
        if r.status_code == 200:
            return r.json().get('devices', [])
    except Exception as e:
        logger.warning(f"[my_trash] fetch error for {uuid}: {e}")
    return []


async def _my_trash_request(uuid: str, hwid: str | None = None) -> bool:
    """hwid=None — очистить всю корзину, иначе восстановить одно устройство."""
    base = os.getenv('XUIWEB_INTERNAL_URL', 'REDACTED_CONFIG_VALUE').rstrip('/')
    url = f"{base}/devices/{uuid}/trash" + (f"/{hwid}" if hwid else "")
    try:
        async with httpx.AsyncClient(timeout=6) as cl:
            r = await cl.delete(url)
        return r.status_code == 200
    except Exception as e:
        logger.warning(f"[my_trash] delete error: {e}")
    return False


def _my_trash_label(dev: dict) -> str:
    name = (dev.get('custom_name') or '').strip() or _my_devices_short_label(dev) or 'Устройство'
    deleted = (dev.get('deleted_at') or '')
    try:
        dt = datetime.strptime(deleted[:19], '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc)
        when = format_msk_date(dt, '%d.%m %H:%M')
    except Exception:
        when = deleted[:16]
    return f"{_my_devices_os_emoji(dev)} {name[:20]} · {when}".strip()


async def _my_trash_show(query, state: FSMContext, page: int = 0, refresh: bool = True):
    data = await state.get_data()
    uuid = data.get('my_devices_uuid', '')
    if not uuid:
        user = await db_helpers.get_user(query.from_user.id)
        uuid = (user or {}).get('xui_client_uuid', '')
    if not uuid:
        await query.answer("UUID не найден", show_alert=True)
        return
    items = data.get('my_trash') if not refresh else None
    if items is None:
        items = await _my_trash_fetch(uuid)
        await state.update_data(my_trash=items, my_devices_uuid=uuid)
    total = len(items)
    rows = []
    if total == 0:
        text = txt_my_trash_empty(app_conf.get('text_my_trash_empty'))
    else:
        pages = max(1, (total + _MY_TRASH_PAGE_SIZE - 1) // _MY_TRASH_PAGE_SIZE)
        page = max(0, min(page, pages - 1))
        text = txt_my_trash_list(count=total, template=app_conf.get('text_my_trash_list'))
        start = page * _MY_TRASH_PAGE_SIZE
        for i, dev in enumerate(items[start:start + _MY_TRASH_PAGE_SIZE]):
            rows.append([InlineKeyboardButton(
                text=_my_trash_label(dev)[:40], callback_data=f"my_trash_dev_{start + i}",
            )])
        if pages > 1:
            pager = []
            if page > 0:
                pager.append(btn('btn_page_prev', callback_data=f"my_trash_p_{page - 1}"))
            pager.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="noop"))
            if page < pages - 1:
                pager.append(btn('btn_page_next', callback_data=f"my_trash_p_{page + 1}"))
            rows.append(pager)
        rows.append([btn('btn_my_trash_clear', callback_data='my_trash_clr')])
    rows.append([btn('btn_back', callback_data='my_devices')])
    await query.message.edit_text(
        text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
    )


@dp.callback_query(F.data == "my_trash")
async def cq_my_trash(query: CallbackQuery, state: FSMContext):
    await state.set_state(None)
    await _my_trash_show(query, state, page=0, refresh=True)
    await query.answer()


@dp.callback_query(F.data.startswith("my_trash_p_"))
async def cq_my_trash_page(query: CallbackQuery, state: FSMContext):
    page = int(query.data.split("_")[-1])
    await _my_trash_show(query, state, page=page, refresh=False)
    await query.answer()


@dp.callback_query(F.data.startswith("my_trash_dev_"))
async def cq_my_trash_dev(query: CallbackQuery, state: FSMContext):
    idx = int(query.data.split("_")[-1])
    data = await state.get_data()
    items = data.get('my_trash') or []
    if idx >= len(items):
        await query.answer("Устройство не найдено", show_alert=True)
        return
    dev = items[idx]
    app_name = (dev.get('user_agent') or '').split('/')[0][:20] or 'Неизвестно'
    hwid = (dev.get('hwid') or '').strip() or '—'
    os_line = ((dev.get('os') or '') + ' ' + (dev.get('os_version') or '')).strip()
    text = txt_my_trash_device(
        model=html.escape((dev.get('custom_name') or dev.get('model') or '—')),
        os_name=html.escape(os_line or '—'),
        app=html.escape(app_name),
        hwid=html.escape(hwid),
        deleted=html.escape(_my_trash_label(dev).split('·')[-1].strip()),
        template=app_conf.get('text_my_trash_device'),
    )
    page = idx // _MY_TRASH_PAGE_SIZE
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [btn('btn_my_trash_restore', callback_data=f"my_trash_rst_{idx}")],
        [btn('btn_back', callback_data=f"my_trash_p_{page}")],
    ])
    await query.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    await query.answer()


@dp.callback_query(F.data.startswith("my_trash_rst_"))
async def cq_my_trash_restore(query: CallbackQuery, state: FSMContext):
    idx = int(query.data.split("_")[-1])
    data = await state.get_data()
    items = data.get('my_trash') or []
    uuid = data.get('my_devices_uuid', '')
    if idx >= len(items) or not uuid:
        await query.answer("Устройство не найдено", show_alert=True)
        return
    if not await _my_trash_request(uuid, items[idx].get('hwid') or ''):
        await query.answer("❌ Не удалось восстановить устройство", show_alert=True)
        return
    await query.answer(txt_my_trash_restored(app_conf.get('text_my_trash_restored')), show_alert=True)
    await _my_trash_show(query, state, page=idx // _MY_TRASH_PAGE_SIZE, refresh=True)


@dp.callback_query(F.data == "my_trash_clr")
async def cq_my_trash_clear_ask(query: CallbackQuery, state: FSMContext):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [btn('btn_my_trash_clear_confirm', callback_data='my_trash_clr_yes')],
        [btn('btn_my_trash_clear_cancel', callback_data='my_trash')],
    ])
    await query.message.edit_text(
        txt_my_trash_clear_ask(app_conf.get('text_my_trash_clear_ask')),
        parse_mode="HTML", reply_markup=kb,
    )
    await query.answer()


@dp.callback_query(F.data == "my_trash_clr_yes")
async def cq_my_trash_clear(query: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    uuid = data.get('my_devices_uuid', '')
    if not uuid:
        user = await db_helpers.get_user(query.from_user.id)
        uuid = (user or {}).get('xui_client_uuid', '')
    if not uuid or not await _my_trash_request(uuid):
        await query.answer("❌ Не удалось очистить корзину", show_alert=True)
        return
    await query.answer(txt_my_trash_cleared(app_conf.get('text_my_trash_cleared')))
    await _my_trash_show(query, state, page=0, refresh=True)


@dp.message(MyDeviceRename.waiting_name)
async def msg_my_dev_rename(message: Message, state: FSMContext):
    """Приём и сохранение нового имени устройства (через внутренний API xuiweb)."""
    name = _sanitize_my_device_name(message.text or '')
    data = await state.get_data()
    idx = data.get('rename_idx')
    hwid = data.get('rename_hwid', '')
    uuid = data.get('my_devices_uuid', '')
    devices = data.get('my_devices', [])
    if not name:
        await message.answer("❌ Пустое или недопустимое имя. Отправьте имя (до 15 символов):")
        return
    if not uuid or not hwid:
        await state.set_state(None)
        await message.answer("❌ Устройство не найдено. Откройте «Мои устройства» заново.")
        return
    ok = await _my_devices_set_name(uuid, hwid, name)
    await state.set_state(None)
    if not ok:
        await message.answer("❌ Не удалось сохранить имя. Попробуйте позже.")
        return
    if isinstance(idx, int) and 0 <= idx < len(devices):
        devices[idx]['custom_name'] = name
        await state.update_data(my_devices=devices)
    page = (idx // _MY_DEVICES_PAGE_SIZE) if isinstance(idx, int) else 0
    can_delete = await db_helpers.user_can_delete_own_devices(message.from_user.id)
    user = await db_helpers.get_user(message.from_user.id)
    extra = await _add_device_payload(message.from_user.id, user, devices)
    await message.answer(
        "✅ <b>Имя устройства сохранено</b>\n\n" + _my_devices_text(
            devices, page, can_delete=can_delete, extra=extra
        ),
        parse_mode="HTML",
        reply_markup=_my_devices_kb(devices, page),
    )


# ── конец блока "Мои устройства" ──────────────────────────────────────────────


@dp.callback_query(F.data == "website_link_email")
async def cq_website_link_email(query: CallbackQuery, state: FSMContext):
    """Предлагаем привязать реальный email."""
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [btn('btn_back', callback_data="website_access")]
    ])
    await query.message.edit_text(
        "📧 <b>Привяжите email</b>\n\n"
        "Введите ваш email — пришлём код подтверждения.\n"
        "После этого сможете входить в кабинет с любого устройства.",
        parse_mode="HTML",
        reply_markup=kb
    )
    await state.set_state(WebsiteEmailLink.waiting_email)
    await query.answer()


@dp.message(WebsiteEmailLink.waiting_email)
async def wsl_email_input(message: Message, state: FSMContext):
    """Получаем email от пользователя."""
    import re as _re, secrets as _sec
    email = message.text.strip().lower()
    if not _re.match(r'^[^@\s]+@[^@\s]+\.[^@\s]+$', email):
        await message.answer("❌ Неверный формат email. Попробуйте ещё раз:")
        return

    # Проверяем что email не занят другим пользователем
    existing = await db_helpers.get_web_user_by_email(email)
    if existing and existing.get('telegram_id') != message.from_user.id:
        await message.answer(
            "❌ Этот email уже привязан к другому аккаунту.\n"
            "Введите другой email:"
        )
        return

    from website.email_domain_policy import (
        SETTING_KEY,
        config_from_setting_value,
        is_email_domain_allowed,
        EMAIL_DOMAIN_REJECT_MESSAGE,
    )
    wc_cfg = config_from_setting_value(
        await db_helpers.get_setting_by_key(SETTING_KEY, ''),
    )
    if not is_email_domain_allowed(
        email, wc_cfg, user_already_exists=await db_helpers.email_registered_in_db(email),
    ):
        await message.answer(f"❌ {EMAIL_DOMAIN_REJECT_MESSAGE}\n\nВведите другой email:")
        return

    code = f"{_sec.randbelow(1000000):06d}"
    await state.update_data(email=email, code=code)
    await state.set_state(WebsiteEmailLink.waiting_code)

    # Отправляем код через email_sender
    try:
        import sys, os as _os
        _website_dir = _os.path.join(_os.path.dirname(__file__), 'website')
        if _website_dir not in sys.path:
            sys.path.insert(0, _website_dir)
        from email_sender import send_email, code_email_html
        project_name = app_conf.get('project_name', 'VPN')
        await send_email(
            to=email,
            subject=f"Код подтверждения — {project_name}",
            html=code_email_html(code, project_name),
            smtp_from=_os.getenv('SMTP_FROM', ''),
        )
        sent_ok = True
    except Exception as e:
        logger.error(f"[WEBSITE] Ошибка отправки кода на {email}: {e}")
        sent_ok = False

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [btn('btn_back_to_main', callback_data="back_to_main")]
    ])
    if sent_ok:
        await message.answer(
            f"📨 Код отправлен на <code>{email}</code>\n\n"
            "Введите 6-значный код из письма:",
            parse_mode="HTML",
            reply_markup=kb
        )
    else:
        await message.answer(
            f"⚠️ Не удалось отправить письмо на <code>{email}</code>\n\n"
            "Проверьте адрес и попробуйте ещё раз или введите другой email:",
            parse_mode="HTML",
            reply_markup=kb
        )
        await state.set_state(WebsiteEmailLink.waiting_email)


@dp.message(WebsiteEmailLink.waiting_code)
async def wsl_code_input(message: Message, state: FSMContext):
    """Проверяем код и привязываем email."""
    import os as _os
    data = await state.get_data()
    expected = data.get('code', '')
    email = data.get('email', '')

    if message.text.strip() != expected:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [btn('btn_back_to_main', callback_data="back_to_main")]
        ])
        await message.answer("❌ Неверный код. Попробуйте ещё раз:", reply_markup=kb)
        return

    from website.email_domain_policy import (
        SETTING_KEY,
        config_from_setting_value,
        is_email_domain_allowed,
        EMAIL_DOMAIN_REJECT_MESSAGE,
    )
    wc_cfg = config_from_setting_value(
        await db_helpers.get_setting_by_key(SETTING_KEY, ''),
    )
    if not is_email_domain_allowed(
        email, wc_cfg, user_already_exists=await db_helpers.email_registered_in_db(email),
    ):
        await state.clear()
        await message.answer(f"❌ {EMAIL_DOMAIN_REJECT_MESSAGE}")
        return

    # Привязываем email
    await db_helpers.update_user_email(message.from_user.id, email)
    await state.clear()

    site_url = (_os.getenv('SITE_URL', '').strip() or (app_conf.get('website_url') or '').strip()).rstrip('/')
    magic_url = site_url
    if site_url:
        try:
            magic_token = secrets.token_urlsafe(32)
            expires_at = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
            await db_helpers.save_web_auth_token(email, magic_token, expires_at)
            magic_url = f"{site_url}/auth/magic/{magic_token}"
        except Exception as e:
            logger.warning(f"[MAGIC] Ошибка генерации magic link после привязки email: {e}")

    kb_rows = []
    if magic_url:
        kb_rows.append([btn('btn_website_open', url=magic_url)])
    kb_rows.append([btn('btn_back_to_main', callback_data='back_to_main')])
    await message.answer(
        f"✅ <b>Email привязан!</b>\n\n"
        f"📧 <code>{email}</code>\n\n"
        f"Нажмите кнопку ниже — вы войдёте в кабинет автоматически.\n"
        f"<i>Ссылка действует 10 минут.</i>",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows),
        disable_web_page_preview=True,
    )


def _referral_share_text(user_id: int, bot_username: str) -> str:
    """Текст приглашения из text_referral_share с подставленными ссылками."""
    ref_link = f"https://t.me/{bot_username}?start={user_id}"
    _site_url = (os.getenv('SITE_URL', '').strip() or (app_conf.get('website_url') or '').strip()).rstrip('/')
    ref_link_url = f"{_site_url}/?ref={user_id}" if _site_url else ''
    share_text_template = app_conf.get('text_referral_share', 'Присоединяйся!')
    try:
        share_text = share_text_template.format(ref_link=ref_link, ref_link_url=ref_link_url)
    except Exception:
        share_text = share_text_template or 'Присоединяйся!'
    share_text = (share_text or '').strip() or 'Присоединяйся!'
    while '\n\n\n' in share_text:
        share_text = share_text.replace('\n\n\n', '\n\n')
    return share_text


@dp.callback_query(F.data == "referral_program")
async def cq_referral_program(query: CallbackQuery):
    # Проверяем блокировку
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return
        
    if str(app_conf.get('referral_program_enabled', '1')) != '1':
        await query.answer('Реферальная программа отключена', show_alert=True)
        return

    user_id = query.from_user.id
    bot_username = (await bot.get_me()).username
    ref_link = f"https://t.me/{bot_username}?start={user_id}"
    
    # Получаем статистику рефералов (лимита нет — в тексте max/осталось = бесконечно)
    referrals_today = await db_helpers.get_referrals_count_today(user_id)
    max_per_day = 'бесконечно'
    remaining_invites = 'бесконечно'
    
    # Получаем текст из настроек
    text_template = app_conf.get('text_referral_program', 
        '<b>🎁 Реферальная программа</b>\n\nПригласите друзей и получайте бонусы!\n\n<b>Ваша реферальная ссылка:</b>\n<code>{ref_link}</code>\n\n<b>Приглашения сегодня:</b> {used_invites}/{max_per_day} (осталось: {remaining_invites})\n\n• +{join_days} дня за первое подключение друга по вашей ссылке\n• +{payment_days} дней за первый платёж друга\n\nБонусы начисляются автоматически. Лимит обновляется каждый день!')
    
    # Формируем ссылку на сайт для реферальной программы
    import os as _os
    _site_url = (_os.getenv('SITE_URL', '').strip() or (app_conf.get('website_url') or '').strip()).rstrip('/')
    ref_link_url = f"{_site_url}/?ref={user_id}" if _site_url else ''

    # Заполняем шаблон
    text = text_template.format(
        ref_link=ref_link,
        ref_link_url=ref_link_url,
        used_invites=referrals_today,
        remaining_invites=remaining_invites,
        max_per_day=max_per_day,
        join_days=app_conf.get('ref_bonus_on_join_days', 3),
        payment_days=app_conf.get('ref_bonus_on_payment_days', 7)
    )
    # Клавиатура: Поделиться + Скопировать, Мои рефералы, Назад
    from urllib.parse import quote, urlencode
    # t.me/share/url?url=… Telegram сам вытаскивает из текста https-строки:
    # последнюю ставит сверху как url, остальные выкидывает — из шаблона
    # остаётся только первая строка. Весь шаблон кладём в url= (это тело
    # сообщения, не превью), text не передаём.
    share_text = _referral_share_text(user_id, bot_username)
    share_url = 'https://t.me/share/url?' + urlencode({'url': share_text}, quote_via=quote)
    # Кнопки: Поделиться + Скопировать, (опционально) партнёрка, Мои рефералы, Назад
    buttons_rows = []
    if len(share_text) <= 256:
        copy_btn = btn('btn_referral_copy', copy_text=CopyTextButton(text=share_text))
    else:
        copy_btn = btn('btn_referral_copy', callback_data='referral_copy_share')
    buttons_rows.append([btn('btn_referral_share', url=share_url), copy_btn])
    buttons_rows.append([btn('btn_my_referrals', callback_data='my_referrals')])
    buttons_rows.append([btn('btn_back_to_main', callback_data='back_to_main')])
    reply_markup = InlineKeyboardMarkup(inline_keyboard=buttons_rows)
    await query.message.edit_text(text, reply_markup=reply_markup)
    await query.answer()


@dp.callback_query(F.data == "referral_copy_share")
async def cq_referral_copy_share(query: CallbackQuery):
    """Текст приглашения длиннее 256 символов — в буфер его не положить, только уведомление."""
    await query.answer("✅ Ссылки приглашения успешно скопированы")

# ─────────────────────────────────────────────────────────────────────────────
# ПАРТНЁРСКАЯ ПРОГРАММА (bot-native, без MiniApp)
# ─────────────────────────────────────────────────────────────────────────────

import string as _string


def _gen_partner_code(telegram_id: int) -> str:
    postfix = ''.join(random.choice(_string.ascii_lowercase) for _ in range(5))
    return f"{telegram_id}{postfix}"


async def _ensure_partner_code(user_id: int) -> str | None:
    """Возвращает partner_ref_code пользователя, генерирует и сохраняет если ещё нет."""
    try:
        async with db_helpers.get_db_connection_safe() as db:
            row = await (await db.execute(
                "SELECT partner_ref_code FROM users WHERE telegram_id = ?", (user_id,)
            )).fetchone()
            if row and row[0]:
                return row[0]
            # Генерируем уникальный код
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
                    return code
    except Exception as e:
        logger.error(f"[PARTNER] Ошибка генерации кода для {user_id}: {e}")
    return None


async def _get_partner_stats(user_id: int) -> dict:
    """Возвращает статистику партнёра одним запросом."""
    try:
        async with db_helpers.get_db_connection_safe() as db:
            # Баланс и код
            row = await (await db.execute(
                "SELECT partner_balance_rub, partner_ref_code FROM users WHERE telegram_id = ?",
                (user_id,)
            )).fetchone()
            balance = float(row[0] or 0) if row else 0.0
            # Количество рефералов
            ref_row = await (await db.execute(
                "SELECT COUNT(*) FROM users WHERE invited_by = ? AND invited_by_method = 'partner'",
                (user_id,)
            )).fetchone()
            ref_count = ref_row[0] if ref_row else 0
            pay_row = await (await db.execute(
                "SELECT COUNT(*) FROM partner_accruals WHERE partner_id = ?",
                (user_id,)
            )).fetchone()
            pay_count = pay_row[0] if pay_row else 0
        return {'balance': balance, 'ref_count': ref_count, 'pay_count': pay_count}
    except Exception as e:
        logger.error(f"[PARTNER] Ошибка получения статистики для {user_id}: {e}")
        return {'balance': 0.0, 'ref_count': 0, 'pay_count': 0}


def _get_partner_min_withdraw_rub() -> int:
    try:
        v = int(float(app_conf.get('partner_min_withdraw_rub', '500') or 500))
        return max(1, v)
    except (ValueError, TypeError):
        return 500


def _partner_main_kb(balance: float, min_withdraw: int) -> InlineKeyboardMarkup:
    rows = [
        [btn('btn_partner_accruals', callback_data='partner_accruals')],
    ]
    if balance >= min_withdraw:
        rows.append([btn('btn_partner_withdraw', callback_data='partner_withdraw')])
    rows.append([btn('btn_back_to_main', callback_data='back_to_main')])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@dp.callback_query(F.data == "partner_program")
async def cq_partner_program(query: CallbackQuery):
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return

    user_id = query.from_user.id
    await query.answer()

    code = await _ensure_partner_code(user_id)
    stats = await _get_partner_stats(user_id)
    percent = await db_helpers.get_partner_percent(user_id)
    bot_me = await bot.get_me()
    min_withdraw = _get_partner_min_withdraw_rub()

    if code:
        partner_link = f"https://t.me/{bot_me.username}?start=par_{code}"
        link_line = f"\n🔗 <b>Ваша ссылка в Telegram:</b>\n<code>{partner_link}</code>\n"
    else:
        link_line = "\n⚠️ Не удалось создать ссылку. Попробуйте позже.\n"

    _site_url = os.getenv('SITE_URL', '').strip() or (app_conf.get('website_url') or '').strip()
    if _site_url:
        base = _site_url.rstrip('/')
        site_href = f"{base}/?ref=par_{code}" if code else base
        link_line += f"\n🌐 <b>Сайт:</b>\n<code>{html.escape(site_href)}</code>\n"

    balance_str = f"{stats['balance']:.2f}".rstrip('0').rstrip('.')
    pay_count = int(stats.get('pay_count', 0) or 0)

    text = txt_partner_program(
        balance_str, percent, stats['ref_count'], pay_count, link_line, min_withdraw,
        template=app_conf.get('text_partner_program'),
    )

    await query.message.edit_text(
        text,
        reply_markup=_partner_main_kb(stats['balance'], min_withdraw),
        disable_web_page_preview=True,
    )


@dp.callback_query(F.data == "partner_accruals")
async def cq_partner_accruals(query: CallbackQuery):
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return

    user_id = query.from_user.id
    await query.answer()

    accruals = await db_helpers.get_partner_accruals(user_id, limit=15)

    if not accruals:
        text = "📜 <b>История начислений</b>\n\nПока начислений нет.\nКак только ваш реферал совершит оплату — начисление появится здесь."
    else:
        lines = ["📜 <b>История начислений</b>\n"]
        for i, a in enumerate(accruals, 1):
            try:
                dt = datetime.fromisoformat(a['created_at'].replace('Z', '+00:00'))
                dt_msk = format_msk_date(dt, '%d.%m.%Y %H:%M')
            except Exception:
                dt_msk = a.get('created_at', '—')[:16]
            bonus = float(a.get('bonus') or 0)
            payer = a.get('payer_id', '—')
            lines.append(f"{i}. {dt_msk} — <b>+{bonus:.2f} ₽</b> (от <code>{payer}</code>)")
        text = '\n'.join(lines)

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [btn('btn_back', callback_data='partner_program')]
    ])
    await query.message.edit_text(text, reply_markup=kb)


@dp.callback_query(F.data == "partner_withdraw")
async def cq_partner_withdraw(query: CallbackQuery):
    if await check_user_blocked(query.from_user.id):
        await send_blocked_message(query.from_user.id, query)
        return

    user_id = query.from_user.id
    min_w = _get_partner_min_withdraw_rub()
    stats = await _get_partner_stats(user_id)
    if stats['balance'] < min_w:
        await query.answer(f"Минимум для вывода: {min_w} ₽", show_alert=True)
        return
    await query.answer()

    balance_str = f"{stats['balance']:.2f}".rstrip('0').rstrip('.')
    support_url = app_conf.get('support_url', '')

    text = txt_withdraw_request(
        balance_str, user_id,
        template=app_conf.get('text_partner_withdraw'),
    )

    rows = []
    if support_url:
        rows.append([btn('btn_support_link', url=support_url)])
    rows.append([btn('btn_back', callback_data='partner_program')])

    await query.message.edit_text(
        text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        disable_web_page_preview=True,
    )


async def _sync_runtime_page_urls(bot_username: str | None) -> None:
    """Пишет bot_url_page / site_url_page при каждом запуске бота (только чтение в админке)."""
    username = (bot_username or '').strip().lstrip('@')
    bot_url = f"https://t.me/{username}" if username else ''
    site_url = (os.getenv('SITE_URL') or '').strip().rstrip('/')
    await set_setting_value('bot_url_page', bot_url)
    await set_setting_value('site_url_page', site_url)
    logger.info(f"bot_url_page={bot_url or '—'}  site_url_page={site_url or '—'}")


# --- Событие запуска бота ---
async def on_startup(dispatcher: Dispatcher):
    """
    Выполняется при запуске бота:
    - Инициализация базы данных
    - Загрузка настроек из базы
    - Проверка подключения к X-UI серверам
    - Возобновление проверки ожидающих платежей
    """
    global bot
    await db_helpers.init_db()
    await app_conf.load_settings()
    if os.path.isfile(REMNAWAVE_DB_PATH):
        logger.info(f"Remnawave traffic DB: {REMNAWAVE_DB_PATH}")
    await apply_bot_session_from_settings(dispatcher)
    YKConfig.account_id = app_conf.get('yookassa_shop_id', '')
    YKConfig.secret_key = app_conf.get('yookassa_secret_key', '')
    bot_info = await bot.get_me()
    logger.success(f"Бот @{bot_info.username} запущен!")
    await _sync_runtime_page_urls(bot_info.username)

    # Инициализация Remnawave SDK (если включен)
    remnawave_enabled = app_conf.get('remnawave_enabled', False)
    remnawave_base_url = app_conf.get('remnawave_base_url', '')
    remnawave_api_token = app_conf.get('remnawave_api_token', '')
    
    if remnawave_enabled and remnawave_base_url and remnawave_api_token:
        try:
            await remnawave_manager_instance._ensure_initialized()
            logger.success("Remnawave SDK успешно инициализирован!")
        except Exception as e:
            logger.error(f"Ошибка инициализации Remnawave SDK: {e}")
            logger.warning("Бот продолжит работу без Remnawave")
    elif remnawave_enabled:
        logger.warning("Remnawave включен в настройках, но не указаны base_url или api_token")

    if remnawave_enabled and remnawave_base_url and remnawave_api_token:
        # Разовая расстановка TRIAL / PAID тем, кто был до обновления
        from src.panel_tags import schedule_backfill
        schedule_backfill()

    pending_payments = await db_helpers.get_pending_payments()
    logger.info(f"Найдено {len(pending_payments)} pending платежей для проверки при старте")
    for p in pending_payments:
        pid, uid, _, _, _, created_at_str, meta_str = p
        if str(pid).startswith("CRYPTO_"):
            logger.debug(f"[STARTUP] Пропуск pending CryptoBot {pid} — зачисление через webhook")
            continue
        meta = json.loads(meta_str) if meta_str else {}
        created_at = datetime.fromisoformat(created_at_str).replace(tzinfo=timezone.utc)
        age_minutes = (datetime.now(timezone.utc) - created_at).total_seconds() / 60
        if age_minutes < 15:
            logger.info(f"Возобновление автопроверки для платежа {pid}, возраст: {age_minutes:.1f} мин, metadata: {meta}")
            try:
                async def task_wrapper():
                    try:
                        await auto_check_payment_status(pid, uid, meta)
                    except Exception as e:
                        logger.error(f"Критическая ошибка в автопроверке при старте для платежа {pid}: {e}", exc_info=True)
                
                task = asyncio.create_task(task_wrapper())
                active_payment_checkers[pid] = task
                logger.info(f"Автопроверка возобновлена для платежа {pid}, задача создана: {task}")
            except Exception as e:
                logger.error(f"Ошибка возобновления автопроверки для платежа {pid}: {e}", exc_info=True)
        else:
            logger.debug(f"Пропуск платежа {pid} - слишком старый ({age_minutes:.1f} мин)")

# --- Событие остановки бота ---
async def on_shutdown(dispatcher: Dispatcher):
    """
    Выполняется при остановке бота:
    - Отмена всех фоновых задач
    - Закрытие соединений с Remnawave
    - Завершение работы
    """
    logger.info("Бот останавливается...")
    for task in active_payment_checkers.values():
        task.cancel()
    
    # Закрываем соединение с Remnawave
    try:
        await remnawave_manager_instance.close()
        logger.info("Соединение с Remnawave закрыто")
    except Exception as e:
        logger.warning(f"Ошибка при закрытии соединения с Remnawave: {e}")
    
    await asyncio.sleep(1)
    logger.info("Бот остановлен.")

# --- Главная точка входа ---
async def main():
    """
    Главная функция запуска бота:
    - Регистрирует события запуска и остановки
    - Загружает настройки из базы
    - Запускает фоновую задачу напоминаний
    - Запускает webhook сервер для YooMoney
    - Запускает polling aiogram
    """
    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)
    # Регистрируем обработчики подписок из src
    register_subscription_handlers(dp, check_user_blocked, send_blocked_message, show_main_menu)
    # Регистрируем обработчики расширения лимита устройств
    register_device_upgrade_handlers(dp, app_only_renderer=_render_renew_app_only)
    try:
        # До polling нужны актуальный токен/прокси из БД: иначе start_polling(bot) держит
        # старый bootstrap-Bot из верха файла, а on_startup уже создаёт другой — long polling идёт мимо прокси.
        await db_helpers.init_db()
        await app_conf.load_settings()
        await apply_bot_session_from_settings(dp)
        start_notification_tasks(bot)
        start_stale_payments_task(active_payment_checkers)
        start_yookassa_recheck_task(_yookassa_apply_payment_event)
        start_expired_traffic_reset_task()

        # Запускаем webhook-сервер (REDACTED_CONFIG_VALUE:8081): YooMoney, Platega, CryptoBot, …
        runner = web.AppRunner(web_app)
        await runner.setup()
        site = web.TCPSite(runner, 'REDACTED_CONFIG_VALUE', 8081)  # Слушаем на всех интерфейсах
        await site.start()
        logger.info("Webhook сервер запущен на REDACTED_CONFIG_VALUE")
        connect_url = app_conf.get('connect_page_url', '').strip() or ''
        if connect_url:
            connect_url = connect_url.rstrip('/')
            logger.info(f"  - YooMoney: {connect_url}/yoomoney/")
            logger.info(f"  - Platega: {connect_url}/platega/callback")
            logger.info(f"  - Paydex: {connect_url}/paydex/webhook")
            logger.info(f"  - YooKassa: {connect_url}/yookassa/webhook")
            logger.info(f"  - CryptoBot: {connect_url}/cryptobot/")
            logger.info(f"  - Remnawave: {connect_url}/remnawave/webhook")
            logger.info(f"  - Wata: {connect_url}/wata/webhook")
        else:
            logger.info("  - YooMoney: REDACTED_CONFIG_VALUE/yoomoney/")
            logger.info("  - Platega: REDACTED_CONFIG_VALUE/platega/callback")
            logger.info("  - Paydex: REDACTED_CONFIG_VALUE/paydex/webhook")
            logger.info("  - YooKassa: REDACTED_CONFIG_VALUE/yookassa/webhook")
            logger.info("  - CryptoBot: REDACTED_CONFIG_VALUE/cryptobot/")
            logger.info("  - Remnawave: REDACTED_CONFIG_VALUE/remnawave/webhook")
            logger.info("  - Wata: REDACTED_CONFIG_VALUE/wata/webhook")
        
        await dp.start_polling(bot)  # Запускаем polling aiogram
    finally:
        if bot and bot.session:
            await bot.session.close()

# Обработчик admin_renew_REDACTED_CONFIG_VALUE_free перенесен в src/REDACTED_CONFIG_VALUE_handlers.py

# --- Запуск скрипта ---
if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
    asyncio.run(main())