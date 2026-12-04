"""GeoIP через локальную MaxMind DB (ip66.mmdb) для IP Control и UI."""
from __future__ import annotations

import asyncio
import html
import time
from typing import Any, Dict, List, Optional, Tuple

from loguru import logger

from web_admin.core.geoip_mmdb import _lookup_ip_sync, is_mmdb_available, to_api_info

GEO_CACHE_TTL_SEC = 86400 * 7
GEO_LOOKUP_CONCURRENCY = 6
MAX_IPS_IN_ALERT = 20

_geo_cache: Dict[str, Tuple[Dict[str, Any], float]] = {}
_lookup_sem: Optional[asyncio.Semaphore] = None


def _get_lookup_sem() -> asyncio.Semaphore:
    global _lookup_sem
    if _lookup_sem is None:
        _lookup_sem = asyncio.Semaphore(GEO_LOOKUP_CONCURRENCY)
    return _lookup_sem


async def lookup_ip_geo(ip: str, *, force: bool = False) -> Dict[str, Any]:
    """Один IP → нормализованная geo-структура (кэш 7 суток)."""
    key = str(ip).strip()
    if not key:
        return {'ok': False, 'error': 'empty_ip'}

    now = time.time()
    cached = _geo_cache.get(key)
    if not force and cached and (now - cached[1]) < GEO_CACHE_TTL_SEC:
        return dict(cached[0])

    if not is_mmdb_available():
        out = {'ok': False, 'error': 'mmdb_unavailable', 'ip': key}
        _geo_cache[key] = (out, now)
        return out

    try:
        async with _get_lookup_sem():
            out = await asyncio.to_thread(_lookup_ip_sync, key)
    except Exception as e:
        logger.debug(f"[IP_GEO] lookup {key}: {type(e).__name__}: {e}")
        out = {'ok': False, 'error': 'lookup_failed', 'ip': key}

    _geo_cache[key] = (out, now)
    return out


async def lookup_ip_info_for_api(ip: str, *, force: bool = False) -> Optional[Dict[str, Any]]:
    """Lookup для REST /api/ip_lookup."""
    geo = await lookup_ip_geo(ip, force=force)
    return to_api_info(geo)


async def lookup_ips_geo(ips: List[str], *, limit: int = MAX_IPS_IN_ALERT) -> List[Dict[str, Any]]:
    """Параллельный lookup списка IP (не больше limit)."""
    uniq: List[str] = []
    seen: set[str] = set()
    for raw in ips or []:
        ip = str(raw).strip()
        if not ip or ip in seen:
            continue
        seen.add(ip)
        uniq.append(ip)
        if len(uniq) >= limit:
            break

    if not uniq:
        return []

    return list(await asyncio.gather(*[lookup_ip_geo(ip) for ip in uniq]))


def format_ip_geo_telegram_html(ip: str, geo: Optional[Dict[str, Any]]) -> str:
    """Блок одного IP для Telegram (HTML)."""
    ip_esc = html.escape(str(ip).strip())
    lines = [f'<code>{ip_esc}</code>']
    if not geo or not geo.get('ok'):
        lines.append('<i>Геолокация недоступна</i>')
        return '\n'.join(lines)

    emoji = geo.get('emoji') or ''
    country = html.escape(geo.get('country') or '—')
    city = html.escape(geo.get('city') or '')
    region = html.escape(geo.get('region') or '')

    loc_parts = [p for p in (country, city, region) if p and p != '—']
    loc_line = ' · '.join(loc_parts)
    if emoji:
        loc_line = f'{emoji} <b>{loc_line}</b>' if loc_line else emoji
    elif loc_line:
        loc_line = f'<b>{loc_line}</b>'
    if loc_line:
        lines.append(loc_line)

    domain = html.escape(geo.get('domain') or '')
    isp = html.escape(geo.get('isp') or '')
    org = html.escape(geo.get('org') or '')
    conn_parts: List[str] = []
    if domain:
        conn_parts.append(domain)
    if isp and org and isp != org:
        conn_parts.append(f'<b>{isp}</b> / {org}')
    elif isp:
        conn_parts.append(f'<b>{isp}</b>')
    elif org:
        conn_parts.append(org)
    if conn_parts:
        lines.append('🌐 ' + ' · '.join(conn_parts))

    return '\n'.join(lines)


async def build_violator_ips_alert_section(
    ips: List[Dict[str, str]],
    *,
    total_count: int,
    max_show: int = MAX_IPS_IN_ALERT,
) -> str:
    """Секция IP для алерта: сворачиваемая цитата Telegram (blockquote expandable)."""
    ip_list = [str(x.get('ip') or '').strip() for x in (ips or []) if x.get('ip')]
    if not ip_list:
        return ''

    geos = await lookup_ips_geo(ip_list, limit=max_show)
    blocks: List[str] = []
    for geo in geos:
        ip = str(geo.get('ip') or '')
        if not ip:
            continue
        blocks.append(format_ip_geo_telegram_html(ip, geo))

    if not blocks:
        return ''

    hidden = max(0, int(total_count) - len(blocks))
    title = f'Активные IP ({len(blocks)}'
    if hidden > 0 or int(total_count) > len(blocks):
        title += f' из {int(total_count)}'
    title += '):'

    inner_parts = [f'<b>{html.escape(title)}</b>', *blocks]
    if hidden > 0:
        inner_parts.append(f'<i>… и ещё {hidden} IP (не показаны)</i>')

    inner = '\n\n'.join(inner_parts)
    return f'<blockquote expandable>{inner}</blockquote>'
