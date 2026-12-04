"""Алькатрас — анти-DDoS фильтр выдачи подписки в xuiweb.

При включении реальные ключи получают только пользователи, прошедшие
настраиваемые пороги (возраст аккаунта, успешные платежи, суммарный трафик).
Остальным — vless-заглушка «Тех работы».
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Callable, Awaitable

SETTING_ENABLED = 'alkatras_enabled'
SETTING_MIN_DAYS = 'alkatras_min_registration_days'
SETTING_MIN_PAYMENTS = 'alkatras_min_successful_payments'
SETTING_MIN_TRAFFIC_GB = 'alkatras_min_traffic_gb'
SETTING_STUB_LINE1 = 'alkatras_stub_line1'
SETTING_STUB_LINE2 = 'alkatras_stub_line2'

DEFAULT_STUB_LINES = ('Тех работы', 'Приносим свои извинения')

GetSettingFn = Callable[[str, str | None], Awaitable[str | None]]


def _parse_nonneg_int(raw: str | None, default: int = 0) -> int:
    try:
        return max(0, int(str(raw or '').strip()))
    except (TypeError, ValueError):
        return default


def _parse_float_gb(raw: str | None, default: float = 0.0) -> float:
    try:
        return max(0.0, float(str(raw or '').strip().replace(',', '.')))
    except (TypeError, ValueError):
        return default


async def load_alkatras_settings(get_setting: GetSettingFn) -> dict[str, Any]:
    enabled = (await get_setting(SETTING_ENABLED, '0') or '0').strip() == '1'
    line1 = (await get_setting(SETTING_STUB_LINE1, DEFAULT_STUB_LINES[0]) or '').strip()
    line2 = (await get_setting(SETTING_STUB_LINE2, DEFAULT_STUB_LINES[1]) or '').strip()
    return {
        'enabled': enabled,
        'min_registration_days': _parse_nonneg_int(await get_setting(SETTING_MIN_DAYS, '30')),
        'min_successful_payments': _parse_nonneg_int(await get_setting(SETTING_MIN_PAYMENTS, '1')),
        'min_traffic_gb': _parse_float_gb(await get_setting(SETTING_MIN_TRAFFIC_GB, '1')),
        'stub_lines': [s for s in (line1, line2) if s] or list(DEFAULT_STUB_LINES),
    }


def _account_age_days(created_at_raw: str | None) -> int | None:
    if not created_at_raw:
        return None
    try:
        created = datetime.fromisoformat(str(created_at_raw).strip())
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        return max(0, int((now - created).total_seconds() // 86400))
    except (ValueError, TypeError):
        return None


async def check_alkatras_eligibility(
    *,
    cfg: dict[str, Any],
    sub_details: dict[str, Any],
    count_payments: Callable[[int], Awaitable[int]],
) -> tuple[bool, list[str]]:
    """True — пользователь проходит фильтр и может получить реальную подписку."""
    if not cfg.get('enabled'):
        return True, []

    reasons: list[str] = []
    min_days = int(cfg.get('min_registration_days') or 0)
    min_payments = int(cfg.get('min_successful_payments') or 0)
    min_traffic_gb = float(cfg.get('min_traffic_gb') or 0)

    if min_days > 0:
        age = _account_age_days(sub_details.get('created_at'))
        if age is None or age < min_days:
            reasons.append(f'registration_days<{min_days}')

    telegram_id = 0
    try:
        telegram_id = int(sub_details.get('telegram_id') or 0)
    except (TypeError, ValueError):
        telegram_id = 0

    if min_payments > 0:
        if telegram_id <= 0:
            reasons.append(f'payments<{min_payments}')
        else:
            paid = await count_payments(telegram_id)
            if paid < min_payments:
                reasons.append(f'payments<{min_payments}')

    if min_traffic_gb > 0:
        try:
            total_bytes = int(sub_details.get('total_total_bytes') or 0)
        except (TypeError, ValueError):
            total_bytes = 0
        min_bytes = int(min_traffic_gb * (1024 ** 3))
        if total_bytes < min_bytes:
            reasons.append(f'traffic<{min_traffic_gb}GB')

    return (len(reasons) == 0), reasons


async def count_successful_payments_async(
    telegram_id: int,
    get_db_connection: Callable[[], Awaitable[Any]],
) -> int:
    conn = await get_db_connection()
    if not conn:
        return 0
    try:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT COUNT(*) FROM payments WHERE telegram_id = ? AND status = 'succeeded'",
                (telegram_id,),
            )
            row = await cur.fetchone()
            return int(row[0] or 0) if row else 0
    except Exception as e:
        logging.warning('[Alkatras] payments count failed for %s: %s', telegram_id, e)
        return 0
    finally:
        await conn.close()
