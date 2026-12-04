"""Внешние чекеры аутбаундов (checker/install.sh): хранение и вызов их API."""
from __future__ import annotations

import json
import re
import time
from typing import Any
from urllib.parse import urlsplit

import httpx
from loguru import logger

from db_helpers import utc_now_iso
from web_admin.async_db import async_execute_db, async_query_db, get_db_connection
from web_admin.core.outbound_check import OutboundCheckError

HEALTH_TIMEOUT = 10.0
CHECK_TIMEOUT = 150.0
_HOST_RE = re.compile(r'^(?=.{1,253}$)([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)*[a-z0-9]([a-z0-9-]*[a-z0-9])?$')

_CREATE_SQL = """
CREATE TABLE IF NOT EXISTS outbound_checkers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    address TEXT NOT NULL,
    api_key TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_check_at TEXT,
    last_ok INTEGER,
    last_info TEXT
)
"""


async def ensure_checkers_table() -> None:
    async with get_db_connection() as db:
        await db.execute(_CREATE_SQL)
        await db.commit()


def normalize_address(raw: str) -> tuple[str | None, str | None]:
    """'https://check.example.com:8443/x', 'check.example.com:8443' → 'check.example.com:8443'."""
    value = (raw or '').strip().lower()
    if not value:
        return None, 'Укажите домен чекера'
    if '://' not in value:
        value = 'https://' + value
    try:
        parts = urlsplit(value)
        port = parts.port or 443
    except ValueError:
        return None, 'Некорректный порт'
    if parts.scheme != 'https':
        return None, 'Чекер работает только по HTTPS'
    host = parts.hostname or ''
    if not _HOST_RE.match(host):
        return None, 'Некорректный домен'
    return f'{host}:{port}', None


def mask_key(key: str) -> str:
    key = key or ''
    return (key[:8] + '…' + key[-4:]) if len(key) > 16 else '••••'


def _info(row: dict) -> dict:
    try:
        data = json.loads(row.get('last_info') or '{}')
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def public_checker(row: dict) -> dict:
    return {
        'id': row['id'],
        'name': row.get('name') or '',
        'address': row.get('address') or '',
        'key_hint': mask_key(row.get('api_key') or ''),
        'enabled': bool(row.get('enabled')),
        'last_check_at': row.get('last_check_at') or '',
        'last_ok': None if row.get('last_ok') is None else bool(row.get('last_ok')),
        'last_info': _info(row),
    }


async def list_checkers(only_enabled: bool = False) -> list[dict]:
    await ensure_checkers_table()
    sql = 'SELECT * FROM outbound_checkers'
    if only_enabled:
        sql += ' WHERE enabled = 1'
    rows = await async_query_db(sql + ' ORDER BY name COLLATE NOCASE, id')
    return [public_checker(r) for r in (rows or [])]


async def get_checker(checker_id: int) -> dict | None:
    await ensure_checkers_table()
    return await async_query_db('SELECT * FROM outbound_checkers WHERE id = ?', (checker_id,), one=True)


def parse_checker_payload(data: Any, *, creating: bool) -> tuple[dict | None, str | None]:
    if not isinstance(data, dict):
        return None, 'Некорректные данные'
    name = str(data.get('name') or '').strip()
    if not name or len(name) > 60 or any(ord(ch) < 32 for ch in name):
        return None, 'Название — от 1 до 60 символов'
    address, err = normalize_address(str(data.get('address') or ''))
    if err:
        return None, err
    api_key = str(data.get('api_key') or '').strip()
    if creating and not api_key:
        return None, 'Укажите API-ключ из вывода install.sh'
    if api_key and (len(api_key) < 16 or len(api_key) > 200 or any(ch.isspace() for ch in api_key)):
        return None, 'API-ключ выглядит неверно'
    return {'name': name, 'address': address, 'api_key': api_key, 'enabled': 1 if data.get('enabled', True) else 0}, None


async def create_checker(fields: dict) -> dict:
    await ensure_checkers_table()
    now = utc_now_iso()
    await async_execute_db(
        'INSERT INTO outbound_checkers (name, address, api_key, enabled, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)',
        (fields['name'], fields['address'], fields['api_key'], fields['enabled'], now, now),
    )
    row = await async_query_db('SELECT * FROM outbound_checkers ORDER BY id DESC LIMIT 1', one=True)
    return public_checker(row)


