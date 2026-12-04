"""Выборка устройств REDACTED_CONFIG_VALUE_access для /devices и /api/devices."""

from __future__ import annotations

import logging
import re

import aiosqlite

try:
    from devices.database import classify_subscription_user_agent, get_db_connection
    DEVICES_MODULE_AVAILABLE = True
except ImportError:
    DEVICES_MODULE_AVAILABLE = False

try:
    from xuiweb.device_names import prettify_device_model
except ImportError:
    from device_names import prettify_device_model  # type: ignore[no-redef]

DEVICES_AMOUNT_MAX_UUIDS = 15
_UUID_SPLIT_RE = re.compile(r'[,\s]+')

_HWID_ONLY_SQL = """
                  AND hwid IS NOT NULL
                  AND hwid != ''
                  AND hwid != '-'
"""


def format_device_rows(rows, *, classify_app: bool = True) -> list:
    """REDACTED_CONFIG_VALUE_access → список dict для JSON-ответа."""
    devices = []
    for row in rows:
        dev = dict(row)
        hwid_raw = (dev.get('hwid') or '').strip()
        if hwid_raw == '-':
            hwid_raw = ''
        dev['hwid'] = hwid_raw
        dev['model_raw'] = dev.get('model')
        dev['model'] = prettify_device_model(
            dev.get('model'),
            os=dev.get('os'),
        )
        dev['custom_name'] = dev.get('custom_name') or ''
        if classify_app:
            dev['app'] = classify_subscription_user_agent(dev.get('user_agent') or '')
        devices.append(dev)
    return devices


def parse_devices_amount_uuids(raw: str) -> list[str]:
    """До 15 uuid через запятую и/или пробел."""
    parts = [p.strip() for p in _UUID_SPLIT_RE.split((raw or '').strip()) if p.strip()]
    if not parts:
        raise ValueError('empty')
    if len(parts) > DEVICES_AMOUNT_MAX_UUIDS:
        raise ValueError('too_many')

    seen: set[str] = set()
    uuids: list[str] = []
    for part in parts:
        key = part.lower()
        if key in seen:
            continue
        seen.add(key)
        uuids.append(part)
    return uuids


def _subscription_uuids(user: dict) -> list[str]:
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


async def _users_by_telegram_ids(ids: list[int]) -> tuple[dict[int, dict] | None, str | None]:
    """None в первом поле — база бота недоступна."""
    from .client_info_fetch import _get_ro_connection

    conn = await _get_ro_connection()
    if not conn:
        return None, 'database not available'
    try:
        conn.row_factory = aiosqlite.Row
        placeholders = ','.join('?' * len(ids))
        async with conn.execute(
            f"""
            SELECT telegram_id, xui_client_uuid, remnawave_short_uuid,
                   created_at, REDACTED_CONFIG_VALUE_end_date,
                   COALESCE(total_bytes, 0) AS total_bytes,
                   COALESCE(total_total_bytes, 0) AS total_total_bytes
            FROM users
            WHERE telegram_id IN ({placeholders})
            """,
            ids,
        ) as cur:
            rows = await cur.fetchall()
        return {int(row['telegram_id']): dict(row) for row in rows}, None
    finally:
        await conn.close()


async def resolve_device_tokens(tokens: list[str]) -> tuple[list[dict] | None, dict | None, int]:
    """Каждый токен — UUID подписки или Telegram ID.

    Возвращает (targets, error_body, status). targets — None при ошибке всего запроса.
    """
    from .client_info_fetch import parse_client_lookup

    planned: list[dict] = []
    telegram_ids: list[int] = []
    for token in tokens:
        try:
            lookup_by, lookup_value = parse_client_lookup(token)
        except ValueError:
            return None, {'error': 'invalid uuids'}, 400
        item = {
            'token': token,
            'lookup_by': lookup_by,
            'lookup_value': lookup_value,
            'uuids': [] if lookup_by == 'telegram_id' else [token],
            'telegram_id': int(lookup_value) if lookup_by == 'telegram_id' else None,
            'user': None,
            'error': None,
        }
        planned.append(item)
        if lookup_by == 'telegram_id':
            telegram_ids.append(int(lookup_value))

    users: dict[int, dict] = {}
    if telegram_ids:
        loaded, err = await _users_by_telegram_ids(telegram_ids)
        if loaded is None:
            return None, {'error': err or 'database not available'}, 503
        users = loaded

    for item in planned:
        if item['lookup_by'] != 'telegram_id':
            continue
        user = users.get(item['telegram_id'])
        if not user:
            item['error'] = 'client not found'
            continue
        item['user'] = user
        item['uuids'] = _subscription_uuids(user)
        if not item['uuids']:
            item['error'] = 'REDACTED_CONFIG_VALUE uuid not found'
    return planned, None, 200


