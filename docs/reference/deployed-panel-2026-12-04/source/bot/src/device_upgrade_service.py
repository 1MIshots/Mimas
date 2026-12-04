"""
Сервис расчёта и применения апгрейда лимита устройств.

Принципы:
- Меняем колонку users.limit_ip в БД и сразу hwidDeviceLimit в Remnawave.
- Сроки подписки не уменьшаются никогда.
- Только увеличение лимита (downgrade — отдельная операция).
- Ошибка панели не откатывает запись в БД.

Модель ценообразования B (за слот в день):
    price = (new_limit - old_limit) * days_left * price_per_slot_per_day

Все настройки хранятся в таблице settings:
- device_upgrade_enabled            — фича включена (0/1)
- device_downgrade_enabled          — бесплатное уменьшение лимита (0/1, по умолчанию 1)
- device_upgrade_max_limit          — потолок лимита через self-service
- device_upgrade_min_days_left      — минимум дней подписки, чтобы апгрейдить
- device_upgrade_min_price          — минимальный чек (округление вверх)
- device_upgrade_price_per_slot_per_day — цена слота в день, ₽
"""
from __future__ import annotations

import json
import logging
import math
from datetime import datetime, timezone
from typing import Optional

import aiosqlite
import pytz

import db_helpers
from app_config import app_conf

logger = logging.getLogger(__name__)


async def _sync_limit_to_remnawave(telegram_id: int, limit_ip: int) -> None:
    try:
        from remnawave_manager import remnawave_manager_instance
        ok = await remnawave_manager_instance.set_hwid_device_limit_for_telegram_id(
            telegram_id, limit_ip,
        )
        if not ok:
            logger.warning(
                f"[DEVICE_UPGRADE] Remnawave hwidDeviceLimit не обновлён "
                f"user={telegram_id} limit={limit_ip}"
            )
    except Exception as e:
        logger.warning(
            f"[DEVICE_UPGRADE] Remnawave sync user={telegram_id} limit={limit_ip}: {e}"
        )


# ---- Утилиты ----

def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _moscow_tz():
    return pytz.timezone('Europe/Moscow')


def _parse_dt(value) -> Optional[datetime]:
    """Парсит дату из БД. Возвращает aware-datetime в UTC или None."""
    if not value:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        except Exception:
            try:
                dt = datetime.strptime(str(value), '%Y-%m-%d %H:%M:%S')
            except Exception:
                return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _setting_int(key: str, default: int) -> int:
    try:
        v = app_conf.get(key, default)
        if v is None or str(v).strip() == '':
            return default
        return int(v)
    except (ValueError, TypeError):
        return default


def _setting_float(key: str, default: float) -> float:
    try:
        v = app_conf.get(key, default)
        if v is None or str(v).strip() == '':
            return default
        return float(v)
    except (ValueError, TypeError):
        return default


def _setting_bool(key: str, default: bool) -> bool:
    v = app_conf.get(key, '1' if default else '0')
    return str(v).strip().lower() in ('1', 'true', 'yes', 'on')


# ---- Основная бизнес-логика ----

def _config_snapshot() -> dict:
    """Собирает текущие настройки апгрейда в один dict."""
    return {
        'enabled': _setting_bool('device_upgrade_enabled', False),
        'max_limit': _setting_int('device_upgrade_max_limit', 20),
        'min_days_left': _setting_int('device_upgrade_min_days_left', 3),
        'min_price': _setting_float('device_upgrade_min_price', 30.0),
        'price_per_slot_per_day': _setting_float('device_upgrade_price_per_slot_per_day', 5.0),
    }


def _calc_price(old_limit: int, new_limit: int, days_left: int, price_per_slot_per_day: float, min_price: float) -> float:
    """Цена апгрейда по модели B + округление вверх до min_price."""
    raw = (new_limit - old_limit) * days_left * price_per_slot_per_day
    if raw <= 0:
        return 0.0
    raw = math.ceil(raw)
    if raw < min_price:
        raw = math.ceil(min_price)
    return float(raw)


