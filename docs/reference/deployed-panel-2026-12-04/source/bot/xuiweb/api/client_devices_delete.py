"""Удаление устройств клиента для POST /api/client/deletedevices/{id}.

Удаляет из devices.db и, если Remnawave доступна, снимает те же HWID в панели.
Не импортирует remnawave_manager / db_helpers / web_admin / src.
"""

from __future__ import annotations

import logging
import os
import re
from typing import Any

import aiosqlite

from .client_info_fetch import _fetch_user_row, parse_client_lookup
from .config import PROJECT_ROOT
from .remnawave_panel import delete_panel_hwid, get_setting, resolve_panel_user_id

_HWID_SPLIT_RE = re.compile(r'[,\s]+')
_HWID_MIN_LEN = 4
_HWID_MAX_LEN = 128
_HWIDS_MAX = 50


def _bot_db_path() -> str:
    return str(PROJECT_ROOT / 'vpn_bot.db')


def _devices_db_path() -> str:
    return str(PROJECT_ROOT / 'devices' / 'devices.db')


async def _get_bot_ro_connection():
    db_path = _bot_db_path()
    if not os.path.exists(db_path):
        return None
    conn = await aiosqlite.connect(f'file:{db_path}?mode=ro', uri=True, timeout=30)
    await conn.execute('PRAGMA busy_timeout=30000;')
    return conn


async def _get_devices_rw_connection():
    db_path = _devices_db_path()
    if not os.path.exists(db_path):
        return None
    conn = await aiosqlite.connect(db_path, timeout=30)
    await conn.execute('PRAGMA busy_timeout=30000;')
    await conn.execute('PRAGMA journal_mode=WAL;')
    await conn.execute('PRAGMA synchronous=NORMAL;')
    return conn


def parse_hwids(body: Any, query_hwids: Any) -> list[str]:
    raw: list[Any] = []
    if isinstance(body, dict):
        hwids_val = body.get('hwids')
        if isinstance(hwids_val, list):
            raw.extend(hwids_val)
        elif isinstance(hwids_val, str):
            raw.extend(_HWID_SPLIT_RE.split(hwids_val))
        hwid_val = body.get('hwid')
        if isinstance(hwid_val, list):
            raw.extend(hwid_val)
        elif hwid_val:
            raw.append(hwid_val)
    if isinstance(query_hwids, str):
        raw.extend(_HWID_SPLIT_RE.split(query_hwids))
    elif isinstance(query_hwids, (list, tuple)):
        raw.extend(query_hwids)

    seen: set[str] = set()
    hwids: list[str] = []
    for item in raw:
        hwid = str(item or '').strip()
        if not hwid or hwid == '-':
            continue
        if hwid in seen:
            continue
        if len(hwid) < _HWID_MIN_LEN or len(hwid) > _HWID_MAX_LEN:
            raise ValueError('invalid hwid')
        seen.add(hwid)
        hwids.append(hwid)

    if not hwids:
        raise ValueError('hwids required')
    if len(hwids) > _HWIDS_MAX:
        raise ValueError(f'max {_HWIDS_MAX} hwids allowed')
    return hwids


def _sub_uuids(user: dict[str, Any]) -> list[str]:
    uuids: list[str] = []
    seen: set[str] = set()
    for key in ('xui_client_uuid', 'remnawave_short_uuid'):
        val = str(user.get(key) or '').strip()
        if not val:
            continue
        low = val.lower()
        if low in seen:
            continue
        seen.add(low)
        uuids.append(val)
    return uuids


