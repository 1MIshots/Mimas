"""События бота для Remnawave Admin: оплата, докупка гигабайт, блокировка, новое
устройство (его шлёт xuiweb/admin_devices.py).

Шлются сразу, в фоне: POST {RWA_ADMIN_URL}/api/v3/store-bot/events с ключом
RWA_ADMIN_API_KEY. Админка не ответила — событие теряется без повторов: полный
снимок клиентов (GET /api/admin/clients) админка сверяет раз в час, устройства
(GET /api/admin/devices) — раз в проход своего синка.

Блокировки, которые делает сама админка через API бота, сюда не шлются.
"""
from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timezone
from typing import Any, Optional, Set

import httpx
from loguru import logger

from src.rwa_admin import connected

_tasks: Set[asyncio.Task] = set()


async def _post(event: dict[str, Any]) -> None:
    url = (os.getenv('RWA_ADMIN_URL') or '').strip().rstrip('/')
    key = (os.getenv('RWA_ADMIN_API_KEY') or '').strip()
    try:
        timeout = max(0.5, min(float(os.getenv('RWA_ADMIN_TIMEOUT') or 2), 10.0))
    except ValueError:
        timeout = 2.0
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(
                f'{url}/api/v3/store-bot/events', json=event, headers={'X-API-Key': key},
            )
            resp.raise_for_status()
    except Exception as e:
        logger.warning(f"[RWA_EVENTS] {event.get('type')} для {event.get('telegram_id')} не доставлено: {e}")


def send(event_type: str, telegram_id: Any, **data: Any) -> None:
    """Поставить отправку события в фон. Без подключённой админки — ничего."""
    if not connected() or not telegram_id:
        return
    event = {
        'type': event_type,
        'telegram_id': int(telegram_id),
        'at': datetime.now(timezone.utc).isoformat(),
        **data,
    }
    try:
        task = asyncio.get_running_loop().create_task(_post(event))
    except RuntimeError:
        return
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def blocked(telegram_id: Any, reason: Optional[str]) -> None:
    send('blocked', telegram_id, reason=reason or None)


def unblocked(telegram_id: Any) -> None:
    send('unblocked', telegram_id)


async def _payment_event(payment_id: str) -> None:
    import db_helpers

    try:
        row = await db_helpers.get_payment(payment_id)
    except Exception as e:
        logger.warning(f"[RWA_EVENTS] платёж {payment_id}: {e}")
        return
    if not row:
        return
    _, telegram_id, amount, currency, _, created_at, raw_meta = tuple(row)
    try:
        meta = json.loads(raw_meta) if raw_meta else {}
    except (TypeError, ValueError):
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    kind = str(meta.get('payment_type') or 'REDACTED_CONFIG_VALUE')
    data: dict[str, Any] = {
        'payment_id': payment_id,
        'payment_type': kind,
        'amount': amount,
        'currency': currency or 'RUB',
        'paid_at': created_at,
    }
    if kind == 'traffic_renewal':
        data['traffic_gb'] = meta.get('traffic_to_add_gb')
        event_type = 'traffic_purchased'
    else:
        data['tariff_id'] = meta.get('tariff_id')
        event_type = 'payment'
    await _post({
        'type': event_type,
        'telegram_id': int(telegram_id),
        'at': datetime.now(timezone.utc).isoformat(),
        **data,
    })


def payment_succeeded(payment_id: str) -> None:
    """Оплата прошла: подписка, устройства или докупка гигабайт."""
    if not connected() or not payment_id:
        return
    try:
        task = asyncio.get_running_loop().create_task(_payment_event(payment_id))
    except RuntimeError:
        return
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