def _lookup_payload(item: dict) -> dict:
    return {'by': item['lookup_by'], 'value': item['lookup_value']}


async def _select_access_rows(uuids: list[str], *, hwid_only: bool) -> list:
    if not uuids:
        return []
    hwid_filter = _HWID_ONLY_SQL if hwid_only else ''
    lowers = [u.lower() for u in uuids]
    placeholders = ','.join('?' * len(lowers))
    async with get_db_connection(read_only=True) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"""
            SELECT uuid, hwid, os, os_version, model, user_agent,
                   ip_address, access_time, access_count, created_at, custom_name
            FROM REDACTED_CONFIG_VALUE_access
            WHERE LOWER(uuid) IN ({placeholders})
            {hwid_filter}
            ORDER BY datetime(created_at) ASC, access_time ASC
            """,
            lowers,
        )
        return await cursor.fetchall()


def _client_from_user(user: dict, device_uuid: str | None = None) -> dict:
    xui = str(user.get('xui_client_uuid') or '').strip() or (device_uuid or '')
    return {
        'telegram_id': int(user['telegram_id']),
        'xui_client_uuid': xui,
        'created_at': user.get('created_at'),
        'REDACTED_CONFIG_VALUE_end_date': user.get('REDACTED_CONFIG_VALUE_end_date'),
        'traffic_total_bytes': int(user.get('total_total_bytes') or 0),
        'traffic_today_bytes': int(user.get('total_bytes') or 0),
    }


async def fetch_clients_by_hwid(hwid: str) -> tuple[dict, int]:
    """Клиенты бота, у которых в REDACTED_CONFIG_VALUE_access есть этот HWID."""
    key = (hwid or '').strip()
    if not key or key == '-' or len(key) > 128:
        return {'ok': False, 'error': 'invalid hwid'}, 400
    if not DEVICES_MODULE_AVAILABLE:
        return {'ok': False, 'error': 'devices module not available'}, 503

    try:
        async with get_db_connection(read_only=True) as db:
            cursor = await db.execute(
                """
                SELECT DISTINCT uuid
                FROM REDACTED_CONFIG_VALUE_access
                WHERE hwid = ?
                """,
                (key,),
            )
            uuid_rows = await cursor.fetchall()
    except Exception as e:
        logging.error(f"[devices] Ошибка поиска HWID {key!r}: {e}")
        return {'ok': False, 'error': str(e)}, 500

    device_uuids = []
    seen: set[str] = set()
    for row in uuid_rows:
        raw = str(row[0] or '').strip()
        if not raw:
            continue
        low = raw.lower()
        if low in seen:
            continue
        seen.add(low)
        device_uuids.append(raw)

    if not device_uuids:
        return {'ok': True, 'hwid': key, 'count': 0, 'clients': []}, 200

    from .client_info_fetch import _get_ro_connection

    conn = await _get_ro_connection()
    if not conn:
        return {'ok': False, 'error': 'database not available'}, 503
    try:
        conn.row_factory = aiosqlite.Row
        placeholders = ','.join('?' * len(device_uuids))
        lowers = [u.lower() for u in device_uuids]
        async with conn.execute(
            f"""
            SELECT telegram_id, xui_client_uuid, remnawave_short_uuid,
                   created_at, REDACTED_CONFIG_VALUE_end_date,
                   COALESCE(total_bytes, 0) AS total_bytes,
                   COALESCE(total_total_bytes, 0) AS total_total_bytes
            FROM users
            WHERE LOWER(COALESCE(xui_client_uuid, '')) IN ({placeholders})
               OR LOWER(COALESCE(remnawave_short_uuid, '')) IN ({placeholders})
            """,
            (*lowers, *lowers),
        ) as cur:
            user_rows = await cur.fetchall()
    except Exception as e:
        logging.error(f"[devices] Ошибка карточек по HWID {key!r}: {e}")
        return {'ok': False, 'error': str(e)}, 500
    finally:
        await conn.close()

    matched: set[str] = set()
    clients: list[dict] = []
    seen_tg: set[int] = set()
    for row in user_rows:
        user = dict(row)
        tg = int(user['telegram_id'])
        if tg in seen_tg:
            continue
        seen_tg.add(tg)
        for uid in _subscription_uuids(user):
            matched.add(uid.lower())
        for raw in device_uuids:
            if raw.lower() in {str(user.get('xui_client_uuid') or '').strip().lower(),
                               str(user.get('remnawave_short_uuid') or '').strip().lower()}:
                matched.add(raw.lower())
        clients.append(_client_from_user(user))

    for raw in device_uuids:
        if raw.lower() in matched:
            continue
        clients.append({
            'telegram_id': None,
            'xui_client_uuid': raw,
            'created_at': None,
            'REDACTED_CONFIG_VALUE_end_date': None,
            'traffic_total_bytes': 0,
            'traffic_today_bytes': 0,
        })

    clients.sort(key=lambda item: (item['telegram_id'] is None, item['telegram_id'] or 0))
    return {'ok': True, 'hwid': key, 'count': len(clients), 'clients': clients}, 200


