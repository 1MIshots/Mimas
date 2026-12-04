"""
Redis-кэш remote-настроек subpage (конфиг из админки, xray policy).

Общий для всех Gunicorn-воркеров: при USE_SETTINGS_REDIS=true
только один воркер ходит в xuiweb на TTL, остальные читают из Redis.
"""
import asyncio
import logging
import time
from typing import Optional, Dict, Any

from .redis_cache import is_available, get_json, set_json, try_acquire_lock, release_lock

logger = logging.getLogger(__name__)

KEY_REMOTE_CFG = "subpage:settings:remote_cfg"
KEY_XRAY_POLICY = "subpage:settings:xray_policy"
LOCK_PREFIX = "subpage:settings:lock:"
LOCK_TTL_SEC = 30

_use_settings_redis = False
_settings_ttl = 30


async def init_settings_cache(use_settings_redis: bool, ttl: int) -> None:
    """Включить/выключить кэш настроек и задать TTL (= REMOTE_CFG_REFRESH_SEC)."""
    global _use_settings_redis, _settings_ttl
    _use_settings_redis = use_settings_redis
    _settings_ttl = max(ttl, 5)


async def get_remote_cfg_cache() -> Optional[Dict[str, Any]]:
    """{cfg: dict, hash: str} или None."""
    if not _use_settings_redis or not await is_available():
        return None
    cached = await get_json(KEY_REMOTE_CFG)
    if not isinstance(cached, dict) or not isinstance(cached.get('cfg'), dict):
        return None
    return cached


async def save_remote_cfg_cache(cfg: dict, cfg_hash: str) -> bool:
    if not _use_settings_redis or not await is_available():
        return False
    ok = await set_json(KEY_REMOTE_CFG, {'cfg': cfg, 'hash': cfg_hash}, _settings_ttl)
    if ok:
        logger.debug(f"[SETTINGS_REDIS] remote_cfg сохранён (TTL={_settings_ttl}с, hash={cfg_hash[:8]}…)")
    return ok


async def get_xray_policy_cache() -> Optional[Dict[str, Any]]:
    """{mode, markers, ua_rules, hash} или None."""
    if not _use_settings_redis or not await is_available():
        return None
    cached = await get_json(KEY_XRAY_POLICY)
    if not isinstance(cached, dict):
        return None
    return cached


async def save_xray_policy_cache(policy: dict, policy_hash: str) -> bool:
    if not _use_settings_redis or not await is_available():
        return False
    payload = dict(policy)
    payload['hash'] = policy_hash
    ok = await set_json(KEY_XRAY_POLICY, payload, _settings_ttl)
    if ok:
        logger.debug(f"[SETTINGS_REDIS] xray_policy сохранена (TTL={_settings_ttl}с)")
    return ok


async def try_acquire_settings_lock(name: str) -> bool:
    """Эксклюзивное обновление настроек — один Gunicorn-воркер."""
    if not _use_settings_redis or not await is_available():
        return True
    return await try_acquire_lock(f"{LOCK_PREFIX}{name}", LOCK_TTL_SEC)


async def release_settings_lock(name: str) -> None:
    if not _use_settings_redis or not await is_available():
        return
    await release_lock(f"{LOCK_PREFIX}{name}")


async def wait_for_remote_cfg_cache(max_wait_sec: float = 6.0) -> Optional[Dict[str, Any]]:
    """Ждём, пока другой воркер положит конфиг в Redis."""
    deadline = time.monotonic() + max_wait_sec
    while time.monotonic() < deadline:
        cached = await get_remote_cfg_cache()
        if cached:
            return cached
        await asyncio.sleep(0.15)
    return None


async def wait_for_xray_policy_cache(max_wait_sec: float = 6.0) -> Optional[Dict[str, Any]]:
    deadline = time.monotonic() + max_wait_sec
    while time.monotonic() < deadline:
        cached = await get_xray_policy_cache()
        if cached:
            return cached
        await asyncio.sleep(0.15)
    return None