async def delete_client_devices(
    identifier: str,
    *,
    body: Any = None,
    query_hwids: Any = None,
) -> tuple[dict, int]:
    """Возвращает (тело JSON, HTTP-код)."""
    try:
        lookup_by, lookup_value = parse_client_lookup(identifier)
    except ValueError:
        return {'ok': False, 'error': 'invalid identifier'}, 400

    try:
        hwids = parse_hwids(body, query_hwids)
    except ValueError as e:
        return {'ok': False, 'error': str(e)}, 400

    bot_conn = await _get_bot_ro_connection()
    if not bot_conn:
        return {'ok': False, 'error': 'database not available'}, 503

    try:
        user_raw = await _fetch_user_row(
            bot_conn, lookup_by=lookup_by, lookup_value=lookup_value,
        )
        if not user_raw:
            return {'ok': False, 'error': 'client not found'}, 404
        telegram_id = int(user_raw['telegram_id'])
        sub_uuids = _sub_uuids(user_raw)
        base_url = await get_setting(bot_conn, 'remnawave_base_url') or ''
        token = await get_setting(bot_conn, 'remnawave_api_token') or ''
    except Exception as e:
        logging.error(f'[client_devices] lookup identifier={identifier!r}: {e}')
        return {'ok': False, 'error': str(e)}, 500
    finally:
        await bot_conn.close()

    if not sub_uuids:
        return {'ok': False, 'error': 'REDACTED_CONFIG_VALUE uuid not found'}, 404

    devices_conn = await _get_devices_rw_connection()
    if not devices_conn:
        return {'ok': False, 'error': 'devices database not available'}, 503

    try:
        uuid_ph = ','.join('?' * len(sub_uuids))
        hwid_ph = ','.join('?' * len(hwids))
        uuid_params = [u.lower() for u in sub_uuids]
        select_sql = (
            f'SELECT hwid FROM REDACTED_CONFIG_VALUE_access '
            f'WHERE LOWER(uuid) IN ({uuid_ph}) AND hwid IN ({hwid_ph})'
        )
        async with devices_conn.execute(select_sql, (*uuid_params, *hwids)) as cur:
            found_rows = await cur.fetchall()
        found = {str(row[0]) for row in found_rows}

        deleted = [h for h in hwids if h in found]
        not_found = [h for h in hwids if h not in found]

        if deleted:
            del_ph = ','.join('?' * len(deleted))
            await devices_conn.execute(
                f'DELETE FROM REDACTED_CONFIG_VALUE_access '
                f'WHERE LOWER(uuid) IN ({uuid_ph}) AND hwid IN ({del_ph})',
                (*uuid_params, *deleted),
            )
            await devices_conn.commit()
            logging.info(
                f'[client_devices] удалено {len(deleted)} HWID '
                f'telegram_id={telegram_id} uuids={sub_uuids}'
            )

        remnawave_deleted: list[str] = []
        remnawave_failed: list[str] = []
        remnawave_error = None
        if deleted and base_url and token:
            user_id = await resolve_panel_user_id(
                user_raw, base_url=base_url, token=token,
            )
            if not user_id:
                remnawave_failed = list(deleted)
                remnawave_error = 'remnawave user not found'
            else:
                for hwid in deleted:
                    ok, err = await delete_panel_hwid(
                        user_id, hwid, base_url=base_url, token=token,
                    )
                    if ok:
                        remnawave_deleted.append(hwid)
                    else:
                        remnawave_failed.append(hwid)
                        remnawave_error = err or 'remnawave request failed'
                if remnawave_deleted:
                    logging.info(
                        f'[client_devices] Remnawave снято HWID: {len(remnawave_deleted)} '
                        f'userId={user_id}'
                    )

        return {
            'ok': True,
            'lookup': {'by': lookup_by, 'value': lookup_value},
            'telegram_id': telegram_id,
            'uuid': sub_uuids[0],
            'count': len(deleted),
            'deleted': deleted,
            'not_found': not_found,
            'remnawave_deleted': remnawave_deleted,
            'remnawave_failed': remnawave_failed,
            'remnawave_error': remnawave_error,
        }, 200
    except Exception as e:
        logging.error(f'[client_devices] delete identifier={identifier!r}: {e}')
        return {'ok': False, 'error': str(e)}, 500
    finally:
        await devices_conn.close()
