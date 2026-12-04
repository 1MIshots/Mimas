"""Timeweb Cloud DNS. Токен только из .env: API_TW_DNS."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote

import httpx
from dotenv import load_dotenv

TW_API = 'https://api.timeweb.cloud/api/v1'
_ENV_PATH = Path(__file__).resolve().parents[2] / '.env'


def tw_token() -> str:
    load_dotenv(_ENV_PATH)
    return (os.getenv('API_TW_DNS') or '').strip()


def _tw_error(payload: Any, status: int) -> str:
    if isinstance(payload, dict):
        msg = payload.get('message')
        if isinstance(msg, list):
            msg = '; '.join(str(x) for x in msg if x)
        msg = str(msg or '').strip()
        if msg:
            return msg
        code = str(payload.get('error_code') or '').strip()
        if code:
            return code
    return f'Timeweb HTTP {status}'


def _enc_fqdn(fqdn: str) -> str:
    return quote(str(fqdn or '').strip(), safe='._-')


async def tw_request(
    method: str,
    path: str,
    *,
    params: Optional[dict] = None,
    json_body: Optional[dict] = None,
) -> tuple[Optional[Any], Optional[str], int]:
    token = tw_token()
    if not token:
        return None, 'Добавьте API_TW_DNS в .env (JWT из панели Timeweb Cloud → API и Terraform)', 503
    url = f'{TW_API}{path}'
    headers = {
        'Authorization': f'Bearer {token}',
        'Content-Type': 'application/json',
        'Accept': 'application/json',
    }
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.request(method, url, headers=headers, params=params, json=json_body)
    except httpx.TimeoutException:
        return None, 'Timeweb не ответил (таймаут)', 504
    except httpx.RequestError as e:
        return None, f'Сеть: {e}', 502

    if resp.status_code == 204:
        return {}, None, 204

    try:
        payload = resp.json()
    except Exception:
        payload = None

    if resp.status_code == 401:
        return None, 'Токен API_TW_DNS отклонён. Проверьте JWT в .env.', 401
    if resp.status_code == 403:
        return None, _tw_error(payload, 403) or 'Нет прав. Выдайте токену доступ к доменам.', 403
    if resp.status_code == 429:
        return None, 'Слишком много запросов к Timeweb (лимит ~20/с). Подождите и обновите.', 429
    if not resp.is_success:
        return None, _tw_error(payload, resp.status_code), resp.status_code
    return payload, None, resp.status_code


async def list_paged(path: str, key: str) -> tuple[list, Optional[str], int]:
    items: list = []
    offset = 0
    limit = 100
    while offset <= 5000:
        payload, err, status = await tw_request('GET', path, params={'limit': limit, 'offset': offset})
        if err:
            return [], err, status
        chunk: list = []
        total = 0
        if isinstance(payload, dict):
            raw = payload.get(key)
            if isinstance(raw, list):
                chunk = raw
            meta = payload.get('meta')
            if isinstance(meta, dict):
                try:
                    total = int(meta.get('total') or 0)
                except (TypeError, ValueError):
                    total = 0
        items.extend(chunk)
        offset += limit
        if len(chunk) < limit:
            break
        if total and offset >= total:
            break
    return items, None, 200


def serialize_domain(d: dict) -> dict:
    fqdn = str(d.get('fqdn') or '').strip()
    status = str(d.get('domain_status') or '').strip().lower()
    try:
        days_left = int(d.get('days_left'))
    except (TypeError, ValueError):
        days_left = None
    ok = status in {'active', 'ok', 'registered', 'delegated'} or (days_left is not None and days_left >= 0)
    if status in {'expired', 'deleted', 'blocked'}:
        ok = False
    subs = d.get('subdomains') if isinstance(d.get('subdomains'), list) else []
    return {
        'id': str(d.get('id') or fqdn),
        'name': fqdn,
        'status': status,
        'ok': ok,
        'days_left': days_left,
        'is_technical': bool(d.get('is_technical')),
        'subdomains': [
            str(s.get('fqdn') or '').strip()
            for s in subs
            if isinstance(s, dict) and str(s.get('fqdn') or '').strip()
        ],
    }


def serialize_record(r: dict, *, zone: str, locked: bool = False) -> dict:
    if not isinstance(r, dict):
        r = {}
    data = r.get('data') if isinstance(r.get('data'), dict) else {}
    rec_type = str(r.get('type') or '').upper()
    subdomain = str(data.get('subdomain') or r.get('subdomain') or '').strip()
    value = str(data.get('value') or r.get('value') or '')
    name = subdomain or zone
    ttl = r.get('ttl')
    try:
        ttl_n = int(ttl)
    except (TypeError, ValueError):
        ttl_n = 600
    priority = data.get('priority')
    if priority is None:
        priority = r.get('priority')
    rec_id = r.get('id')
    return {
        'id': '' if rec_id is None else str(rec_id),
        'zone': zone,
        'type': rec_type,
        'name': name,
        'content': value,
        'ttl': ttl_n,
        'priority': priority,
        'locked': locked or rec_id is None,
    }


def relative_host(name: str, zone: str) -> str:
    n = (name or '').strip().rstrip('.').lower()
    z = (zone or '').strip().rstrip('.').lower()
    if n in ('', '@', z):
        return ''
    suffix = '.' + z
    if n.endswith(suffix):
        return n[: -len(suffix)]
    return n


def build_record_body(payload: dict, zone: str, *, partial: bool = False) -> dict:
    body: dict[str, Any] = {}
    rec_type = str(payload.get('type') or '').upper().strip()
    if rec_type or not partial:
        body['type'] = rec_type
    content = payload.get('content')
    if content is not None or not partial:
        body['value'] = str(content or '').strip()
    if 'ttl' in payload or not partial:
        try:
            ttl = int(payload.get('ttl') or 600)
        except (TypeError, ValueError):
            ttl = 600
        body['ttl'] = max(1, ttl)
    name = payload.get('name')
    if name is not None or not partial:
        rel = relative_host(str(name or ''), zone)
        if rel:
            body['subdomain'] = f'{rel}.{zone}'.rstrip('.')
    if rec_type == 'MX' or payload.get('priority') is not None:
        try:
            body['priority'] = int(payload.get('priority') or 10)
        except (TypeError, ValueError):
            body['priority'] = 10
    return body


async def ensure_subdomain(zone: str, relative: str) -> Optional[str]:
    """Создаёт поддомен, если его ещё нет. 409 — уже есть."""
    rel = (relative or '').strip().strip('.')
    if not rel:
        return None
    path = f'/domains/{_enc_fqdn(zone)}/subdomains/{_enc_fqdn(rel)}'
    _, err, status = await tw_request('POST', path)
    if err and status not in (409, 400):
        return err
    return None
