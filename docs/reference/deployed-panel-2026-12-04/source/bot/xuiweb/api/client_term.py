"""Продление и уменьшение срока — тот же grant_REDACTED_CONFIG_VALUE, что кнопка в модалке.

Клиенту ничего не отправляется.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any

import aiosqlite

from .client_info_fetch import _fetch_user_row, parse_client_lookup
from .config import PROJECT_ROOT

_MAX_DAYS = 3650


def _db_path() -> str:
    return str(PROJECT_ROOT / 'vpn_bot.db')


def parse_days(raw: Any) -> int:
    if isinstance(raw, bool) or isinstance(raw, float) or raw is None or raw == '':
        raise ValueError('days must be a positive integer')
    try:
        days = int(str(raw).strip())
    except (TypeError, ValueError):
        raise ValueError('days must be a positive integer') from None
    if days < 1 or days > _MAX_DAYS:
        raise ValueError('days must be a positive integer')
    return days


def parse_expires_at(raw: Any) -> datetime:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError('expires_at is required')
    try:
        dt = datetime.fromisoformat(raw.strip().replace('Z', '+00:00'))
    except ValueError:
        raise ValueError('expires_at must be UTC ISO-8601') from None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _row_expiry(user: dict) -> datetime | None:
    raw = user.get('REDACTED_CONFIG_VALUE_end_date')
    if not raw:
        return None
    if isinstance(raw, datetime):
        dt = raw
    else:
        try:
            dt = datetime.fromisoformat(str(raw).replace('Z', '+00:00'))
        except ValueError:
            return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


async def _mark_active(telegram_id: int) -> None:
    path = _db_path()
    if not os.path.exists(path):
        return
    conn = await aiosqlite.connect(path, timeout=30)
    try:
        await conn.execute('PRAGMA busy_timeout=30000;')
        async with conn.execute('PRAGMA table_info(users)') as cur:
            rows = await cur.fetchall()
        if 'is_active' not in {str(row[1]) for row in rows}:
            return
        await conn.execute(
            'UPDATE users SET is_active = 1 WHERE telegram_id = ?',
            (telegram_id,),
        )
        await conn.commit()
    finally:
        await conn.close()


async def _load_user(identifier: str) -> tuple[dict | None, dict, int]:
    try:
        lookup_by, lookup_value = parse_client_lookup(identifier)
    except ValueError:
        return None, {'ok': False, 'error': 'invalid identifier'}, 400

    from .client_limit_update import _get_rw_connection

    conn = await _get_rw_connection()
    if not conn:
        return None, {'ok': False, 'error': 'database not available'}, 503
    try:
        user = await _fetch_user_row(conn, lookup_by=lookup_by, lookup_value=lookup_value)
    finally:
        await conn.close()
    if not user:
        return None, {'ok': False, 'error': 'client not found'}, 404
    user['_lookup_by'] = lookup_by
    user['_lookup_value'] = lookup_value
    return user, {}, 200


async def _grant(user: dict, days: int, target: datetime | None, *, mark_active: bool) -> tuple[dict, int]:
    telegram_id = int(user['telegram_id'])
    if bool(user.get('is_blocked') or 0):
        return {'ok': False, 'error': 'user_blocked'}, 400
    limit_ip = int(user.get('limit_ip') or 0)
    from app_config import app_conf
    from subscription_manager import grant_subscription

    try:
        await app_conf.load_settings()
    except Exception as e:
        logging.error(f'[client_term] settings {telegram_id}: {type(e).__name__}: {e}')
        return {'ok': False, 'error': 'REDACTED_CONFIG_VALUE update failed'}, 500
    try:
        result = await grant_subscription(
            telegram_id,
            days,
            limit_ip=limit_ip,
            apply_default_squad=False,
            fetch_sub_link=False,
            target_expiry=target,
        )
    except Exception as e:
        logging.error(f'[client_term] grant {telegram_id}: {type(e).__name__}: {e}')
        return {'ok': False, 'error': 'REDACTED_CONFIG_VALUE update failed'}, 500
    if not result or not result.get('expiry_date'):
        return {'ok': False, 'error': 'REDACTED_CONFIG_VALUE update failed'}, 500
    if mark_active:
        try:
            await _mark_active(telegram_id)
        except Exception as e:
            logging.warning(f'[client_term] is_active {telegram_id}: {e}')
    return {
        'ok': True,
        'lookup': {'by': user['_lookup_by'], 'value': user['_lookup_value']},
        'telegram_id': telegram_id,
        'expires_at': _iso(result['expiry_date']),
    }, 200


async def extend_days(identifier: str, body: Any) -> tuple[dict, int]:
    payload = body if isinstance(body, dict) else {}
    try:
        days = parse_days(payload.get('days'))
    except ValueError as e:
        return {'ok': False, 'error': str(e)}, 400
    user, err, status = await _load_user(identifier)
    if not user:
        return err, status
    result, code = await _grant(user, days, None, mark_active=True)
    if code == 200:
        result['days'] = days
    return result, code


async def reduce_days(identifier: str, body: Any) -> tuple[dict, int]:
    payload = body if isinstance(body, dict) else {}
    try:
        days = parse_days(payload.get('days'))
    except ValueError as e:
        return {'ok': False, 'error': str(e)}, 400
    user, err, status = await _load_user(identifier)
    if not user:
        return err, status
    result, code = await _grant(user, -days, None, mark_active=False)
    if code == 200:
        result['days'] = days
    return result, code


async def extend_until(identifier: str, body: Any) -> tuple[dict, int]:
    payload = body if isinstance(body, dict) else {}
    try:
        target = parse_expires_at(payload.get('expires_at'))
    except ValueError as e:
        return {'ok': False, 'error': str(e)}, 400
    user, err, status = await _load_user(identifier)
    if not user:
        return err, status
    if not user.get('xui_client_uuid'):
        return {'ok': False, 'error': 'client has no REDACTED_CONFIG_VALUE'}, 400
    now = datetime.now(timezone.utc)
    current = _row_expiry(user)
    base = current if current and current > now else now
    if target <= base:
        return {'ok': False, 'error': 'expires_at must be later than the current end'}, 400
    result, code = await _grant(user, 1, target, mark_active=True)
    if code == 200:
        result['requested_expires_at'] = _iso(target)
    return result, code


async def reduce_until(identifier: str, body: Any) -> tuple[dict, int]:
    payload = body if isinstance(body, dict) else {}
    try:
        target = parse_expires_at(payload.get('expires_at'))
    except ValueError as e:
        return {'ok': False, 'error': str(e)}, 400
    user, err, status = await _load_user(identifier)
    if not user:
        return err, status
    if not user.get('xui_client_uuid'):
        return {'ok': False, 'error': 'client has no REDACTED_CONFIG_VALUE'}, 400
    current = _row_expiry(user)
    now = datetime.now(timezone.utc)
    if not current or current <= now:
        return {'ok': False, 'error': 'REDACTED_CONFIG_VALUE is not active'}, 400
    if target >= current:
        return {'ok': False, 'error': 'expires_at must be earlier than the current end'}, 400
    result, code = await _grant(user, -1, target, mark_active=False)
    if code == 200:
        result['requested_expires_at'] = _iso(target)
    return result, code
