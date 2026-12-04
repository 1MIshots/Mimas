"""Перепроверка pending-платежей ЮKassa через API.

Страховка на случай, когда вебхук не дошёл или не прошёл проверку (API не
ответил): ЮKassa повторяет уведомления всё реже, и без перепроверки
оплаченный платёж может ждать зачисления часами.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable

from loguru import logger

import db_helpers

RECHECK_INTERVAL_SECONDS = int(os.getenv('YOOKASSA_RECHECK_INTERVAL', '120'))
MIN_AGE_MINUTES = float(os.getenv('YOOKASSA_RECHECK_MIN_AGE_MIN', '3'))
MAX_AGE_HOURS = float(os.getenv('YOOKASSA_RECHECK_MAX_AGE_HOURS', '24'))
BATCH_LIMIT = int(os.getenv('YOOKASSA_RECHECK_BATCH', '30'))
MAX_CONSECUTIVE_FAILS = 2

# У остальных платёжек id с префиксом (PLATEGA_, WATA_, PAYDEX_, CRYPTO_, …).
_YOOKASSA_ID_RE = re.compile(
    r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
)

ApplyEvent = Callable[[str, str, dict, object], Awaitable[None]]

_next_check: dict[str, datetime] = {}


def _recheck_delay(age: timedelta) -> timedelta:
    minutes = age.total_seconds() / 60
    if minutes < 30:
        return timedelta(minutes=2)
    if minutes < 180:
        return timedelta(minutes=10)
    return timedelta(minutes=30)


def _parse_created(value: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


async def _pending_yookassa_rows(now: datetime) -> list[tuple[str, str, datetime]]:
    newest = (now - timedelta(minutes=MIN_AGE_MINUTES)).isoformat()
    oldest = (now - timedelta(hours=MAX_AGE_HOURS)).isoformat()
    async with db_helpers.get_db_connection_safe() as db:
        async with db.execute(
            """
            SELECT payment_id, metadata_json, created_at
            FROM payments
            WHERE status = 'pending'
              AND created_at IS NOT NULL
              AND created_at >= ?
              AND created_at <= ?
            ORDER BY created_at DESC
            LIMIT 500
            """,
            (oldest, newest),
        ) as cursor:
            rows = await cursor.fetchall()
    out = []
    for pid, meta_json, created in rows:
        pid = str(pid)
        created_at = _parse_created(created)
        if created_at and _YOOKASSA_ID_RE.match(pid):
            out.append((pid, meta_json or '', created_at))
    return out


def _credentials() -> dict:
    from app_config import app_conf
    from src.pay.yookassa import get_site_yookassa_credentials_from_env

    site_shop, site_secret = get_site_yookassa_credentials_from_env()
    return {
        'bot_shop_id': app_conf.get('yookassa_shop_id', '') or '',
        'bot_secret_key': app_conf.get('yookassa_secret_key', '') or '',
        'site_shop_id': site_shop,
        'site_secret_key': site_secret,
    }


async def recheck_pending_yookassa(apply_event: ApplyEvent) -> dict:
    """Один проход. Возвращает счётчики для лога/тестов."""
    from src.pay.yookassa import find_yookassa_payment

    stats = {'checked': 0, 'succeeded': 0, 'canceled': 0, 'failed': 0}
    creds = _credentials()
    if not (creds['bot_shop_id'] and creds['bot_secret_key']) and not (
        creds['site_shop_id'] and creds['site_secret_key']
    ):
        return stats

    now = datetime.now(timezone.utc)
    rows = await _pending_yookassa_rows(now)
    alive = {pid for pid, _, _ in rows}
    for pid in list(_next_check):
        if pid not in alive:
            _next_check.pop(pid, None)

    fails_in_row = 0
    for pid, meta_json, created_at in rows:
        if stats['checked'] >= BATCH_LIMIT:
            break
        due = _next_check.get(pid)
        if due and due > now:
            continue
        _next_check[pid] = now + _recheck_delay(now - created_at)
        stats['checked'] += 1

        try:
            meta = json.loads(meta_json) if meta_json else {}
        except (json.JSONDecodeError, TypeError):
            meta = {}

        payment = await find_yookassa_payment(pid, metadata=meta, timeout=10.0, **creds)
        if payment is None:
            stats['failed'] += 1
            fails_in_row += 1
            if fails_in_row >= MAX_CONSECUTIVE_FAILS:
                logger.warning('[YK_RECHECK] API ЮKassa не отвечает — проход прерван')
                break
            continue
        fails_in_row = 0

        status = str(getattr(payment, 'status', '') or '').lower()
        if status == 'succeeded':
            event_type = 'payment.succeeded'
        elif status in ('canceled', 'failed'):
            event_type = 'payment.canceled'
        else:
            continue

        db_payment = await db_helpers.get_payment(pid)
        if not db_payment or db_payment[4] != 'pending':
            continue
        try:
            payment_object = dict(payment)
        except Exception:
            payment_object = {'id': pid, 'status': status}

        logger.info(f'[YK_RECHECK] {pid}: в API {status}, вебхук не обработан — применяем')
        try:
            await apply_event(event_type, pid, payment_object, db_payment)
        except Exception as e:
            logger.error(f'[YK_RECHECK] {pid}: ошибка применения {event_type}: {e}', exc_info=True)
            continue
        _next_check.pop(pid, None)
        stats['succeeded' if status == 'succeeded' else 'canceled'] += 1

    return stats


async def yookassa_recheck_loop(apply_event: ApplyEvent) -> None:
    await asyncio.sleep(30)
    while True:
        try:
            stats = await recheck_pending_yookassa(apply_event)
            if stats['succeeded'] or stats['canceled']:
                logger.info(f'[YK_RECHECK] {stats}')
        except Exception as e:
            logger.error(f'[YK_RECHECK] Ошибка прохода: {e}', exc_info=True)
        await asyncio.sleep(RECHECK_INTERVAL_SECONDS)


def start_yookassa_recheck_task(apply_event: ApplyEvent) -> None:
    """Запускает фоновую задачу. ``YOOKASSA_RECHECK_INTERVAL=0`` — выключить."""
    if RECHECK_INTERVAL_SECONDS <= 0:
        logger.info('[YK_RECHECK] Отключено (YOOKASSA_RECHECK_INTERVAL=0)')
        return
    asyncio.create_task(yookassa_recheck_loop(apply_event))
