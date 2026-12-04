"""Платежи клиента для GET /api/client/payments/{id}."""

from __future__ import annotations

import json
import logging
from typing import Any

import aiosqlite

from .client_info_fetch import (
    _fetch_user_row,
    _get_ro_connection,
    parse_client_lookup,
)

_PAYMENT_INT_COLUMNS = frozenset({'telegram_id', 'pwa_notified'})
_PAYMENT_FLOAT_COLUMNS = frozenset({'amount'})


def _parse_metadata(raw: Any) -> Any:
    if raw is None or raw == '':
        return None
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return raw


def _normalize_payment_row(raw: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in raw.items():
        if key == 'metadata_json':
            out['metadata'] = _parse_metadata(value)
            continue
        if value is None:
            out[key] = None
        elif key in _PAYMENT_INT_COLUMNS:
            try:
                out[key] = int(value)
            except (TypeError, ValueError):
                out[key] = value
        elif key in _PAYMENT_FLOAT_COLUMNS:
            try:
                out[key] = float(value)
            except (TypeError, ValueError):
                out[key] = value
        else:
            out[key] = value
    return out


async def _fetch_payments(conn, telegram_id: int) -> list[dict[str, Any]]:
    conn.row_factory = aiosqlite.Row
    async with conn.execute(
        """
        SELECT * FROM payments
        WHERE telegram_id = ?
        ORDER BY created_at DESC
        """,
        (telegram_id,),
    ) as cur:
        rows = await cur.fetchall()
    return [_normalize_payment_row(dict(row)) for row in rows]


async def fetch_client_payments_payload(identifier: str) -> tuple[dict, int]:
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
        payments = await _fetch_payments(conn, telegram_id)
        return {
            'ok': True,
            'lookup': {
                'by': lookup_by,
                'value': lookup_value,
            },
            'telegram_id': telegram_id,
            'count': len(payments),
            'payments': payments,
        }, 200
    except Exception as e:
        logging.error(f"[client_payments] Ошибка для identifier={identifier!r}: {e}")
        return {'ok': False, 'error': str(e)}, 500
    finally:
        await conn.close()
