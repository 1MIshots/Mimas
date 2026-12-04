"""Информация о клиенте для GET /api/client/info/{identifier}."""

from __future__ import annotations

import logging
import os
import re
from typing import Any

import aiosqlite

from .config import PROJECT_ROOT
from .remnawave_panel import fetch_panel_user, get_setting, local_rw_ref

_IDENTIFIER_RE = re.compile(r'^\d+$')

_USER_INT_COLUMNS = frozenset({
    'telegram_id', 'is_trial_used', 'current_server_id', 'notified_expiring',
    'notified_expired', 'is_active', 'limit_ip', 'invited_by', 'pinned',
    'remnawave_user_id', 'free_renewal_used', 'total_bytes', 'total_total_bytes',
    'is_blocked', 'trial_help_sent',
})

_USER_FLOAT_COLUMNS = frozenset({
    'partner_balance_rub', 'partner_percent_rub',
})


def _db_path() -> str:
    return str(PROJECT_ROOT / 'vpn_bot.db')


def parse_client_lookup(identifier: str) -> tuple[str, str]:
    """Число → telegram_id, иначе → uuid (xui_client_uuid / remnawave_short_uuid)."""
    ident = (identifier or '').strip()
    if not ident:
        raise ValueError('empty identifier')
    if _IDENTIFIER_RE.fullmatch(ident):
        return 'telegram_id', ident
    return 'uuid', ident.lower()


async def _get_ro_connection():
    db_path = _db_path()
    if not os.path.exists(db_path):
        return None
    conn = await aiosqlite.connect(f'file:{db_path}?mode=ro', uri=True, timeout=30)
    await conn.execute('PRAGMA busy_timeout=30000;')
    return conn


def _normalize_user_row(raw: dict[str, Any]) -> dict[str, Any]:
    """Все колонки users как в БД, с нормализацией типов для JSON."""
    out: dict[str, Any] = {}
    for key, value in raw.items():
        if value is None:
            out[key] = None
        elif key in _USER_INT_COLUMNS:
            try:
                out[key] = int(value)
            except (TypeError, ValueError):
                out[key] = value
        elif key in _USER_FLOAT_COLUMNS:
            try:
                out[key] = float(value)
            except (TypeError, ValueError):
                out[key] = value
        else:
            out[key] = value
    return out


async def _fetch_user_row(conn, *, lookup_by: str, lookup_value: str) -> dict | None:
    conn.row_factory = aiosqlite.Row
    if lookup_by == 'telegram_id':
        query = 'SELECT * FROM users WHERE telegram_id = ? LIMIT 1'
        params = (int(lookup_value),)
    else:
        query = (
            'SELECT * FROM users WHERE '
            "LOWER(COALESCE(xui_client_uuid, '')) = ? "
            "OR LOWER(COALESCE(remnawave_short_uuid, '')) = ? "
            'LIMIT 1'
        )
        params = (lookup_value, lookup_value)

    async with conn.execute(query, params) as cur:
        row = await cur.fetchone()
    return dict(row) if row else None


async def _fetch_payments_summary(conn, telegram_id: int) -> dict[str, Any]:
    async with conn.execute(
        """
        SELECT
            (SELECT COUNT(*)
             FROM payments
             WHERE telegram_id = ? AND status = 'succeeded') AS successful_count,
            (SELECT COALESCE(SUM(amount), 0)
             FROM payments
             WHERE telegram_id = ?
               AND status = 'succeeded'
               AND UPPER(COALESCE(currency, 'RUB')) = 'RUB') AS total_rub
        """,
        (telegram_id, telegram_id),
    ) as cur:
        row = await cur.fetchone()

    return {
        'successful_count': int(row[0] or 0) if row else 0,
        'total_rub': float(row[1] or 0) if row else 0.0,
    }


async def fetch_client_info_payload(identifier: str) -> tuple[dict, int]:
    """Возвращает (тело JSON, HTTP-код)."""
    try:
        lookup_by, lookup_value = parse_client_lookup(identifier)
    except ValueError:
        return {'ok': False, 'error': 'invalid identifier'}, 400

    conn = await _get_ro_connection()
    if not conn:
        return {'ok': False, 'error': 'database not available'}, 503

    try:
        user_raw = await _fetch_user_row(conn, lookup_by=lookup_by, lookup_value=lookup_value)
        if not user_raw:
            return {'ok': False, 'error': 'client not found'}, 404

        telegram_id = int(user_raw['telegram_id'])
        payments_summary = await _fetch_payments_summary(conn, telegram_id)
        numeric_id, short_uuid = local_rw_ref(user_raw)
        base_url = await get_setting(conn, 'remnawave_base_url')
        token = await get_setting(conn, 'remnawave_api_token')
        user_norm = _normalize_user_row(user_raw)
        raw_password = user_raw.get('password_node')
        user_norm['password_node'] = (str(raw_password).strip() if raw_password else None) or None
    except Exception as e:
        logging.error(f"[client_info] Ошибка для identifier={identifier!r}: {e}")
        return {'ok': False, 'error': str(e)}, 500
    finally:
        await conn.close()

    remnawave = await fetch_panel_user(
        numeric_id=numeric_id,
        short_uuid=short_uuid,
        base_url=base_url or '',
        token=token or '',
    )

    return {
        'ok': True,
        'lookup': {
            'by': lookup_by,
            'value': lookup_value,
        },
        'user': user_norm,
        'payments_summary': payments_summary,
        'remnawave': remnawave,
    }, 200
