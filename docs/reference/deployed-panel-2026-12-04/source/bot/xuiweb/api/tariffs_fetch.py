"""Тарифы продления (таблица tariffs) для GET /api/tariffs."""

from __future__ import annotations

import logging
import os
from typing import Any

import aiosqlite

from .config import PROJECT_ROOT

_INT_COLUMNS = frozenset({
    'id', 'days', 'is_active', 'sort_order', 'traffic_gb', 'limit_ip',
})
_FLOAT_COLUMNS = frozenset({'price'})

# Как в кабинете: пусто / all / both — тариф доступен любому методу оплаты.
_UNIVERSAL_METHODS = frozenset({'', 'all', 'both'})


def _db_path() -> str:
    return str(PROJECT_ROOT / 'vpn_bot.db')


async def _get_ro_connection():
    db_path = _db_path()
    if not os.path.exists(db_path):
        return None
    conn = await aiosqlite.connect(f'file:{db_path}?mode=ro', uri=True, timeout=30)
    await conn.execute('PRAGMA busy_timeout=30000;')
    return conn


def _normalize_row(raw: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in raw.items():
        if value is None:
            out[key] = None
        elif key in _INT_COLUMNS:
            try:
                out[key] = int(value)
            except (TypeError, ValueError):
                out[key] = value
        elif key in _FLOAT_COLUMNS:
            try:
                out[key] = float(value)
            except (TypeError, ValueError):
                out[key] = value
        else:
            out[key] = value
    return out


def normalize_payment_method(raw: Any) -> str:
    return str(raw or '').strip().lower()


def tariff_method_key(row: dict[str, Any]) -> str:
    pm = normalize_payment_method(row.get('payment_method'))
    return pm or 'all'


def tariff_matches_method(row: dict[str, Any], method: str) -> bool:
    if not method:
        return True
    pm = normalize_payment_method(row.get('payment_method'))
    if pm in _UNIVERSAL_METHODS:
        return True
    return pm == method


def group_by_payment_method(tariffs: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in tariffs:
        key = tariff_method_key(row)
        grouped.setdefault(key, []).append(row)
    return dict(sorted(grouped.items()))


async def fetch_renewal_tariffs(
    *,
    active_only: bool = False,
    payment_method: str | None = None,
) -> tuple[dict, int]:
    """Тарифы продления из ``tariffs``. Возвращает (тело JSON, HTTP-код)."""
    method = normalize_payment_method(payment_method) if payment_method else ''

    conn = await _get_ro_connection()
    if not conn:
        return {'ok': False, 'error': 'database not available'}, 503

    try:
        conn.row_factory = aiosqlite.Row
        sql = 'SELECT * FROM tariffs'
        if active_only:
            sql += ' WHERE is_active = 1'
        sql += ' ORDER BY sort_order ASC, id ASC'
        async with conn.execute(sql) as cur:
            rows = await cur.fetchall()
        tariffs = [_normalize_row(dict(row)) for row in rows]
        if method:
            tariffs = [row for row in tariffs if tariff_matches_method(row, method)]

        payload: dict[str, Any] = {
            'ok': True,
            'count': len(tariffs),
            'tariffs': tariffs,
        }
        if method:
            payload['payment_method'] = method
        else:
            payload['by_payment_method'] = group_by_payment_method(tariffs)
        return payload, 200
    except Exception as e:
        logging.error(f'[tariffs] Ошибка чтения tariffs: {e}')
        return {'ok': False, 'error': str(e)}, 500
    finally:
        await conn.close()
