"""Remnawave admin API через SDK.

Для http://REDACTED_CONFIG_VALUE:3000 SDK добавляет x-forwarded-proto/for — без них панель
обрывает соединение («Server disconnected without sending a response»).
Сырой httpx на /api/nodes/ и /api/hosts/ этих заголовков не ставит.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

try:
    from remnawave import RemnawaveSDK
    REMNAWAVE_SDK_AVAILABLE = True
except ImportError:
    RemnawaveSDK = None  # type: ignore[misc, assignment]
    REMNAWAVE_SDK_AVAILABLE = False

logger = logging.getLogger(__name__)


class RemnawaveSdkPool:
    """Кэш RemnawaveSDK по паре base_url + token."""

    def __init__(self) -> None:
        self._sdk: Any = None
        self._base_url: str | None = None
        self._token: str | None = None
        self._lock = asyncio.Lock()

    async def get(self, base_url: str | None, token: str | None) -> Any:
        if not REMNAWAVE_SDK_AVAILABLE or not base_url or not token:
            return None
        if self._sdk and self._base_url == base_url and self._token == token:
            return self._sdk
        async with self._lock:
            if self._sdk and self._base_url == base_url and self._token == token:
                return self._sdk
            try:
                self._sdk = RemnawaveSDK(
                    base_url=base_url,
                    token=token,
                    ssl_ignore=True,
                )
                self._base_url, self._token = base_url, token
                logger.info('[REMNAWAVE] SDK инициализирован: %s', base_url)
            except Exception as exc:
                logger.error('[REMNAWAVE] SDK init failed: %s', exc)
                self._sdk = None
            return self._sdk

    def reset(self) -> None:
        self._sdk = None
        self._base_url = None
        self._token = None


rw_sdk_pool = RemnawaveSdkPool()


def _unwrap_list(data: Any) -> list | None:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        payload = data.get('response')
        if isinstance(payload, list):
            return payload
        hosts = data.get('hosts')
        if isinstance(hosts, list):
            return hosts
    return None


async def fetch_rw_nodes(base_url: str, token: str | None) -> list | None:
    sdk = await rw_sdk_pool.get(base_url, token)
    if not sdk:
        return None
    try:
        resp = await sdk.nodes.client.get('/nodes')
        resp.raise_for_status()
        return _unwrap_list(resp.json())
    except Exception as exc:
        logger.warning('[rw-api] GET /nodes failed: %s', exc)
        rw_sdk_pool.reset()
        return None


async def fetch_rw_hosts(base_url: str, token: str | None) -> list | None:
    sdk = await rw_sdk_pool.get(base_url, token)
    if not sdk:
        return None
    try:
        resp = await sdk.hosts.client.get('/hosts')
        resp.raise_for_status()
        return _unwrap_list(resp.json())
    except Exception as exc:
        logger.warning('[rw-api] GET /hosts failed: %s', exc)
        rw_sdk_pool.reset()
        return None
