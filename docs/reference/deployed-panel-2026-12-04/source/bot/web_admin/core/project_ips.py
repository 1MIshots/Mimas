"""Агрегация IP нод, хостов и профилей Remnawave в память (старт + раз в час).

Хранение только в RAM, не в БД.

_ips: { "<ip>": [source, ...] }

source:
  kind     — node | host | profile
  name     — имя ноды / remark хоста / имя профиля
  address  — исходная строка из API (IP, host:port или домен)
  domain   — домен, если address был именем; иначе пусто

Ключ всегда нормализованный публичный IP. Домен резолвится через DNS
и пишется как ключ; исходное имя остаётся в address/domain.
"""
from __future__ import annotations

import asyncio
import ipaddress
import time
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from loguru import logger

from app_config import app_conf
from db_helpers import utc_now_iso

REFRESH_INTERVAL_SEC = 3600
DNS_TIMEOUT_SEC = 5.0
DNS_CONCURRENCY = 8
_SKIP_OUTBOUND_PROTOCOLS = frozenset({'freedom', 'blackhole', 'dns'})

_ips: Dict[str, List[Dict[str, str]]] = {}
_updated_at: Optional[str] = None
_updated_ts: float = 0.0
_last_error: Optional[str] = None
_refreshing = False
_refresh_lock: Optional[asyncio.Lock] = None


def _lock() -> asyncio.Lock:
    global _refresh_lock
    if _refresh_lock is None:
        _refresh_lock = asyncio.Lock()
    return _refresh_lock


def _rw_ready() -> bool:
    url = (app_conf.get('remnawave_base_url') or '').strip()
    token = (app_conf.get('remnawave_api_token') or '').strip()
    return bool(url and token)


def _normalize_ip(raw: str) -> Optional[str]:
    try:
        addr = ipaddress.ip_address(str(raw).strip())
    except ValueError:
        return None
    if addr.is_unspecified or addr.is_loopback or addr.is_multicast or addr.is_reserved:
        return None
    return str(addr)


def parse_endpoint(raw: str) -> Tuple[Optional[str], Optional[str]]:
    """(ip, hostname) — одно из двух, порт отбрасывается."""
    s = str(raw or '').strip()
    if not s:
        return None, None
    if '://' in s:
        try:
            parsed = urlparse(s if '://' in s else f'//{s}')
            s = parsed.hostname or s
        except Exception:
            s = s.split('://', 1)[-1]
            s = s.split('/', 1)[0]
    else:
        s = s.split('/', 1)[0].split('?', 1)[0]
    s = s.strip().strip('.')
    if not s:
        return None, None
    if s.startswith('['):
        end = s.find(']')
        if end > 1:
            inner = s[1:end]
            ip = _normalize_ip(inner)
            return (ip, None) if ip else (None, None)
    if s.count(':') == 1:
        host, port = s.rsplit(':', 1)
        if port.isdigit():
            s = host
    ip = _normalize_ip(s)
    if ip:
        return ip, None
    host = s.lower().rstrip('.')
    if host and any(ch.isalpha() for ch in host):
        return None, host
    return None, None


async def _resolve_host(hostname: str) -> List[str]:
    try:
        infos = await asyncio.wait_for(
            asyncio.get_event_loop().getaddrinfo(hostname, None),
            timeout=DNS_TIMEOUT_SEC,
        )
    except Exception as e:
        logger.debug(f'[PROJECT-IPS] DNS {hostname}: {type(e).__name__}: {e}')
        return []
    out: List[str] = []
    seen = set()
    for info in infos or []:
        try:
            ip = _normalize_ip(info[4][0])
        except Exception:
            ip = None
        if ip and ip not in seen:
            seen.add(ip)
            out.append(ip)
    return out


def _add(
    bucket: Dict[str, List[Dict[str, str]]],
    ip: str,
    kind: str,
    name: str,
    address: str,
    domain: str = '',
) -> None:
    src = {
        'kind': kind,
        'name': (name or '').strip(),
        'address': (address or '').strip(),
        'domain': (domain or '').strip().lower().rstrip('.'),
    }
    items = bucket[ip]
    key = (src['kind'], src['name'], src['address'], src['domain'])
    for existing in items:
        if (
            existing.get('kind'),
            existing.get('name'),
            existing.get('address'),
            existing.get('domain') or '',
        ) == key:
            return
    items.append(src)


def _as_str_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (list, tuple)):
        out: List[str] = []
        for item in value:
            out.extend(_as_str_list(item))
        return out
    return []


def extract_profile_endpoints(config: Any) -> List[Tuple[str, str]]:
    """Только outbound settings.address (IP или домен).

    Не берём listen, SNI, Reality dest/serverNames, routing.
    vnext/servers.address — тот же address в каноническом JSON Xray.
    """
    if not isinstance(config, dict):
        return []
    found: List[Tuple[str, str]] = []

    for outbound in config.get('outbounds') or []:
        if not isinstance(outbound, dict):
            continue
        proto = str(outbound.get('protocol') or '').strip().lower()
        if proto in _SKIP_OUTBOUND_PROTOCOLS:
            continue
        tag = str(outbound.get('tag') or proto or 'outbound').strip()
        settings = outbound.get('settings') if isinstance(outbound.get('settings'), dict) else {}
        raws = list(_as_str_list(settings.get('address')))
        if not raws:
            for block_key in ('vnext', 'servers'):
                for row in settings.get(block_key) or []:
                    if isinstance(row, dict):
                        raws.extend(_as_str_list(row.get('address')))
        for raw in raws:
            found.append((raw, tag))

    return found


