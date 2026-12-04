"""Выгрузка платежей GET /api/payments."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

import aiosqlite

from .client_info_fetch import _get_ro_connection
from .client_payments_fetch import _normalize_payment_row

# slug → условие по payment_id. Wata 2 проверяется раньше Wata.
_METHOD_SQL = {
    'yookassa': (
        "(payment_id LIKE 'YK_%' OR lower(payment_id) LIKE '%yookassa%'"
        " OR TRIM(COALESCE(json_extract(metadata_json, '$.yookassa_shop_id'), '')) != '')"
    ),
    'platega': "payment_id LIKE 'PLATEGA_%'",
    'paydex': "payment_id LIKE 'PAYDEX_%'",
    'wata2': "payment_id LIKE 'WATA2_%'",
    'wata': "(payment_id LIKE 'WATA_%' AND payment_id NOT LIKE 'WATA2_%')",
    'yoomoney': "payment_id LIKE 'YOOMONEY_%'",
    'cryptobot': "(payment_id LIKE 'CRYPTOBOT_%' OR payment_id LIKE 'CRYPTO_%')",
    'tgstar': "payment_id LIKE 'TGSTAR_%'",
    'usdt': "payment_id LIKE 'USDT_%'",
}

_METHOD_META = {
    'yookassa': ('yookassa', 'yk'),
    'platega': ('platega',),
    'paydex': ('paydex',),
    'wata2': ('wata2',),
    'wata': ('wata',),
    'yoomoney': ('yoomoney',),
    'cryptobot': ('cryptobot', 'crypto'),
    'tgstar': ('tgstar', 'tg_star', 'telegram_stars'),
    'usdt': ('usdt',),
}


def payment_method_slug(payment_id: str, metadata: Any) -> str:
    """Метод оплаты: префикс payment_id, иначе metadata.payment_method."""
    pid = (payment_id or '').strip()
    upper = pid.upper()
    if upper.startswith('WATA2_'):
        return 'wata2'
    if upper.startswith('WATA_'):
        return 'wata'
    if upper.startswith('PAYDEX_'):
        return 'paydex'
    if upper.startswith('PLATEGA_'):
        return 'platega'
    if upper.startswith('YOOMONEY_'):
        return 'yoomoney'
    if upper.startswith('YK_') or 'yookassa' in pid.lower():
        return 'yookassa'
    if upper.startswith('CRYPTOBOT_') or upper.startswith('CRYPTO_'):
        return 'cryptobot'
    if upper.startswith('TGSTAR_'):
        return 'tgstar'
    if upper.startswith('USDT_'):
        return 'usdt'
    meta_method = ''
    if isinstance(metadata, dict):
        if str(metadata.get('yookassa_shop_id') or '').strip():
            return 'yookassa'
        meta_method = str(metadata.get('payment_method') or metadata.get('cms_name') or '').strip().lower()
    for slug, needles in _METHOD_META.items():
        if any(n in meta_method for n in needles):
            if slug == 'wata' and 'wata2' in meta_method:
                return 'wata2'
            return slug
    return meta_method


def _parse_day(raw: str | None, *, name: str) -> str | None:
    text = (raw or '').strip()
    if not text:
        return None
    day = text[:10]
    try:
        datetime.strptime(day, '%Y-%m-%d')
    except ValueError as e:
        raise ValueError(f'invalid {name}') from e
    return day


def _method_clause(method: str) -> str:
    prefix = _METHOD_SQL[method]
    needles = _METHOD_META[method]
    meta_parts = []
    for needle in needles:
        meta_parts.append(
            "lower(COALESCE(json_extract(metadata_json, '$.payment_method'), '')) LIKE ?"
        )
        meta_parts.append(
            "lower(COALESCE(json_extract(metadata_json, '$.cms_name'), '')) LIKE ?"
        )
    meta_sql = ' OR '.join(meta_parts)
    if method == 'wata':
        meta_sql = f"(({meta_sql}) AND lower(COALESCE(json_extract(metadata_json, '$.payment_method'), '')) NOT LIKE '%wata2%')"
    return f"({prefix} OR {meta_sql})"


def _method_params(method: str) -> list[str]:
    return [f'%{needle}%' for needle in _METHOD_META[method] for _ in range(2)]


async def fetch_payments_export(
    *,
    date_from: str | None = None,
    date_to: str | None = None,
    status: str | None = None,
    method: str | None = None,
) -> tuple[dict, int]:
    """Все платежи или выборка по периоду, статусу и методу."""
    try:
        day_from = _parse_day(date_from, name='from')
        day_to = _parse_day(date_to, name='to')
    except ValueError as e:
        return {'ok': False, 'error': str(e)}, 400
    if day_from and day_to and day_from > day_to:
        return {'ok': False, 'error': 'from is after to'}, 400

    status_norm = (status or '').strip().lower()
    method_norm = (method or '').strip().lower()
    if method_norm and method_norm not in _METHOD_SQL:
        return {
            'ok': False,
            'error': 'unknown method',
            'methods': sorted(_METHOD_SQL),
        }, 400

    where = ['1=1']
    params: list[Any] = []
    if day_from:
        where.append("substr(created_at, 1, 10) >= ?")
        params.append(day_from)
    if day_to:
        where.append("substr(created_at, 1, 10) <= ?")
        params.append(day_to)
    if status_norm:
        where.append("lower(COALESCE(status, '')) = ?")
        params.append(status_norm)
    if method_norm:
        where.append(_method_clause(method_norm))
        params.extend(_method_params(method_norm))

    conn = await _get_ro_connection()
    if not conn:
        return {'ok': False, 'error': 'database not available'}, 503
    try:
        conn.row_factory = aiosqlite.Row
        async with conn.execute(
            f"""
            SELECT * FROM payments
            WHERE {' AND '.join(where)}
            ORDER BY created_at DESC
            """,
            tuple(params),
        ) as cur:
            rows = await cur.fetchall()
        payments = []
        for row in rows:
            item = _normalize_payment_row(dict(row))
            item['method'] = payment_method_slug(
                str(item.get('payment_id') or ''),
                item.get('metadata'),
            )
            payments.append(item)
        return {
            'ok': True,
            'filters': {
                'from': day_from,
                'to': day_to,
                'status': status_norm or None,
                'method': method_norm or None,
            },
            'count': len(payments),
            'payments': payments,
        }, 200
    except Exception as e:
        logging.error(f"[payments_export] {e}")
        return {'ok': False, 'error': str(e)}, 500
    finally:
        await conn.close()