async def fetch_devices_amount_payload(uuids_raw: str) -> tuple[dict, int]:
    """
    Количество записей REDACTED_CONFIG_VALUE_access с HWID для каждого uuid.
    Возвращает (тело JSON, HTTP-код).
    """
    try:
        uuids = parse_devices_amount_uuids(uuids_raw)
    except ValueError as exc:
        if str(exc) == 'too_many':
            return {
                'error': f'max {DEVICES_AMOUNT_MAX_UUIDS} uuids allowed',
            }, 400
        return {'error': 'invalid uuids'}, 400

    if not DEVICES_MODULE_AVAILABLE:
        return {'error': 'devices module not available'}, 503

    try:
        async with get_db_connection(read_only=True) as db:
            placeholders = ','.join('?' * len(uuids))
            cursor = await db.execute(
                f"""
                SELECT uuid, COUNT(*) AS cnt
                FROM REDACTED_CONFIG_VALUE_access
                WHERE uuid IN ({placeholders})
                {_HWID_ONLY_SQL}
                GROUP BY uuid
                """,
                uuids,
            )
            rows = await cursor.fetchall()

        counts_map = {str(row[0]): int(row[1] or 0) for row in rows}
        items = [{'uuid': uuid, 'count': counts_map.get(uuid, 0)} for uuid in uuids]

        return {
            'counts': items,
            'total': sum(item['count'] for item in items),
        }, 200
    except Exception as e:
        logging.error(f"[devices] Ошибка подсчёта устройств для uuids={uuids_raw!r}: {e}")
        return {'error': str(e)}, 500


def _bucket_rows(targets: list[dict], rows) -> dict[int, list]:
    by_uuid: dict[str, list] = {}
    for row in rows:
        raw_uuid = str(row['uuid'] or '').strip().lower()
        if not raw_uuid:
            continue
        by_uuid.setdefault(raw_uuid, []).append(row)
    grouped: dict[int, list] = {}
    for idx, item in enumerate(targets):
        bag: list = []
        seen_ids: set[int] = set()
        for uid in item['uuids']:
            for row in by_uuid.get(uid.lower(), []):
                marker = id(row)
                if marker in seen_ids:
                    continue
                seen_ids.add(marker)
                bag.append(row)
        grouped[idx] = bag
    return grouped


def _item_uuid(item: dict) -> str | None:
    if item['uuids']:
        user = item.get('user') or {}
        primary = str(user.get('xui_client_uuid') or '').strip()
        return primary or item['uuids'][0]
    if item['lookup_by'] == 'uuid':
        return item['token']
    return None


