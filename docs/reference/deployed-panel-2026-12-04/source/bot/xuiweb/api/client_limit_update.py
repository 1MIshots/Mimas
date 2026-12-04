"""Смена лимита устройств для POST /api/client/updatelimitdevices/{id}.

Пишет users.limit_ip и, если Remnawave доступна, hwidDeviceLimit в панели.
Не импортирует remnawave_manager / db_helpers / web_admin / src.
"""

from __future__ import annotations

import logging
import os
from typing import Any

import aiosqlite

from .client_info_fetch import _fetch_user_row, parse_client_lookup
from .config import PROJECT_ROOT
from .remnawave_panel import get_setting, resolve_panel_user_id, set_panel_hwid_device_limit


def _db_path() -> str:
    return str(PROJECT_ROOT / 'vpn_bot.db')


async def _get_rw_connection():
    db_path = _db_path()
    if not os.path.exists(db_path):
        return None
    conn = await aiosqlite.connect(db_path, timeout=30)
    await conn.execute('PRAGMA busy_timeout=30000;')
    return conn


def parse_limit_value(raw: Any) -> int:
    if raw is None or raw == '':
        raise ValueError('limit is required')
    if isinstance(raw, bool):
        raise ValueError('limit must be an integer')
    try:
        n = int(raw)
    except (TypeError, ValueError):
        raise ValueError('limit must be an integer') from None
    if n < 0:
        raise ValueError('limit cannot be negative')
    return n


def extract_limit_from_payload(body: Any, query_limit: Any) -> int:
    raw = None
    if isinstance(body, dict):
        if body.get('limit') is not None:
            raw = body.get('limit')
        elif body.get('limit_ip') is not None:
            raw = body.get('limit_ip')
    if raw is None:
        raw = query_limit
    return parse_limit_value(raw)


async def update_client_device_limit(
    identifier: str,
    *,
    body: Any = None,
    query_limit: Any = None,
) -> tuple[dict, int]:
    """Возвращает (тело JSON, HTTP-код)."""
    try:
        lookup_by, lookup_value = parse_client_lookup(identifier)
    except ValueError:
        return {'ok': False, 'error': 'invalid identifier'}, 400

    try:
        new_limit = extract_limit_from_payload(body, query_limit)
    except ValueError as e:
        return {'ok': False, 'error': str(e)}, 400

    conn = await _get_rw_connection()
    if not conn:
        return {'ok': False, 'error': 'database not available'}, 503

    try:
        user_raw = await _fetch_user_row(conn, lookup_by=lookup_by, lookup_value=lookup_value)
        if not user_raw:
            return {'ok': False, 'error': 'client not found'}, 404

        telegram_id = int(user_raw['telegram_id'])
        old_limit = int(user_raw.get('limit_ip') or 0)
        base_url = await get_setting(conn, 'remnawave_base_url') or ''
        token = await get_setting(conn, 'remnawave_api_token') or ''

        await conn.execute(
            'UPDATE users SET limit_ip = ? WHERE telegram_id = ?',
            (new_limit, telegram_id),
        )
        if old_limit != new_limit:
            try:
                await conn.execute(
                    'INSERT INTO device_limit_changes '
                    '(telegram_id, old_limit, new_limit, source, payment_id, reason) '
                    'VALUES (?, ?, ?, ?, NULL, ?)',
                    (telegram_id, old_limit, new_limit, 'api', 'xuiweb'),
                )
            except Exception as audit_err:
                logging.warning(f'[client_limit] device_limit_changes: {audit_err}')
        await conn.commit()
    except Exception as e:
        logging.error(f'[client_limit] DB error identifier={identifier!r}: {e}')
        return {'ok': False, 'error': str(e)}, 500
    finally:
        await conn.close()

    remnawave_updated = False
    remnawave_error = None
    if base_url and token:
        user_id = await resolve_panel_user_id(
            user_raw, base_url=base_url, token=token,
        )
        if not user_id:
            remnawave_error = 'remnawave user not found'
        else:
            remnawave_updated, remnawave_error = await set_panel_hwid_device_limit(
                user_id, new_limit, base_url=base_url, token=token,
            )
            if remnawave_updated:
                remnawave_error = None
                logging.info(
                    f'[client_limit] Remnawave hwidDeviceLimit={new_limit} '
                    f'userId={user_id} telegram_id={telegram_id}'
                )

    return {
        'ok': True,
        'lookup': {'by': lookup_by, 'value': lookup_value},
        'telegram_id': telegram_id,
        'old_limit': old_limit,
        'new_limit': new_limit,
        'remnawave_updated': remnawave_updated,
        'remnawave_error': remnawave_error,
    }, 200
