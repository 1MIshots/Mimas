"""Блокировка и разблокировка клиента — та же последовательность, что в модалке админки."""

from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any

import aiosqlite

from .block_reasons import normalize_block_reason
from .client_info_fetch import _fetch_user_row, parse_client_lookup
from .config import PROJECT_ROOT
from .remnawave_panel import get_setting, resolve_panel_user_id, set_panel_user_enabled


def _db_path() -> str:
    return str(PROJECT_ROOT / 'vpn_bot.db')


async def _get_rw_connection():
    db_path = _db_path()
    if not os.path.exists(db_path):
        return None
    conn = await aiosqlite.connect(db_path, timeout=30)
    await conn.execute('PRAGMA busy_timeout=30000;')
    await conn.execute('PRAGMA journal_mode=WAL;')
    return conn


async def _columns(conn) -> set[str]:
    async with conn.execute('PRAGMA table_info(users)') as cur:
        rows = await cur.fetchall()
    return {str(row[1]) for row in rows}


async def _ensure_column(conn, columns: set[str], name: str, ddl: str) -> set[str]:
    if name in columns:
        return columns
    try:
        await conn.execute(ddl)
        columns.add(name)
    except Exception:
        pass
    return columns


def _parse_end(raw: Any) -> datetime | None:
    if not raw:
        return None
    if isinstance(raw, datetime):
        dt = raw
    else:
        try:
            dt = datetime.fromisoformat(str(raw).replace('Z', '+00:00'))
        except (TypeError, ValueError):
            return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _lookup_payload(lookup_by: str, lookup_value: str, telegram_id: int) -> dict:
    return {
        'lookup': {'by': lookup_by, 'value': lookup_value},
        'telegram_id': telegram_id,
    }


async def block_client(identifier: str, body: Any) -> tuple[dict, int]:
    try:
        lookup_by, lookup_value = parse_client_lookup(identifier)
    except ValueError:
        return {'ok': False, 'error': 'invalid identifier'}, 400

    payload = body if isinstance(body, dict) else {}
    reason = normalize_block_reason(payload.get('reason') or payload.get('reason_preset'), payload.get('reason_custom'))
    if not reason:
        return {'ok': False, 'error': 'reason is required'}, 400

    conn = await _get_rw_connection()
    if not conn:
        return {'ok': False, 'error': 'database not available'}, 503

    try:
        user = await _fetch_user_row(conn, lookup_by=lookup_by, lookup_value=lookup_value)
        if not user:
            return {'ok': False, 'error': 'client not found'}, 404
        telegram_id = int(user['telegram_id'])
        if bool(user.get('is_blocked') or 0):
            return {'ok': False, 'error': 'user_already_blocked'}, 400

        columns = await _columns(conn)
        columns = await _ensure_column(conn, columns, 'is_blocked', 'ALTER TABLE users ADD COLUMN is_blocked INTEGER DEFAULT 0')
        columns = await _ensure_column(conn, columns, 'reason_block', 'ALTER TABLE users ADD COLUMN reason_block TEXT')
        base_url = await get_setting(conn, 'remnawave_base_url') or ''
        token = await get_setting(conn, 'remnawave_api_token') or ''
        has_notified = 'notified_expiring' in columns or 'notified_expired' in columns
        has_active = 'is_active' in columns
        await conn.commit()
    except Exception as e:
        logging.error(f'[client_block] block identifier={identifier!r}: {e}')
        return {'ok': False, 'error': str(e)}, 500
    finally:
        await conn.close()

    remnawave_disabled = False
    remnawave_error = None
    rw_id = await resolve_panel_user_id(user, base_url=base_url, token=token)
    if rw_id is not None:
        remnawave_disabled, remnawave_error = await set_panel_user_enabled(
            rw_id, enabled=False, base_url=base_url, token=token,
        )
        if remnawave_disabled:
            remnawave_error = None

    conn = await _get_rw_connection()
    if not conn:
        return {'ok': False, 'error': 'database not available'}, 503
    try:
        await conn.execute(
            'UPDATE users SET is_blocked = 1, reason_block = ? WHERE telegram_id = ?',
            (reason, telegram_id),
        )
        sets = []
        if has_notified and 'notified_expiring' in columns:
            sets.append('notified_expiring = 0')
        if has_notified and 'notified_expired' in columns:
            sets.append('notified_expired = 0')
        if has_active:
            sets.append('is_active = 0')
        if sets:
            await conn.execute(
                f"UPDATE users SET {', '.join(sets)} WHERE telegram_id = ?",
                (telegram_id,),
            )
        await conn.commit()
    except Exception as e:
        logging.error(f'[client_block] block save identifier={identifier!r}: {e}')
        return {'ok': False, 'error': str(e)}, 500
    finally:
        await conn.close()

    return {
        'ok': True,
        'action': 'blocked',
        **_lookup_payload(lookup_by, lookup_value, telegram_id),
        'reason_block': reason,
        'remnawave_disabled': remnawave_disabled,
        'remnawave_error': remnawave_error,
    }, 200


async def unblock_client(identifier: str) -> tuple[dict, int]:
    try:
        lookup_by, lookup_value = parse_client_lookup(identifier)
    except ValueError:
        return {'ok': False, 'error': 'invalid identifier'}, 400

    conn = await _get_rw_connection()
    if not conn:
        return {'ok': False, 'error': 'database not available'}, 503

    try:
        user = await _fetch_user_row(conn, lookup_by=lookup_by, lookup_value=lookup_value)
        if not user:
            return {'ok': False, 'error': 'client not found'}, 404
        telegram_id = int(user['telegram_id'])
        if not bool(user.get('is_blocked') or 0):
            return {'ok': False, 'error': 'user_not_blocked'}, 400

        columns = await _columns(conn)
        columns = await _ensure_column(conn, columns, 'reason_block', 'ALTER TABLE users ADD COLUMN reason_block TEXT')
        await conn.execute(
            'UPDATE users SET is_blocked = 0, reason_block = NULL WHERE telegram_id = ?',
            (telegram_id,),
        )
        await conn.commit()
        base_url = await get_setting(conn, 'remnawave_base_url') or ''
        token = await get_setting(conn, 'remnawave_api_token') or ''
    except Exception as e:
        logging.error(f'[client_block] unblock identifier={identifier!r}: {e}')
        return {'ok': False, 'error': str(e)}, 500
    finally:
        await conn.close()

    end = _parse_end(user.get('REDACTED_CONFIG_VALUE_end_date'))
    subscription_active = bool(end and end > datetime.now(timezone.utc))
    restored = False
    restore_error = None
    if user.get('xui_client_uuid') and user.get('REDACTED_CONFIG_VALUE_end_date'):
        if end is None:
            restore_error = 'Ошибка восстановления: некорректная дата окончания'
        elif not subscription_active:
            restore_error = 'Подписка истекла, восстановление невозможно'

    remnawave_enabled = False
    remnawave_error = None
    rw_id = await resolve_panel_user_id(user, base_url=base_url, token=token)
    if rw_id is not None:
        remnawave_enabled, remnawave_error = await set_panel_user_enabled(
            rw_id, enabled=True, base_url=base_url, token=token,
        )
        if remnawave_enabled:
            remnawave_error = None
            if subscription_active:
                restored = True
    elif subscription_active:
        restore_error = 'Не удалось восстановить через Remnawave'

    return {
        'ok': True,
        'action': 'unblocked',
        **_lookup_payload(lookup_by, lookup_value, telegram_id),
        'restored': restored,
        'restore_error': restore_error,
        'remnawave_enabled': remnawave_enabled,
        'remnawave_error': remnawave_error,
    }, 200
