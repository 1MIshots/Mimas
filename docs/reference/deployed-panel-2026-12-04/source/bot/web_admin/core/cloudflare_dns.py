"""Cloudflare DNS API v4. Токен только из .env: API_CF_DNS."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional

import httpx
from dotenv import load_dotenv

CF_API = 'https://api.cloudflare.com/client/v4'
_ENV_PATH = Path(__file__).resolve().parents[2] / '.env'

PROXIABLE_TYPES = frozenset({'A', 'AAAA', 'CNAME'})


def cf_token() -> str:
    load_dotenv(_ENV_PATH)
    return (os.getenv('API_CF_DNS') or '').strip()


def _cf_error(payload: Any, status: int) -> str:
    if isinstance(payload, dict):
        errors = payload.get('errors') or []
        if errors:
            first = errors[0] if isinstance(errors[0], dict) else {}
            msg = str(first.get('message') or '').strip()
            if msg:
                return msg
        msg = str(payload.get('message') or payload.get('error') or '').strip()
        if msg:
            return msg
    return f'Cloudflare HTTP {status}'


async def cf_request(
    method: str,
    path: str,
    *,
    params: Optional[dict] = None,
    json_body: Optional[dict] = None,
) -> tuple[Optional[Any], Optional[str], int]:
    token = cf_token()
    if not token:
        return None, 'Добавьте API_CF_DNS в .env (API Token с правами Zone:Read и DNS:Edit)', 503
    url = f'{CF_API}{path}'
    headers = {
        'Authorization': f'Bearer {token}',
        'Content-Type': 'application/json',
    }
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.request(method, url, headers=headers, params=params, json=json_body)
    except httpx.TimeoutException:
        return None, 'Cloudflare не ответил (таймаут)', 504
    except httpx.RequestError as e:
        return None, f'Сеть: {e}', 502

    try:
        payload = resp.json()
    except Exception:
        payload = None

    if resp.status_code == 401:
        return None, 'Токен API_CF_DNS отклонён. Проверьте API Token.', 401
    if resp.status_code == 403:
        return None, _cf_error(payload, 403) or 'Нет прав. Нужны Zone:Read и DNS:Edit.', 403
    if not resp.is_success:
        return None, _cf_error(payload, resp.status_code), resp.status_code
    if isinstance(payload, dict) and payload.get('success') is False:
        return None, _cf_error(payload, resp.status_code), resp.status_code
    result = payload.get('result') if isinstance(payload, dict) else payload
    return result, None, resp.status_code


async def list_all(path: str, extra_params: Optional[dict] = None) -> tuple[list, Optional[str], int]:
    items: list = []
    page = 1
    while page <= 50:
        params = {'page': page, 'per_page': 100}
        if extra_params:
            params.update(extra_params)
        result, err, status = await cf_request('GET', path, params=params)
        if err:
            return [], err, status
        chunk = result if isinstance(result, list) else []
        items.extend(chunk)
        if len(chunk) < 100:
            break
        page += 1
    return items, None, 200


def serialize_zone(z: dict) -> dict:
    return {
        'id': z.get('id') or '',
        'name': z.get('name') or '',
        'status': z.get('status') or '',
        'paused': bool(z.get('paused')),
        'plan': ((z.get('plan') or {}).get('name') or ''),
    }


def serialize_record(r: dict) -> dict:
    if not isinstance(r, dict):
        r = {}
    rec_type = str(r.get('type') or '').upper()
    ttl = r.get('ttl')
    try:
        ttl_n = int(ttl)
    except (TypeError, ValueError):
        ttl_n = 1
    data = r.get('data') if isinstance(r.get('data'), dict) else {}
    priority = r.get('priority')
    if priority is None:
        priority = data.get('priority')
    return {
        'id': r.get('id') or '',
        'type': rec_type,
        'name': r.get('name') or '',
        'content': r.get('content') or '',
        'ttl': ttl_n,
        'proxied': bool(r.get('proxied')),
        'proxiable': bool(r.get('proxiable')) or rec_type in PROXIABLE_TYPES,
        'comment': r.get('comment') or '',
        'priority': priority,
        'locked': bool(r.get('locked')),
        'created_on': r.get('created_on') or '',
        'modified_on': r.get('modified_on') or '',
    }


def build_record_body(payload: dict, *, partial: bool = False) -> dict:
    body: dict[str, Any] = {}
    rec_type = str(payload.get('type') or '').upper().strip()
    if rec_type or not partial:
        body['type'] = rec_type
    name = payload.get('name')
    if name is not None or not partial:
        body['name'] = str(name or '').strip()
    content = payload.get('content')
    if content is not None or not partial:
        body['content'] = str(content or '').strip()
    if 'ttl' in payload or not partial:
        try:
            ttl = int(payload.get('ttl') or 1)
        except (TypeError, ValueError):
            ttl = 1
        body['ttl'] = 1 if ttl <= 1 else ttl
    if rec_type in PROXIABLE_TYPES or 'proxied' in payload:
        body['proxied'] = bool(payload.get('proxied'))
        if body.get('proxied'):
            body['ttl'] = 1
    if rec_type == 'MX' or payload.get('priority') is not None:
        try:
            body['priority'] = int(payload.get('priority') or 10)
        except (TypeError, ValueError):
            body['priority'] = 10
    comment = payload.get('comment')
    if comment is not None:
        body['comment'] = str(comment).strip()
    return body
