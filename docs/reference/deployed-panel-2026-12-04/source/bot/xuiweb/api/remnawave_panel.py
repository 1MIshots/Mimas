"""Remnawave admin API для защищённого xuiweb/api.

Не импортирует remnawave_manager / db_helpers / web_admin / src.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime
from typing import Any
from uuid import UUID

import httpx

try:
    from remnawave import RemnawaveSDK
    _SDK_AVAILABLE = True
except ImportError:
    RemnawaveSDK = None  # type: ignore[misc, assignment]
    _SDK_AVAILABLE = False

_sdk_cache: dict[str, Any] = {'sdk': None, 'base_url': None, 'token': None}


def api_base(base_url: str) -> str:
    url = (base_url or '').rstrip('/')
    if not url.endswith('/api'):
        url += '/api'
    return url


def http_headers(token: str) -> dict[str, str]:
    return {
        'Authorization': f'Bearer {token}',
        'X-Forwarded-Proto': 'https',
        'X-Forwarded-For': 'REDACTED_CONFIG_VALUE',
    }


def unwrap_response(payload: Any) -> Any:
    if isinstance(payload, dict) and isinstance(payload.get('response'), (dict, list)):
        return payload['response']
    return payload


async def get_setting(conn, key: str) -> str | None:
    if key == 'remnawave_api_token':
        env_val = (os.getenv('REDACTED_CONFIG_VALUE') or '').strip()
        if env_val:
            return env_val
    async with conn.execute('SELECT value FROM settings WHERE key = ?', (key,)) as cur:
        row = await cur.fetchone()
    if not row or row[0] is None:
        return None
    val = str(row[0]).strip()
    return val or None


def local_rw_ref(user: dict[str, Any]) -> tuple[int | None, str | None]:
    rw_id = user.get('remnawave_user_id')
    numeric_id = None
    if rw_id is not None and str(rw_id).strip() != '':
        try:
            numeric_id = int(rw_id)
        except (TypeError, ValueError):
            numeric_id = None
    short = str(user.get('remnawave_short_uuid') or '').strip() or None
    return numeric_id, short


async def get_sdk(base_url: str, token: str):
    if not _SDK_AVAILABLE:
        return None
    if (
        _sdk_cache['sdk'] is not None
        and _sdk_cache['base_url'] == base_url
        and _sdk_cache['token'] == token
    ):
        return _sdk_cache['sdk']
    try:
        sdk = RemnawaveSDK(base_url=base_url, token=token, ssl_ignore=True)
    except Exception as e:
        logging.error(f'[rw-panel] SDK init failed: {e}')
        return None
    _sdk_cache.update({'sdk': sdk, 'base_url': base_url, 'token': token})
    return sdk


def reset_sdk() -> None:
    _sdk_cache.update({'sdk': None, 'base_url': None, 'token': None})


def _pick(obj: Any, *names: str) -> Any:
    if obj is None:
        return None
    if isinstance(obj, dict):
        for name in names:
            if name in obj and obj[name] is not None:
                return obj[name]
        return None
    for name in names:
        val = getattr(obj, name, None)
        if val is not None:
            return val
    return None


def _as_int(value: Any) -> int:
    if value is None or value == '':
        return 0
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def _as_str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, UUID):
        return str(value)
    text = str(value).strip()
    return text or None


def _as_iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _squad_entry(raw: Any) -> dict[str, str] | None:
    if raw is None:
        return None
    if isinstance(raw, (str, UUID)):
        uid = _as_str(raw)
        return {'uuid': uid} if uid else None
    uid = _as_str(_pick(
        raw, 'uuid', 'internalSquadUuid', 'internal_squad_uuid', 'id',
    ))
    if not uid:
        return None
    name = _as_str(_pick(raw, 'name'))
    entry: dict[str, str] = {'uuid': uid}
    if name:
        entry['name'] = name
    return entry


def snapshot_panel_user(raw: Any) -> dict[str, Any] | None:
    """Трафик и internal squads из UserResponseDto / JSON панели."""
    user = unwrap_response(raw)
    if not user:
        return None

    user_id = _as_int(_pick(user, 'id'))
    ut = _pick(user, 'user_traffic', 'userTraffic') or {}
    squads_raw = _pick(user, 'active_internal_squads', 'activeInternalSquads') or []

    squads: list[dict[str, str]] = []
    for item in squads_raw:
        entry = _squad_entry(item)
        if entry:
            squads.append(entry)

    return {
        'ok': True,
        'user_id': user_id or None,
        'traffic': {
            'used_bytes': _as_int(_pick(ut, 'used_traffic_bytes', 'usedTrafficBytes')),
            'lifetime_used_bytes': _as_int(_pick(
                ut, 'lifetime_used_traffic_bytes', 'lifetimeUsedTrafficBytes',
            )),
            'limit_bytes': _as_int(_pick(
                user, 'traffic_limit_bytes', 'trafficLimitBytes',
            )),
            'online_at': _as_iso(_pick(ut, 'online_at', 'onlineAt')),
        },
        'internal_squads': squads,
        'internal_squad_uuids': [s['uuid'] for s in squads],
    }


async def _fetch_user_http(
    base_url: str,
    token: str,
    *,
    numeric_id: int | None,
    short_uuid: str | None,
) -> Any:
    api = api_base(base_url)
    headers = http_headers(token)
    if numeric_id is not None:
        path = f'{api}/users/{numeric_id}'
    elif short_uuid:
        path = f'{api}/users/by-short-uuid/{short_uuid}'
    else:
        return None
    async with httpx.AsyncClient(timeout=15.0, verify=False) as client:
        resp = await client.get(path, headers=headers)
    if resp.status_code != 200:
        logging.warning(f'[rw-panel] GET {path} status={resp.status_code}')
        return None
    try:
        return unwrap_response(resp.json())
    except Exception:
        return None


async def fetch_panel_user(
    *,
    numeric_id: int | None,
    short_uuid: str | None,
    base_url: str,
    token: str,
) -> dict[str, Any]:
    """GET пользователя панели. Ошибка не бросается наружу."""
    if not base_url or not token:
        return {'ok': False, 'error': 'remnawave is not configured'}
    if numeric_id is None and not short_uuid:
        return {'ok': False, 'error': 'no remnawave_user_id / remnawave_short_uuid'}

    sdk = await get_sdk(base_url, token)
    if sdk is not None:
        try:
            if numeric_id is not None:
                raw = await sdk.users.get_user_by_id(numeric_id)
            else:
                raw = await sdk.users.get_user_by_short_uuid(short_uuid)
            snap = snapshot_panel_user(raw)
            if snap:
                return snap
        except Exception as e:
            logging.warning(f'[rw-panel] SDK GET failed, HTTP fallback: {e}')
            reset_sdk()

    try:
        raw = await _fetch_user_http(
            base_url, token, numeric_id=numeric_id, short_uuid=short_uuid,
        )
        snap = snapshot_panel_user(raw)
        if snap:
            return snap
        return {'ok': False, 'error': 'remnawave user not found'}
    except Exception as e:
        logging.error(f'[rw-panel] HTTP GET error: {e}')
        return {'ok': False, 'error': str(e)}


def _user_numeric_id(raw: Any) -> int | None:
    user = unwrap_response(raw)
    if isinstance(user, dict) and isinstance(user.get('users'), list):
        user = user['users'][0] if user['users'] else None
    n = _as_int(_pick(user, 'id', 'user_id', 'userId'))
    return n or None


async def _post_user_action(base_url: str, token: str, user_id: int, action: str) -> None:
    api = api_base(base_url)
    path = f'{api}/users/{user_id}/actions/{action}'
    async with httpx.AsyncClient(timeout=20.0, verify=False) as client:
        resp = await client.post(path, headers=http_headers(token))
    if resp.status_code not in (200, 201, 204):
        detail = ''
        try:
            body = resp.json()
            if isinstance(body, dict):
                detail = str(body.get('message') or body.get('error') or '')[:200]
        except Exception:
            detail = (resp.text or '')[:200]
        raise RuntimeError(detail or f'HTTP {resp.status_code}')


async def resolve_panel_user_id(
    user: dict[str, Any],
    *,
    base_url: str,
    token: str,
) -> int | None:
    """Numeric id панели: локальный id, short uuid, username, telegram id."""
    numeric, short = local_rw_ref(user)
    if numeric is not None:
        return numeric
    if not base_url or not token:
        return None

    sdk = await get_sdk(base_url, token)
    if sdk is not None:
        try:
            if short:
                return _user_numeric_id(await sdk.users.get_user_by_short_uuid(short))
            username = str(user.get('remnawave_username') or '').strip()
            if username:
                return _user_numeric_id(await sdk.users.get_user_by_username(username))
            tg = user.get('telegram_id')
            if tg is not None:
                resp = await sdk.users.get_users_stream(size=5, telegram_id=str(int(tg)))
                users = getattr(resp, 'users', None) or []
                if users:
                    return _user_numeric_id(users[0])
        except Exception as e:
            logging.warning(f'[rw-panel] resolve user id failed: {e}')
            reset_sdk()

    try:
        if short:
            raw = await _fetch_user_http(
                base_url, token, numeric_id=None, short_uuid=short,
            )
            found = _user_numeric_id(raw)
            if found:
                return found
        username = str(user.get('remnawave_username') or '').strip()
        if username:
            api = api_base(base_url)
            async with httpx.AsyncClient(timeout=15.0, verify=False) as client:
                resp = await client.get(
                    f'{api}/users/by-username/{username}',
                    headers=http_headers(token),
                )
            if resp.status_code == 200:
                return _user_numeric_id(resp.json())
    except Exception as e:
        logging.warning(f'[rw-panel] HTTP resolve user id failed: {e}')
    return None


async def set_panel_user_enabled(
    user_id: int,
    *,
    enabled: bool,
    base_url: str,
    token: str,
) -> tuple[bool, str | None]:
    """disable/enable как кнопка в модалке клиента. (ok, error)."""
    if not base_url or not token or not user_id:
        return False, None
    action = 'enable' if enabled else 'disable'
    sdk = await get_sdk(base_url, token)
    if sdk is not None:
        try:
            if enabled:
                await sdk.users.enable_user(int(user_id))
            else:
                await sdk.users.disable_user(int(user_id))
            return True, None
        except Exception as e:
            logging.warning(f'[rw-panel] SDK {action} failed, HTTP fallback: {e}')
            reset_sdk()
    try:
        await _post_user_action(base_url, token, int(user_id), action)
        return True, None
    except Exception as e:
        return False, str(e)


def _http_error_text(resp) -> str:
    detail = ''
    try:
        body = resp.json()
        if isinstance(body, dict):
            detail = str(body.get('message') or body.get('error') or '')[:200]
    except Exception:
        detail = (resp.text or '')[:200]
    return detail or f'HTTP {resp.status_code}'


async def delete_panel_hwid(
    user_id: int,
    hwid: str,
    *,
    base_url: str,
    token: str,
) -> tuple[bool, str | None]:
    """Снимает один HWID в Remnawave. (ok, error). Панель недоступна — (False, None)."""
    hwid = (hwid or '').strip()
    if not base_url or not token or not user_id or not hwid:
        return False, None
    sdk = await get_sdk(base_url, token)
    if sdk is not None:
        try:
            from remnawave.models import HWIDDeleteRequest
            await sdk.hwid.delete_hwid_to_user(
                HWIDDeleteRequest(user_id=int(user_id), hwid=hwid),
            )
            return True, None
        except Exception as e:
            logging.warning(f'[rw-panel] SDK delete hwid failed, HTTP fallback: {e}')
            reset_sdk()
    try:
        api = api_base(base_url)
        async with httpx.AsyncClient(timeout=20.0, verify=False) as client:
            resp = await client.post(
                f'{api}/hwid/devices/delete',
                headers=http_headers(token),
                json={'userId': int(user_id), 'hwid': hwid},
            )
        if resp.status_code in (200, 201, 204):
            return True, None
        return False, _http_error_text(resp)
    except Exception as e:
        return False, str(e)


async def set_panel_hwid_device_limit(
    user_id: int,
    limit_ip: int,
    *,
    base_url: str,
    token: str,
) -> tuple[bool, str | None]:
    """PATCH hwidDeviceLimit. 0 = без лимита. Панель недоступна — (False, None)."""
    if not base_url or not token or not user_id:
        return False, None
    try:
        limit = int(limit_ip)
    except (TypeError, ValueError):
        return False, 'invalid limit'
    if limit < 0:
        limit = 0
    sdk = await get_sdk(base_url, token)
    if sdk is not None:
        try:
            from remnawave.models import UpdateUserBodyDto
            await sdk.users.update_user(
                UpdateUserBodyDto(id=int(user_id), hwid_device_limit=limit),
            )
            return True, None
        except Exception as e:
            logging.warning(f'[rw-panel] SDK hwidDeviceLimit failed, HTTP fallback: {e}')
            reset_sdk()
    try:
        api = api_base(base_url)
        headers = http_headers(token)
        headers['Content-Type'] = 'application/json'
        async with httpx.AsyncClient(timeout=20.0, verify=False) as client:
            resp = await client.patch(
                f'{api}/users',
                headers=headers,
                json={'id': int(user_id), 'hwidDeviceLimit': limit},
            )
        if resp.status_code in (200, 201):
            return True, None
        return False, _http_error_text(resp)
    except Exception as e:
        return False, str(e)
