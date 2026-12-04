"""Lookup публичных IP через ipwho.is (карточка hover в админке)."""
from __future__ import annotations

import asyncio
import ipaddress
import time
from typing import Any, Dict, Optional, Tuple

import httpx
from loguru import logger

from web_admin.core.geoip_mmdb import _country_code_to_emoji

IPWHO_BASE = 'https://ipwho.is'
CACHE_TTL_SEC = 86400
CACHE_MAX = 2000
LOOKUP_CONCURRENCY = 4
LOOKUP_TIMEOUT = 6.0

_cache: Dict[str, Tuple[Dict[str, Any], float]] = {}
_lookup_sem: Optional[asyncio.Semaphore] = None

_KIND_LABELS = {
    'unspecified': 'Служебный адрес — слушает все интерфейсы',
    'loopback': 'Loopback — локальный адрес этой машины',
    'link_local': 'Link-local — адрес локального канала',
    'multicast': 'Multicast',
    'reserved': 'Зарезервированный адрес',
    'private': 'Частная сеть — geo-lookup недоступен',
}


def _get_sem() -> asyncio.Semaphore:
    global _lookup_sem
    if _lookup_sem is None:
        _lookup_sem = asyncio.Semaphore(LOOKUP_CONCURRENCY)
    return _lookup_sem


def classify_ip(ip: str) -> Optional[str]:
    """None = публичный. Иначе служебный/частный тип."""
    try:
        addr = ipaddress.ip_address(str(ip).strip())
    except ValueError:
        return None
    if addr.is_unspecified:
        return 'unspecified'
    if addr.is_loopback:
        return 'loopback'
    if addr.is_link_local:
        return 'link_local'
    if addr.is_multicast:
        return 'multicast'
    if addr.is_reserved:
        return 'reserved'
    if addr.is_private:
        return 'private'
    return None


def _cache_get(key: str) -> Optional[Dict[str, Any]]:
    item = _cache.get(key)
    if not item:
        return None
    data, ts = item
    if (time.time() - ts) >= CACHE_TTL_SEC:
        _cache.pop(key, None)
        return None
    return dict(data)


def _cache_put(key: str, data: Dict[str, Any]) -> None:
    if len(_cache) >= CACHE_MAX:
        oldest = min(_cache.items(), key=lambda kv: kv[1][1])[0]
        _cache.pop(oldest, None)
    _cache[key] = (dict(data), time.time())


def _parse_ipwho(raw: Dict[str, Any], ip: str) -> Optional[Dict[str, Any]]:
    if not raw.get('success'):
        return None
    flag = raw.get('flag') if isinstance(raw.get('flag'), dict) else {}
    conn = raw.get('connection') if isinstance(raw.get('connection'), dict) else {}
    tz = raw.get('timezone') if isinstance(raw.get('timezone'), dict) else {}
    code = str(raw.get('country_code') or '').strip().upper()
    emoji = str(flag.get('emoji') or '').strip() or _country_code_to_emoji(code)
    asn = conn.get('asn')
    return {
        'ip': str(raw.get('ip') or ip),
        'type': str(raw.get('type') or ''),
        'continent': str(raw.get('continent') or ''),
        'country': str(raw.get('country') or ''),
        'code': code,
        'emoji': emoji,
        'region': str(raw.get('region') or ''),
        'city': str(raw.get('city') or ''),
        'postal': str(raw.get('postal') or ''),
        'lat': raw.get('latitude'),
        'lon': raw.get('longitude'),
        'isp': str(conn.get('isp') or ''),
        'org': str(conn.get('org') or ''),
        'domain': str(conn.get('domain') or ''),
        'asn': str(asn) if asn not in (None, '') else '',
        'timezone': str(tz.get('id') or ''),
        'utc': str(tz.get('utc') or ''),
        'source': 'ipwho.is',
    }


def _parse_mmdb_fallback(geo: Dict[str, Any], ip: str) -> Optional[Dict[str, Any]]:
    if not geo or not geo.get('ok'):
        return None
    asn_id = str(geo.get('asn_id') or '')
    return {
        'ip': str(geo.get('ip') or ip),
        'type': 'IPv6' if ':' in ip else 'IPv4',
        'continent': '',
        'country': str(geo.get('country') or ''),
        'code': str(geo.get('country_code') or ''),
        'emoji': str(geo.get('emoji') or ''),
        'region': str(geo.get('region') or ''),
        'city': str(geo.get('city') or ''),
        'postal': '',
        'lat': None,
        'lon': None,
        'isp': str(geo.get('isp') or geo.get('asn_name') or ''),
        'org': str(geo.get('org') or geo.get('asn_name') or ''),
        'domain': str(geo.get('domain') or ''),
        'asn': asn_id,
        'timezone': '',
        'utc': '',
        'source': 'mmdb',
    }


async def _fetch_ipwho(ip: str) -> Optional[Dict[str, Any]]:
    url = f'{IPWHO_BASE}/{ip}'
    async with httpx.AsyncClient(timeout=LOOKUP_TIMEOUT) as client:
        resp = await client.get(
            url,
            params={'lang': 'ru'},
            headers={'User-Agent': 'remnamodese-admin', 'Accept': 'application/json'},
        )
        resp.raise_for_status()
        raw = resp.json()
    if not isinstance(raw, dict):
        return None
    return _parse_ipwho(raw, ip)


async def lookup_ipwho(ip: str) -> Dict[str, Any]:
    """Карточка для hover: публичный IP через ipwho.is, иначе локальная классификация."""
    key = str(ip or '').strip()
    if not key:
        return {'ok': False, 'error': 'missing_ip'}
    try:
        ipaddress.ip_address(key)
    except ValueError:
        return {'ok': False, 'error': 'invalid_ip'}

    cached = _cache_get(key)
    if cached:
        return _with_ours(cached, key)

    kind = classify_ip(key)
    if kind:
        out = {
            'ok': True,
            'ip': key,
            'private': True,
            'kind': kind,
            'label': _KIND_LABELS.get(kind) or _KIND_LABELS['private'],
            'info': None,
        }
        _cache_put(key, out)
        return _with_ours(out, key)

    info: Optional[Dict[str, Any]] = None
    error = ''
    try:
        async with _get_sem():
            info = await _fetch_ipwho(key)
    except Exception as e:
        error = f'{type(e).__name__}: {e}'
        logger.debug(f'[IPWHO] {key}: {error}')

    if info is None:
        try:
            from web_admin.core.ip_geo_lookup import lookup_ip_geo
            geo = await lookup_ip_geo(key)
            info = _parse_mmdb_fallback(geo, key)
        except Exception as e:
            logger.debug(f'[IPWHO] mmdb fallback {key}: {type(e).__name__}: {e}')

    if info is None:
        out = {'ok': False, 'ip': key, 'error': error or 'lookup_failed'}
        return _with_ours(out, key)

    out = {'ok': True, 'ip': key, 'private': False, 'info': info}
    _cache_put(key, out)
    return _with_ours(out, key)


def _with_ours(out: Dict[str, Any], ip: str) -> Dict[str, Any]:
    """ours не кэшируем: набор IP проекта обновляется раз в час."""
    try:
        from web_admin.core.project_ips import match_project_ip
        sources = match_project_ip(ip)
    except Exception:
        sources = []
    result = dict(out)
    result['ours'] = bool(sources)
    result['ours_sources'] = sources
    return result