async def refresh_project_ips() -> Dict[str, Any]:
    """Собрать IP нод, хостов и профилей и положить в память."""
    global _ips, _updated_at, _updated_ts, _last_error, _refreshing
    async with _lock():
        if _refreshing:
            return snapshot_project_ips()
        _refreshing = True
    started = time.time()
    bucket: Dict[str, List[Dict[str, str]]] = defaultdict(list)
    error = None
    nodes_n = 0
    hosts_n = 0
    profiles_n = 0
    try:
        try:
            await app_conf.load_settings()
        except Exception:
            pass
        if not _rw_ready():
            error = 'remnawave_not_configured'
        else:
            from remnawave_manager import remnawave_manager_instance

            nodes = await remnawave_manager_instance.get_all_nodes()
            if nodes is None:
                error = 'nodes_unavailable'
                nodes = []
            hosts, hosts_err = await remnawave_manager_instance.get_all_hosts()
            if hosts is None:
                hosts = []
                if not error:
                    error = hosts_err or 'hosts_unavailable'
            profiles = await remnawave_manager_instance.get_config_profiles_full()
            if profiles is None:
                profiles = []
                if not error:
                    error = 'profiles_unavailable'

            to_resolve: List[Tuple[str, str, str, str]] = []

            def _ingest(raw: str, kind: str, name: str) -> None:
                ip, host = parse_endpoint(raw)
                if ip:
                    _add(bucket, ip, kind, name, raw)
                elif host:
                    to_resolve.append((host, kind, name, raw))

            for node in nodes:
                if not isinstance(node, dict):
                    continue
                raw = str(node.get('address') or '').strip()
                name = str(node.get('name') or '').strip()
                _ingest(raw, 'node', name)

            for host_row in hosts:
                if not isinstance(host_row, dict):
                    continue
                raw = str(host_row.get('address') or '').strip()
                name = str(host_row.get('remark') or '').strip()
                _ingest(raw, 'host', name)

            for profile in profiles:
                if not isinstance(profile, dict):
                    continue
                pname = str(profile.get('name') or '').strip()
                for raw, tag in extract_profile_endpoints(profile.get('config')):
                    label = f'{pname} / {tag}'.strip(' /') if tag else pname
                    _ingest(raw, 'profile', label)

            sem = asyncio.Semaphore(DNS_CONCURRENCY)

            async def _one(item: Tuple[str, str, str, str]) -> None:
                hostname, kind, name, raw = item
                async with sem:
                    ips = await _resolve_host(hostname)
                for ip in ips:
                    _add(bucket, ip, kind, name, raw, domain=hostname)

            if to_resolve:
                await asyncio.gather(*[_one(item) for item in to_resolve])
            nodes_n = sum(1 for v in bucket.values() for s in v if s['kind'] == 'node')
            hosts_n = sum(1 for v in bucket.values() for s in v if s['kind'] == 'host')
            profiles_n = sum(1 for v in bucket.values() for s in v if s['kind'] == 'profile')
    except Exception as e:
        error = f'{type(e).__name__}: {e}'
        logger.warning(f'[PROJECT-IPS] refresh failed: {error}')
    finally:
        _refreshing = False

    if bucket:
        _ips = {ip: list(srcs) for ip, srcs in bucket.items()}
    elif error and _ips:
        logger.warning(f'[PROJECT-IPS] оставляем прошлый набор ({len(_ips)}), ошибка: {error}')
    else:
        _ips = {}
    _updated_at = utc_now_iso()
    _updated_ts = time.time()
    _last_error = error
    logger.info(
        f'[PROJECT-IPS] {len(_ips)} IP (ноды={nodes_n}, хосты={hosts_n}, профили={profiles_n}) '
        f'за {time.time() - started:.1f}с'
        + (f', warn={error}' if error else '')
    )
    return snapshot_project_ips()


def match_project_ip(ip: str) -> List[Dict[str, str]]:
    key = _normalize_ip(ip)
    if not key:
        try:
            key = str(ipaddress.ip_address(str(ip or '').strip()))
        except ValueError:
            return []
        if key not in _ips:
            return []
    return [dict(x) for x in (_ips.get(key) or [])]


def project_ip_set() -> set[str]:
    """Набор IP из агрегации — для исключений IP Control."""
    return set(_ips.keys())


def snapshot_project_ips() -> Dict[str, Any]:
    return {
        'ok': True,
        'ips': sorted(_ips.keys()),
        'count': len(_ips),
        'updated_at': _updated_at,
        'updated_ts': _updated_ts,
        'error': _last_error,
    }


async def run_project_ips_tick() -> None:
    try:
        await refresh_project_ips()
    except Exception as e:
        logger.warning(f'[PROJECT-IPS] tick: {type(e).__name__}: {e}')
