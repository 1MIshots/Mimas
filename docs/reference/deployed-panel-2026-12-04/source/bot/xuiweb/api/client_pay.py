"""Создание платежа продления: POST /api/client/{id}/pay.

xuiweb не создаёт платёж сам: ищет клиента и проксирует на бот
``POST /api/renew/create-payment``. Выдача дней — webhook бота.

Не импортирует remnawave_manager / db_helpers / web_admin / src.
"""
from __future__ import annotations

import logging
import os
from typing import Any

import aiosqlite
import httpx

from .client_info_fetch import _fetch_user_row, parse_client_lookup
from .config import PROJECT_ROOT, get_bot_internal_url

ALLOWED_METHODS = frozenset({'yookassa', 'platega', 'paydex'})


def _db_path() -> str:
    return str(PROJECT_ROOT / 'vpn_bot.db')


async def _get_ro_connection():
    db_path = _db_path()
    if not os.path.exists(db_path):
        return None
    conn = await aiosqlite.connect(f'file:{db_path}?mode=ro', uri=True, timeout=30)
    await conn.execute('PRAGMA busy_timeout=30000;')
    return conn


def parse_pay_body(body: Any) -> tuple[dict | None, str | None]:
    if not isinstance(body, dict):
        return None, 'json body required'

    method = str(body.get('payment_method') or body.get('method') or '').strip().lower()
    if not method:
        return None, 'payment_method is required'
    if method not in ALLOWED_METHODS:
        return None, 'unknown payment method'

    raw_tid = body.get('tariff_id')
    try:
        tariff_id = int(raw_tid)
    except (TypeError, ValueError):
        return None, 'tariff_id is required'
    if tariff_id <= 0:
        return None, 'invalid tariff_id'

    return_url = str(body.get('return_url') or '').strip()
    if return_url and not return_url.startswith(('http://', 'https://')):
        return None, 'invalid return_url'
    if len(return_url) > 2048:
        return None, 'invalid return_url'

    email = str(body.get('email') or '').strip()
    if email.startswith('tg:') or (email and '@' not in email):
        email = ''

    return {
        'tariff_id': tariff_id,
        'payment_method': method,
        'return_url': return_url,
        'email': email,
    }, None


async def create_client_renew_payment(
    identifier: str,
    *,
    body: Any = None,
) -> tuple[dict, int]:
    """Возвращает (тело JSON, HTTP-код)."""
    try:
        lookup_by, lookup_value = parse_client_lookup(identifier)
    except ValueError:
        return {'ok': False, 'error': 'invalid identifier'}, 400

    payload, err = parse_pay_body(body)
    if err or not payload:
        return {'ok': False, 'error': err or 'json body required'}, 400

    conn = await _get_ro_connection()
    if not conn:
        return {'ok': False, 'error': 'database not available'}, 503

    try:
        user_raw = await _fetch_user_row(conn, lookup_by=lookup_by, lookup_value=lookup_value)
        if not user_raw:
            return {'ok': False, 'error': 'client not found'}, 404
        telegram_id = int(user_raw['telegram_id'])
        if int(user_raw.get('is_blocked') or 0) == 1:
            return {'ok': False, 'error': 'account blocked'}, 403
    except Exception as e:
        logging.error(f'[client_pay] DB error identifier={identifier!r}: {e}')
        return {'ok': False, 'error': str(e)}, 500
    finally:
        await conn.close()

    bot_url = get_bot_internal_url()
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            response = await client.post(
                f'{bot_url}/api/renew/create-payment',
                json={
                    'user_id': telegram_id,
                    'tariff_id': payload['tariff_id'],
                    'method': payload['payment_method'],
                    'return_url': payload['return_url'],
                    'email': payload['email'],
                },
            )
    except httpx.TimeoutException:
        logging.error(f'[client_pay] bot timeout user={telegram_id}')
        return {'ok': False, 'error': 'bot unavailable'}, 502
    except httpx.RequestError as e:
        logging.error(f'[client_pay] bot request user={telegram_id}: {e}')
        return {'ok': False, 'error': 'bot unavailable'}, 502

    try:
        data = response.json()
    except Exception:
        logging.error(
            f'[client_pay] bot non-json status={response.status_code} user={telegram_id}'
        )
        return {'ok': False, 'error': 'bot unavailable'}, 502

    if not isinstance(data, dict):
        return {'ok': False, 'error': 'bot unavailable'}, 502

    if data.get('ok'):
        data['lookup'] = {'by': lookup_by, 'value': lookup_value}
        data['telegram_id'] = telegram_id
        return data, 200

    status = response.status_code if response.status_code >= 400 else 400
    return data, status