async def _get_user(telegram_id: int) -> Optional[dict]:
    async with db_helpers.get_db_connection_safe() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(
            "SELECT telegram_id, limit_ip, REDACTED_CONFIG_VALUE_end_date, xui_client_uuid "
            "FROM users WHERE telegram_id = ?",
            (telegram_id,),
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None


async def calculate_upgrade_price(telegram_id: int, new_limit: int) -> dict:
    """
    Возвращает структуру:
        {
            'allowed': bool,
            'reason': str | None,        # причина отказа (для UI)
            'old_limit': int,
            'new_limit': int,
            'days_left': int,
            'REDACTED_CONFIG_VALUE_end_date': str | None,
            'price': float,              # ₽
            'currency': 'RUB',
            'config': {...}              # snapshot настроек на момент расчёта
        }
    """
    cfg = _config_snapshot()
    result = {
        'allowed': False,
        'reason': None,
        'old_limit': 0,
        'new_limit': int(new_limit) if new_limit else 0,
        'days_left': 0,
        'REDACTED_CONFIG_VALUE_end_date': None,
        'price': 0.0,
        'currency': 'RUB',
        'config': cfg,
    }

    if not cfg['enabled']:
        result['reason'] = 'feature_disabled'
        return result

    user = await _get_user(telegram_id)
    if not user:
        result['reason'] = 'user_not_found'
        return result

    old_limit = int(user.get('limit_ip') or 0)
    result['old_limit'] = old_limit

    end_dt = _parse_dt(user.get('REDACTED_CONFIG_VALUE_end_date'))
    if not end_dt:
        result['reason'] = 'no_active_REDACTED_CONFIG_VALUE'
        return result

    days_left = max(0, (end_dt - _now_utc()).days)
    result['days_left'] = days_left
    result['REDACTED_CONFIG_VALUE_end_date'] = end_dt.astimezone(_moscow_tz()).strftime('%d.%m.%Y')

    if days_left < cfg['min_days_left']:
        result['reason'] = 'too_few_days_left'
        return result

    new_limit = int(new_limit or 0)
    if new_limit <= 0:
        result['reason'] = 'invalid_new_limit'
        return result

    if new_limit > cfg['max_limit']:
        result['reason'] = 'over_max_limit'
        return result

    # Безлимитный (0) считаем «выше любого числа»
    if old_limit == 0:
        result['reason'] = 'already_unlimited'
        return result

    if new_limit <= old_limit:
        result['reason'] = 'not_an_upgrade'
        return result

    price = _calc_price(
        old_limit=old_limit,
        new_limit=new_limit,
        days_left=days_left,
        price_per_slot_per_day=cfg['price_per_slot_per_day'],
        min_price=cfg['min_price'],
    )
    result['price'] = price
    result['allowed'] = True
    return result


async def get_available_options(telegram_id: int) -> dict:
    """
    Возвращает список доступных вариантов апгрейда для UI:
        {
            'allowed': bool,
            'reason': str | None,
            'old_limit': int,
            'days_left': int,
            'REDACTED_CONFIG_VALUE_end_date': str | None,
            'options': [ {new_limit, price}, ... ]
        }
    Список лимитов формируется как: old+1, old+2, old+3, +5, +10, ..., до max_limit.
    """
    base = await calculate_upgrade_price(telegram_id, new_limit=0)  # просто чтобы получить контекст
    out = {
        'allowed': base['reason'] in (None, 'invalid_new_limit', 'not_an_upgrade'),
        'reason': base['reason'] if base['reason'] not in (None, 'invalid_new_limit', 'not_an_upgrade') else None,
        'old_limit': base['old_limit'],
        'days_left': base['days_left'],
        'REDACTED_CONFIG_VALUE_end_date': base['REDACTED_CONFIG_VALUE_end_date'],
        'options': [],
        'config': base['config'],
    }

    if out['reason']:
        return out

    cfg = base['config']
    old = base['old_limit']
    if old <= 0:
        out['allowed'] = False
        out['reason'] = 'already_unlimited'
        return out

    # Показываем все целые от old+1 до max_limit включительно (например, old=3, max=30 → 4..30).
    candidates = list(range(old + 1, cfg['max_limit'] + 1))
    for lim in candidates:
        priced = await calculate_upgrade_price(telegram_id, lim)
        if priced['allowed']:
            out['options'].append({'new_limit': lim, 'price': priced['price']})

    if not out['options']:
        out['allowed'] = False
        out['reason'] = 'no_options'
    return out


def get_min_downgrade_limit() -> int:
    """Нижняя граница self-service понижения — trial_limit_ip, но не ниже 1."""
    floor = _setting_int('trial_limit_ip', 1)
    return floor if floor > 0 else 1


def is_device_limit_selling_enabled() -> bool:
    return _setting_bool('device_upgrade_enabled', False)


def tariff_limit_not_below(tariff_limit: int, user_limit: int) -> bool:
    """Тариф не ниже текущего лимита. 0 = безлимит, выше любого конечного."""
    try:
        tl = int(tariff_limit or 0)
        ul = int(user_limit or 0)
    except (TypeError, ValueError):
        return False
    if ul <= 0:
        return tl <= 0
    if tl <= 0:
        return True
    return tl >= ul


def sort_renew_limit_pages(limits) -> list[int]:
    """Конечные лимиты по возрастанию, безлимит (0) в конце."""
    nums = []
    for x in limits or []:
        try:
            nums.append(int(x or 0))
        except (TypeError, ValueError):
            continue
    finite = sorted({n for n in nums if n > 0})
    extra = sorted({n for n in nums if n <= 0})
    return finite + extra


def is_downgrade_enabled() -> bool:
    """Клиенту разрешено бесплатно уменьшать лимит (бот и кабинет).

    Уменьшение живёт внутри той же фичи, что и продажа: если продажа
    выключена — уменьшать тоже нельзя, даже по старому сообщению в боте.
    """
    if not is_device_limit_selling_enabled():
        return False
    return _setting_bool('device_downgrade_enabled', True)


def can_offer_downgrade(old_limit: int) -> bool:
    """Есть ли куда понизить: текущий лимит строго выше trial_limit_ip."""
    if not is_downgrade_enabled():
        return False
    try:
        old = int(old_limit or 0)
    except (TypeError, ValueError):
        return False
    if old <= 0:
        return False
    return old > get_min_downgrade_limit()


async def count_hwid_devices(uuid: str | None, *, timeout: float = 6.0) -> int:
    """Сколько записей с HWID у uuid — через локальный xuiweb /devices/amount."""
    uid = (uuid or '').strip()
    if not uid:
        return 0

    import os
    import httpx

    base = (os.getenv('XUIWEB_INTERNAL_URL') or 'REDACTED_CONFIG_VALUE').rstrip('/')
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(f"{base}/devices/amount/{uid}")
        if resp.status_code == 200:
            data = resp.json() or {}
            return int(data.get('total') or 0)
    except Exception as e:
        logger.warning(f"[DEVICE_DOWNGRADE] /devices/amount не ответил для {uid}: {e}")

    try:
        from xuiweb.api.device_fetch import fetch_devices_amount_payload
        body, status = await fetch_devices_amount_payload(uid)
        if status == 200:
            return int((body or {}).get('total') or 0)
    except Exception as e:
        logger.warning(f"[DEVICE_DOWNGRADE] fallback count HWID failed for {uid}: {e}")
    return 0


async def get_downgrade_options(telegram_id: int) -> dict:
    """Варианты понижения: trial_limit_ip … current-1."""
    floor = get_min_downgrade_limit()
    out = {
        'allowed': False,
        'reason': None,
        'old_limit': 0,
        'min_limit': floor,
        'uuid': None,
        'options': [],
    }
    if not is_downgrade_enabled():
        out['reason'] = 'feature_disabled'
        return out

    user = await _get_user(telegram_id)
    if not user:
        out['reason'] = 'user_not_found'
        return out

    old = int(user.get('limit_ip') or 0)
    out['old_limit'] = old
    out['uuid'] = (user.get('xui_client_uuid') or '').strip() or None

    if old <= 0:
        out['reason'] = 'already_unlimited'
        return out
    if old <= floor:
        out['reason'] = 'at_min_limit'
        return out

    out['options'] = [{'new_limit': lim} for lim in range(floor, old)]
    if not out['options']:
        out['reason'] = 'at_min_limit'
        return out
    out['allowed'] = True
    return out


async def calculate_downgrade(telegram_id: int, new_limit: int) -> dict:
    """Проверка, что new_limit — валидное понижение (без проверки занятых слотов)."""
    info = await get_downgrade_options(telegram_id)
    result = {
        'allowed': False,
        'reason': info.get('reason'),
        'old_limit': info.get('old_limit') or 0,
        'new_limit': int(new_limit or 0),
        'min_limit': info.get('min_limit') or get_min_downgrade_limit(),
        'uuid': info.get('uuid'),
    }
    if not info.get('allowed'):
        return result
    try:
        target = int(new_limit)
    except (TypeError, ValueError):
        result['reason'] = 'invalid_new_limit'
        return result
    result['new_limit'] = target
    allowed = {int(o['new_limit']) for o in info.get('options') or []}
    if target not in allowed:
        result['reason'] = 'invalid_new_limit'
        return result
    result['allowed'] = True
    result['reason'] = None
    return result


async def apply_downgrade(telegram_id: int, new_limit: int) -> dict:
    """
    Понижает limit_ip, если занятых HWID не больше нового лимита.

    Returns:
        allowed, reason, old_limit, new_limit, occupied, applied
    """
    calc = await calculate_downgrade(telegram_id, new_limit)
    occupied = await count_hwid_devices(calc.get('uuid'))
    calc['occupied'] = occupied
    calc['applied'] = False
    if not calc.get('allowed'):
        return calc
    if occupied > int(calc['new_limit']):
        calc['allowed'] = False
        calc['reason'] = 'devices_busy'
        return calc

    applied = await apply_upgrade(
        telegram_id,
        int(calc['new_limit']),
        source='user_downgrade',
        reason='self-service downgrade',
    )
    calc['applied'] = bool(applied.get('ok'))
    if not calc['applied']:
        calc['allowed'] = False
        calc['reason'] = applied.get('message') or 'apply_failed'
        return calc
    if applied.get('old_limit', -1) >= 0:
        calc['old_limit'] = applied['old_limit']
    return calc


async def get_monthly_price_for_limit(
    new_limit: int,
    enabled_methods: Optional[set] = None,
) -> Optional[dict]:
    """Возвращает «месячный» тариф для указанного лимита устройств.

    Учитываются только RUB-тарифы: CryptoBot (USDT) и TG Stars (XTR) исключаются,
    чтобы не показать клиенту «100 ₽», когда в БД лежит «100 звёзд».

    Логика поиска (первый успешный шаг):
        1. Минимальный по цене активный тариф с limit_ip == new_limit и days в
           диапазоне 24..35 (≈ «месяц»).
        2. Fallback: минимальный по цене активный тариф с limit_ip == new_limit
           любой длительности. Длительность в ответе всегда реальная (поле days),
           поэтому клиент не введён в заблуждение — увидит честное «/ N дней».

    Args:
        new_limit: лимит устройств, для которого ищем тариф.
        enabled_methods: множество включённых RUB-методов оплаты (например
            {'yookassa', 'platega', 'wata', 'wata2'}). Если задано — учитываем только
            тарифы, чей payment_method универсальный ('', 'all', 'both') ИЛИ
            входит в это множество. Если None/пусто — фильтр по методу не
            применяется.

    Returns:
        {'name': str, 'days': int, 'price': float, 'traffic_gb': float} или None,
        если ничего не подошло. ``traffic_gb`` — из поля тарифа; 0 если не задано.
    """
    try:
        new_limit = int(new_limit)
    except (TypeError, ValueError):
        return None
    if new_limit <= 0:
        return None

    method_filter = ""
    method_params: list = []
    if enabled_methods:
        methods_lower = []
        seen_m: set[str] = set()
        for m in enabled_methods:
            slug = str(m).strip().lower()
            if slug in ('wata', 'wata2'):
                slug = 'wata'
            if slug and slug not in seen_m:
                seen_m.add(slug)
                methods_lower.append(slug)
        if methods_lower:
            placeholders = ",".join("?" * len(methods_lower))
            method_filter = (
                "AND (LOWER(COALESCE(payment_method, '')) IN ('', 'all', 'both') "
                f"     OR LOWER(payment_method) IN ({placeholders})) "
            )
            method_params = methods_lower

    rub_filter = (
        "AND UPPER(COALESCE(currency, 'RUB')) = 'RUB' "
        "AND COALESCE(payment_method, '') NOT IN ('cryptobot', 'tgstar') "
    )

    # (sql, params) по приоритету: сначала «месячный» диапазон, потом любой тариф.
    queries = (
        (
            "SELECT name, days, price, COALESCE(traffic_gb, 0) AS traffic_gb FROM tariffs "
            "WHERE is_active = 1 AND limit_ip = ? AND days BETWEEN 24 AND 35 "
            f"{rub_filter}{method_filter}"
            "ORDER BY price ASC LIMIT 1",
            [new_limit, *method_params],
        ),
        (
            "SELECT name, days, price, COALESCE(traffic_gb, 0) AS traffic_gb FROM tariffs "
            "WHERE is_active = 1 AND limit_ip = ? "
            f"{rub_filter}{method_filter}"
            "ORDER BY price ASC LIMIT 1",
            [new_limit, *method_params],
        ),
    )

    try:
        async with db_helpers.get_db_connection_safe() as db:
            db.row_factory = aiosqlite.Row
            for sql, params in queries:
                async with db.execute(sql, tuple(params)) as cursor:
                    row = await cursor.fetchone()
                if row:
                    return {
                        'name': row['name'] or '',
                        'days': int(row['days'] or 0),
                        'price': float(row['price'] or 0),
                        'traffic_gb': float(row['traffic_gb'] or 0),
                    }
    except Exception as e:
        logger.warning(
            f"[DEVICE_UPGRADE] Не удалось получить месячный тариф для limit={new_limit}: {e}"
        )
    return None


async def apply_upgrade(
    telegram_id: int,
    new_limit: int,
    *,
    payment_id: Optional[str] = None,
    source: str = 'user_purchase',
    reason: Optional[str] = None,
) -> dict:
    """
    Применяет апгрейд/даунгрейд лимита: users.limit_ip, device_limit_changes и hwidDeviceLimit в Remnawave.

    Идемпотентность: если payment_id уже использовался — повторно лимит в БД не меняется,
    но в Remnawave значение всё равно пушится (на случай прошлого сбоя панели).

    Args:
        telegram_id: ID пользователя
        new_limit: Новый лимит устройств
        payment_id: ID платежа (для аудита и защиты от дубликатов)
        source: 'user_purchase' | 'admin' | 'tariff_renewal' | 'trial' | 'refund' | ...
        reason: Произвольный комментарий (показывается в админке)

    Returns:
        {'ok': bool, 'message': str, 'old_limit': int, 'new_limit': int}
    """
    try:
        async with db_helpers.get_db_connection_safe() as db:
            db.row_factory = aiosqlite.Row

            if payment_id:
                async with db.execute(
                    "SELECT id FROM device_limit_changes WHERE payment_id = ?",
                    (payment_id,),
                ) as cur:
                    existing = await cur.fetchone()
                if existing:
                    logger.info(f"[DEVICE_UPGRADE] Платёж {payment_id} уже применён ранее — пропуск БД")
                    await _sync_limit_to_remnawave(telegram_id, int(new_limit))
                    return {'ok': True, 'message': 'already_applied', 'old_limit': -1, 'new_limit': new_limit}

            async with db.execute(
                "SELECT limit_ip FROM users WHERE telegram_id = ?",
                (telegram_id,),
            ) as cur:
                row = await cur.fetchone()
            if not row:
                return {'ok': False, 'message': 'user_not_found', 'old_limit': 0, 'new_limit': new_limit}

            old_limit = int(row['limit_ip'] or 0)
            new_limit = int(new_limit)

            if new_limit < 0:
                return {'ok': False, 'message': 'invalid_new_limit', 'old_limit': old_limit, 'new_limit': new_limit}

            await db.execute(
                "UPDATE users SET limit_ip = ? WHERE telegram_id = ?",
                (new_limit, telegram_id),
            )
            await db.execute(
                "INSERT INTO device_limit_changes (telegram_id, old_limit, new_limit, source, payment_id, reason) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (telegram_id, old_limit, new_limit, source, payment_id, reason),
            )
            await db.commit()

        await _sync_limit_to_remnawave(telegram_id, new_limit)

        logger.info(
            f"[DEVICE_UPGRADE] user={telegram_id} {old_limit} -> {new_limit} "
            f"source={source} payment_id={payment_id}"
        )
        return {
            'ok': True,
            'message': 'applied',
            'old_limit': old_limit,
            'new_limit': new_limit,
        }
    except Exception as e:
        logger.error(
            f"[DEVICE_UPGRADE] Ошибка применения апгрейда user={telegram_id} new_limit={new_limit}: {e}",
            exc_info=True,
        )
        return {'ok': False, 'message': str(e), 'old_limit': 0, 'new_limit': new_limit}


def build_payment_metadata(telegram_id: int, new_limit: int, calc: dict) -> dict:
    """
    Готовит payload для metadata_json платежа.
    Сохраняем достаточно данных, чтобы при успешной оплате применить апгрейд
    без повторного похода в БД (но мы всё равно перепроверим текущий limit_ip).
    """
    return {
        # Используем 'payment_type' (как в проекте: traffic_reset / traffic_renewal),
        # чтобы process_successful_payment мог распознать апгрейд.
        'payment_type': 'device_limit_upgrade',
        'telegram_user_id': telegram_id,
        'new_limit': int(new_limit),
        'old_limit': int(calc.get('old_limit') or 0),
        'days_left_at_purchase': int(calc.get('days_left') or 0),
        'price': float(calc.get('price') or 0),
        'currency': calc.get('currency', 'RUB'),
        'price_per_slot_per_day': float(calc.get('config', {}).get('price_per_slot_per_day') or 0),
    }


def parse_payment_metadata(metadata_json: str | dict | None) -> Optional[dict]:
    """
    Извлекает данные апгрейда из metadata платежа.
    Возвращает None, если это не апгрейд лимита.
    """
    if not metadata_json:
        return None
    try:
        meta = metadata_json if isinstance(metadata_json, dict) else json.loads(metadata_json)
    except Exception:
        return None
    if not isinstance(meta, dict):
        return None
    if meta.get('payment_type') != 'device_limit_upgrade':
        return None
    try:
        return {
            'telegram_id': int(meta.get('telegram_user_id') or meta.get('telegram_id') or 0),
            'new_limit': int(meta.get('new_limit') or 0),
            'old_limit': int(meta.get('old_limit') or 0),
            'price': float(meta.get('price') or 0),
        }
    except (ValueError, TypeError):
        return None
