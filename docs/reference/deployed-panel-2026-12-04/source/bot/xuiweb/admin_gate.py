"""Вердикт внешней админки о заглушке для GET /api/sub/{uuid}.

Контроль (чёрный список HWID, накрутка триалов) живёт в Remnawave Admin, бот
только отдаёт заглушку HWID_BLOCKED там же, где отдавал её сам. Админка решает
по устройствам и оплатам из бота (GET /api/admin/devices и /api/admin/clients).

Ответ админки: {"stub": "hwid_blacklist" | "trial_abuse" | null, "device_events": bool}.
device_events — слать ли админке новые устройства сразу (xuiweb/admin_devices.py):
это решает настройка модуля в админке, по умолчанию выключено. Пока админка его
не прислала (или она старая и поля не знает) — не шлём.

Настройка — в .env бота:
  RWA_ADMIN_URL      адрес админки, например https://admin.example.com
  RWA_ADMIN_API_KEY  ключ внешнего API админки с правом store_bot:gate
  RWA_ADMIN_TIMEOUT  секунд на ответ, по умолчанию 2

Не настроено, админка молчит или ответила ошибкой — ключи отдаются как обычно:
сбой связи не должен оставить клиентов без VPN. Ответ кэшируется на пару
(подписка, устройство): «ключи» — 5 минут, заглушка — минуту, чтобы снятая в
админке заглушка уходила быстро. Клиенты обновляют подписку часто.
"""
from __future__ import annotations

import logging
import os
import time
from typing import Any, Optional

import httpx

STUB_REASONS = frozenset({'hwid_blacklist', 'trial_abuse'})
KEYS_TTL_SEC = 300
STUB_TTL_SEC = 60
ERROR_TTL_SEC = 15
_CACHE_MAX = 20000
_cache: dict[tuple[str, str], tuple[float, Optional[str]]] = {}
# Последнее слово админки о новых устройствах — из любого её ответа на заглушку
_device_events = [False]

_log = logging.getLogger('xuiweb.admin_gate')


def _config() -> tuple[str, str, float]:
    url = (os.getenv('RWA_ADMIN_URL') or '').strip().rstrip('/')
    key = (os.getenv('RWA_ADMIN_API_KEY') or '').strip()
    try:
        timeout = max(0.5, min(float(os.getenv('RWA_ADMIN_TIMEOUT') or 2), 10.0))
    except ValueError:
        timeout = 2.0
    return url, key, timeout


def is_configured() -> bool:
    url, key, _ = _config()
    return bool(url and key)


def device_events() -> bool:
    """Разрешила ли админка слать новые устройства сразу (по её последнему ответу)."""
    return is_configured() and _device_events[0]


def _remember(cache_key: tuple[str, str], verdict: Optional[str], ttl: float) -> None:
    if len(_cache) >= _CACHE_MAX:
        _cache.clear()
    _cache[cache_key] = (time.monotonic() + ttl, verdict)


async def stub_reason(
    *,
    uuid: str,
    hwid: str,
    telegram_id: Any,
    created_at: Any,
    paid: bool,
    http_client: Optional[httpx.AsyncClient] = None,
) -> Optional[str]:
    """'hwid_blacklist' / 'trial_abuse' — отдать заглушку; None — ключи."""
    url, key, timeout = _config()
    hwid = (hwid or '').strip()
    uuid = (uuid or '').strip().lower()
    if not (url and key and hwid and uuid):
        return None

    cache_key = (uuid, hwid.lower())
    cached = _cache.get(cache_key)
    if cached and cached[0] > time.monotonic():
        return cached[1]

    params = {'short_uuid': uuid, 'hwid': hwid, 'paid': '1' if paid else '0'}
    if telegram_id:
        params['telegram_id'] = str(telegram_id)
    if created_at:
        params['created_at'] = str(created_at)
    try:
        if http_client is not None:
            resp = await http_client.get(
                f'{url}/api/v3/store-bot/gate', params=params,
                headers={'X-API-Key': key}, timeout=timeout,
            )
        else:
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.get(
                    f'{url}/api/v3/store-bot/gate', params=params, headers={'X-API-Key': key},
                )
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        _log.warning('[admin-gate] нет ответа админки для %s: %s', uuid, e)
        _remember(cache_key, None, ERROR_TTL_SEC)
        return None

    verdict = data.get('stub') if isinstance(data, dict) else None
    verdict = verdict if verdict in STUB_REASONS else None
    _device_events[0] = isinstance(data, dict) and data.get('device_events') is True
    _remember(cache_key, verdict, STUB_TTL_SEC if verdict else KEYS_TTL_SEC)
    if verdict:
        _log.info('[admin-gate] заглушка %s для %s hwid=%s…', verdict, uuid, hwid[:16])
    return verdict