async def update_checker(checker_id: int, fields: dict) -> dict | None:
    row = await get_checker(checker_id)
    if not row:
        return None
    api_key = fields['api_key'] or row['api_key']
    reset = api_key != row['api_key'] or fields['address'] != row['address']
    await async_execute_db(
        '''UPDATE outbound_checkers SET name = ?, address = ?, api_key = ?, enabled = ?, updated_at = ?
           {reset} WHERE id = ?'''.format(reset=', last_ok = NULL, last_info = NULL, last_check_at = NULL' if reset else ''),
        (fields['name'], fields['address'], api_key, fields['enabled'], utc_now_iso(), checker_id),
    )
    return public_checker(await get_checker(checker_id))


async def delete_checker(checker_id: int) -> bool:
    row = await get_checker(checker_id)
    if not row:
        return False
    await async_execute_db('DELETE FROM outbound_checkers WHERE id = ?', (checker_id,))
    return True


def _remote_error(resp: httpx.Response) -> str:
    try:
        data = resp.json()
        msg = data.get('error') if isinstance(data, dict) else ''
    except ValueError:
        msg = ''
    if resp.status_code == 401:
        return 'Чекер отклонил API-ключ'
    if resp.status_code == 429:
        return 'Чекер временно блокирует запросы после неверных ключей'
    return msg or f'Чекер ответил HTTP {resp.status_code}'


def _transport_error(exc: Exception) -> str:
    if isinstance(exc, httpx.TimeoutException):
        return 'Чекер не ответил вовремя'
    text = str(exc)
    if 'CERTIFICATE_VERIFY_FAILED' in text or 'certificate' in text.lower():
        return 'Сертификат чекера не прошёл проверку (истёк или не для этого домена)'
    if isinstance(exc, httpx.ConnectError):
        return 'Нет соединения с чекером (домен, порт или фаервол)'
    return f'Ошибка связи с чекером ({type(exc).__name__})'


async def _save_health(checker_id: int, ok: bool, info: dict) -> None:
    await async_execute_db(
        'UPDATE outbound_checkers SET last_check_at = ?, last_ok = ?, last_info = ? WHERE id = ?',
        (utc_now_iso(), 1 if ok else 0, json.dumps(info, ensure_ascii=False), checker_id),
    )


async def checker_health(checker_id: int) -> dict | None:
    """Проверка связи: версия, Xray, IP и страна сервера чекера. Результат пишется в таблицу."""
    row = await get_checker(checker_id)
    if not row:
        return None
    started = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=HEALTH_TIMEOUT) as client:
            resp = await client.get(f"https://{row['address']}/api/health",
                                    headers={'Authorization': f"Bearer {row['api_key']}"})
        latency = int((time.monotonic() - started) * 1000)
        if resp.status_code != 200:
            info = {'error': _remote_error(resp)}
        else:
            data = resp.json() if resp.content else {}
            info = {k: data.get(k, '') for k in ('version', 'xray', 'ip', 'loc', 'colo')}
            info['latency_ms'] = latency
    except (httpx.HTTPError, ValueError) as exc:
        info = {'error': _transport_error(exc) if isinstance(exc, httpx.HTTPError) else 'Чекер вернул не JSON'}
    ok = 'error' not in info
    await _save_health(checker_id, ok, info)
    return public_checker(await get_checker(checker_id))


async def remote_check(checker_id: int, outbounds: list, via: dict | None) -> tuple[list[dict], dict]:
    row = await get_checker(checker_id)
    if not row:
        raise OutboundCheckError('Чекер не найден')
    if not row.get('enabled'):
        raise OutboundCheckError(f"Чекер «{row['name']}» выключен")
    try:
        async with httpx.AsyncClient(timeout=CHECK_TIMEOUT) as client:
            resp = await client.post(
                f"https://{row['address']}/api/check",
                headers={'Authorization': f"Bearer {row['api_key']}"},
                json={'outbounds': outbounds, 'via': via},
            )
    except httpx.HTTPError as exc:
        logger.warning(f"outbound_checkers: {row['name']}: {type(exc).__name__}")
        raise OutboundCheckError(f"{row['name']}: {_transport_error(exc)}") from exc
    if resp.status_code != 200:
        raise OutboundCheckError(f"{row['name']}: {_remote_error(resp)}")
    try:
        data = resp.json()
    except ValueError as exc:
        raise OutboundCheckError(f"{row['name']}: чекер вернул не JSON") from exc
    results = data.get('results') if isinstance(data, dict) else None
    if not isinstance(results, list):
        raise OutboundCheckError(f"{row['name']}: неожиданный ответ чекера")
    info = _info(row)
    return results, {'id': row['id'], 'name': row['name'], 'loc': info.get('loc', '')}