async def fetch_devices_preview_payload(uuids_raw: str) -> tuple[dict, int]:
    """Пакет устройств (до 15 uuid или Telegram ID) в том же формате, что GET /devices/{uuid}."""
    try:
        tokens = parse_devices_amount_uuids(uuids_raw)
    except ValueError as exc:
        if str(exc) == 'too_many':
            return {
                'error': f'max {DEVICES_AMOUNT_MAX_UUIDS} uuids allowed',
            }, 400
        return {'error': 'invalid uuids'}, 400

    if not DEVICES_MODULE_AVAILABLE:
        return {'error': 'devices module not available'}, 503

    targets, err, status = await resolve_device_tokens(tokens)
    if err:
        return err, status

    try:
        wanted = [uid for item in targets for uid in item['uuids']]
        rows = await _select_access_rows(wanted, hwid_only=True)
        grouped = _bucket_rows(targets, rows)
        items = []
        for idx, item in enumerate(targets):
            devices = format_device_rows(grouped.get(idx) or [])
            payload = {
                'lookup': _lookup_payload(item),
                'uuid': _item_uuid(item),
                'count': len(devices),
                'devices': devices,
            }
            if item['telegram_id'] is not None:
                payload['telegram_id'] = item['telegram_id']
            if item['error']:
                payload['error'] = item['error']
            items.append(payload)
        return {'items': items, 'total': sum(i['count'] for i in items)}, 200
    except Exception as e:
        logging.error(f"[devices] Ошибка preview устройств для uuids={uuids_raw!r}: {e}")
        return {'error': str(e)}, 500


async def fetch_devices_payload(uuid: str, *, hwid_only: bool) -> tuple[dict, int]:
    """
    Возвращает (тело JSON, HTTP-код).
    hwid_only=True — только записи с непустым HWID (как GET /devices/{uuid}).
    uuid — UUID подписки или Telegram ID.
    """
    if not DEVICES_MODULE_AVAILABLE:
        return {"error": "devices module not available"}, 503

    token = (uuid or '').strip()
    if not token:
        return {'error': 'invalid uuids'}, 400

    targets, err, status = await resolve_device_tokens([token])
    if err:
        return err, status
    item = targets[0]
    if item['error']:
        return {
            'ok': False,
            'error': item['error'],
            'lookup': _lookup_payload(item),
        }, 404

    try:
        rows = await _select_access_rows(item['uuids'], hwid_only=hwid_only)
        devices = format_device_rows(rows)
        payload = {
            'lookup': _lookup_payload(item),
            'uuid': _item_uuid(item),
            'count': len(devices),
            'devices': devices,
        }
        if item['telegram_id'] is not None:
            payload['telegram_id'] = item['telegram_id']
        return payload, 200
    except Exception as e:
        logging.error(f"[devices] Ошибка запроса устройств для {uuid}: {e}")
        return {"error": str(e)}, 500


def device_is_app_connection(dev: dict) -> bool:
    """Запись REDACTED_CONFIG_VALUE_access — обращение из VPN-приложения (не браузер)."""
    hwid = (dev.get('hwid') or '').strip()
    if hwid and hwid != '-':
        return True

    app = (dev.get('app') or '').strip()
    if app and app != 'Браузер':
        return True

    ua = (dev.get('user_agent') or '').strip()
    if ua:
        try:
            from devices.database import _is_vpn_client_user_agent
            return _is_vpn_client_user_agent(ua)
        except Exception:
            pass
    return False


def summarize_devices(devices: list[dict]) -> dict:
    """Краткая сводка по списку устройств."""
    count_hwid = sum(
        1 for d in devices
        if (d.get('hwid') or '').strip() and (d.get('hwid') or '').strip() != '-'
    )
    has_app = any(device_is_app_connection(d) for d in devices)

    latest_access = None
    if devices:
        latest = max(
            devices,
            key=lambda d: (d.get('access_time') or d.get('created_at') or ''),
        )
        latest_access = {
            'at': latest.get('access_time') or latest.get('created_at') or '',
            'ip_address': latest.get('ip_address') or '',
            'hwid': latest.get('hwid') or '',
            'os': latest.get('os') or '',
            'model': latest.get('model') or '',
            'app': latest.get('app') or '',
            'user_agent': latest.get('user_agent') or '',
        }

    return {
        'count_with_hwid': count_hwid,
        'count_all': len(devices),
        'has_app_connection': has_app,
        'latest_access': latest_access,
    }
