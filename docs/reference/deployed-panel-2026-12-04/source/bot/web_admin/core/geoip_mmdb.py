"""Локальный GeoIP lookup через MaxMind DB (ip66.mmdb в корне проекта)."""
from __future__ import annotations

import ipaddress
import os
import threading
from typing import Any, Dict, Optional

import maxminddb
from loguru import logger

from config import IP_MMDB_PATH

_reader: Optional[maxminddb.Reader] = None
_reader_lock = threading.Lock()
_reader_path_checked: Optional[str] = None


def is_mmdb_available() -> bool:
    """Быстрая проверка наличия файла (без открытия БД)."""
    return os.path.isfile(IP_MMDB_PATH)


def warmup_reader_sync() -> bool:
    """Открыть MMDB в текущем потоке. Только через thread pool / asyncio.to_thread."""
    return _get_reader() is not None


async def warmup_reader_async() -> bool:
    """Неблокирующая предзагрузка MMDB при старте web_admin."""
    import asyncio
    return await asyncio.to_thread(warmup_reader_sync)


def _get_reader() -> Optional[maxminddb.Reader]:
    global _reader, _reader_path_checked
    if not is_mmdb_available():
        return None
    with _reader_lock:
        if _reader is not None and _reader_path_checked == IP_MMDB_PATH:
            return _reader
        try:
            if _reader is not None:
                _reader.close()
            _reader = maxminddb.open_database(IP_MMDB_PATH)
            _reader_path_checked = IP_MMDB_PATH
            logger.info(f"[GEOIP] opened {IP_MMDB_PATH}")
            return _reader
        except Exception as e:
            logger.warning(f"[GEOIP] cannot open {IP_MMDB_PATH}: {e}")
            _reader = None
            _reader_path_checked = None
            return None


def _is_public_ip(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(str(ip).strip())
        return not (
            addr.is_private
            or addr.is_loopback
            or addr.is_link_local
            or addr.is_multicast
            or addr.is_reserved
            or addr.is_unspecified
        )
    except ValueError:
        return False


def _name_from_block(block: Any, lang: str = 'ru') -> str:
    if not isinstance(block, dict):
        return ''
    names = block.get('names')
    if isinstance(names, dict):
        return str(names.get(lang) or names.get('en') or '').strip()
    return ''


def _country_code_to_emoji(code: str) -> str:
    cc = (code or '').upper()
    if len(cc) != 2 or not cc.isalpha():
        return ''
    return chr(0x1F1E6 + ord(cc[0]) - 65) + chr(0x1F1E6 + ord(cc[1]) - 65)


def _parse_mmdb_record(raw: Dict[str, Any], ip: str) -> Dict[str, Any]:
    country_block = raw.get('country') if isinstance(raw.get('country'), dict) else {}
    reg_country = raw.get('registered_country') if isinstance(raw.get('registered_country'), dict) else {}
    city_block = raw.get('city') if isinstance(raw.get('city'), dict) else {}

    region = ''
    subdivisions = raw.get('subdivisions')
    if isinstance(subdivisions, list) and subdivisions:
        region = _name_from_block(subdivisions[0])

    anon = raw.get('anonymous_ip') if isinstance(raw.get('anonymous_ip'), dict) else {}
    asn_num = raw.get('autonomous_system_number')
    asn_org = str(raw.get('autonomous_system_organization') or '').strip()

    country_code = str(country_block.get('iso_code') or reg_country.get('iso_code') or '').strip().upper()
    country_name = _name_from_block(country_block) or _name_from_block(reg_country)

    return {
        'ok': True,
        'ip': ip,
        'country': country_name,
        'country_code': country_code,
        'city': _name_from_block(city_block),
        'region': region,
        'emoji': _country_code_to_emoji(country_code),
        'isp': asn_org,
        'org': asn_org,
        'domain': '',
        'asn_id': str(asn_num) if asn_num is not None else '',
        'asn_name': asn_org,
        'is_hosting': bool(anon.get('is_hosting_provider')),
        'is_vpn': bool(anon.get('is_anonymous_vpn')),
        'is_proxy': bool(anon.get('is_public_proxy')),
        'is_tor': bool(anon.get('is_tor_exit_node')),
        'rir': str(raw.get('rir') or '').strip(),
    }


def _lookup_ip_sync(ip: str) -> Dict[str, Any]:
    """Синхронный lookup — только через asyncio.to_thread, не вызывать из coroutine."""
    key = str(ip).strip()
    if not key:
        return {'ok': False, 'error': 'empty_ip'}

    if not _is_public_ip(key):
        return {'ok': False, 'error': 'non_public', 'ip': key}

    reader = _get_reader()
    if not reader:
        return {'ok': False, 'error': 'mmdb_unavailable', 'ip': key}

    try:
        raw = reader.get(key)
    except Exception as e:
        logger.debug(f"[GEOIP] lookup {key}: {type(e).__name__}: {e}")
        return {'ok': False, 'error': 'lookup_failed', 'ip': key}

    if not isinstance(raw, dict):
        return {'ok': False, 'error': 'not_found', 'ip': key}

    return _parse_mmdb_record(raw, key)


def to_api_info(geo: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Формат ответа для /api/ip_lookup (карточка клиента)."""
    if not geo or not geo.get('ok'):
        return None
    return {
        'ip': geo.get('ip'),
        'city': geo.get('city') or '',
        'region': geo.get('region') or '',
        'lat': '',
        'lon': '',
        'country': geo.get('country') or '',
        'code': geo.get('country_code') or '',
        'emoji': geo.get('emoji') or '',
        'timezone': '',
        'asn': {
            'id': geo.get('asn_id') or '',
            'name': geo.get('asn_name') or '',
            'hosting': bool(geo.get('is_hosting')),
        },
    }
