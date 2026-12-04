"""Бизнес-метрики за сегодня (UTC) для защищённого API xuiweb."""

from __future__ import annotations

import os
from typing import Any

import aiosqlite

from .config import PROJECT_ROOT

_PAYMENTS_TODAY_SQL = (
    "SELECT COUNT(*) AS cnt, SUM(amount) AS total "
    "FROM payments "
    "WHERE status = 'succeeded' AND currency = 'RUB' "
    "AND datetime(created_at) >= datetime('now', 'start of day')"
)


def _db_path() -> str:
    return str(PROJECT_ROOT / 'vpn_bot.db')


async def _get_ro_connection():
    db_path = _db_path()
    if not os.path.exists(db_path):
        return None
    conn = await aiosqlite.connect(f'file:{db_path}?mode=ro', uri=True, timeout=30)
    await conn.execute('PRAGMA busy_timeout=30000;')
    return conn


async def _table_has_column(conn: aiosqlite.Connection, table: str, column: str) -> bool:
    conn.row_factory = aiosqlite.Row
    async with conn.execute(f'PRAGMA table_info({table})') as cur:
        rows = await cur.fetchall()
    return any(row['name'] == column for row in rows)


async def fetch_today_business_stats() -> dict[str, Any]:
    """Успешные RUB-платежи, регистрации и подключения за текущие UTC-сутки."""
    empty = {
        'payments_today': {'count': 0, 'sum_rub': 0.0},
        'registrations_today': {'count': 0},
        'connected_today': {'count': 0},
    }
    conn = await _get_ro_connection()
    if conn is None:
        return empty
    try:
        conn.row_factory = aiosqlite.Row

        async with conn.execute(_PAYMENTS_TODAY_SQL) as cur:
            pay_row = await cur.fetchone()
        pay_count = int(pay_row['cnt'] or 0) if pay_row else 0
        pay_sum = float(pay_row['total'] or 0) if pay_row else 0.0

        has_is_blocked = await _table_has_column(conn, 'users', 'is_blocked')
        if has_is_blocked:
            today_where = (
                "COALESCE(is_blocked, 0) = 0 "
                "AND date(created_at) = date('now')"
            )
        else:
            today_where = "date(created_at) = date('now')"

        async with conn.execute(
            f"SELECT COUNT(*) AS cnt FROM users WHERE {today_where}"
        ) as cur:
            reg_row = await cur.fetchone()
        reg_count = int(reg_row['cnt'] or 0) if reg_row else 0

        traffic_parts = []
        if await _table_has_column(conn, 'users', 'total_bytes'):
            traffic_parts.append('COALESCE(total_bytes, 0) > 0')
        if await _table_has_column(conn, 'users', 'total_total_bytes'):
            traffic_parts.append('COALESCE(total_total_bytes, 0) > 0')
        connected_count = 0
        if traffic_parts:
            async with conn.execute(
                f"SELECT COUNT(*) AS cnt FROM users WHERE {today_where} "
                f"AND ({' OR '.join(traffic_parts)})"
            ) as cur:
                connected_row = await cur.fetchone()
            connected_count = int(connected_row['cnt'] or 0) if connected_row else 0

        return {
            'payments_today': {
                'count': pay_count,
                'sum_rub': round(pay_sum, 2),
            },
            'registrations_today': {
                'count': reg_count,
            },
            'connected_today': {
                'count': connected_count,
            },
        }
    finally:
        await conn.close()
