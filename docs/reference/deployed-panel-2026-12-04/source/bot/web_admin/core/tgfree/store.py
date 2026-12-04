"""Telegram Free: настройки в settings, колонки users, ключ ноды и состояние синхронизации."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from loguru import logger

import tgfree_rules as rules
from web_admin.async_db import async_query_db, get_db_connection
from web_admin.core.tgfree.client import ConnKey

SETTING_NODE = 'tgfree_node'
SETTING_PROFILE = 'tgfree_profile'
SETTING_STATE = 'tgfree_state'
SETTING_ACK = 'tgfree_ack_batch'
SETTING_FIREWALL = 'tgfree_firewall'
SETTING_SPEED = 'tgfree_speed_mbit'
SETTING_LINK_HOST = 'tgfree_link_host'
SETTING_LINK_NAME = 'tgfree_link_name'
SETTING_TRAFFIC = 'tgfree_traffic'
TRAFFIC_KEEP_DAYS = 31

DEFAULTS: dict[str, str] = {
    rules.SETTING_ENABLED: '0',
    rules.SETTING_DAYS: str(rules.DEFAULT_DAYS),
    rules.SETTING_TRAFFIC_GB: str(rules.DEFAULT_TRAFFIC_GB),
    SETTING_SPEED: '0',
    SETTING_LINK_HOST: '',
    SETTING_LINK_NAME: 'Telegram Free',
}

USER_COLUMNS = {
    'tgfree_uuid': 'TEXT',
    'tgfree_used_bytes': 'INTEGER DEFAULT 0',
    'tgfree_limit_bytes': 'INTEGER',
    'tgfree_period': 'TEXT',
}

_columns_ready = False


async def ensure_columns() -> None:
    global _columns_ready
    if _columns_ready:
        return
    async with get_db_connection() as db:
        async with db.execute('PRAGMA table_info(users)') as cur:
            have = {row[1] for row in await cur.fetchall()}
        for name, ddl in USER_COLUMNS.items():
            if name not in have:
                await db.execute(f'ALTER TABLE users ADD COLUMN {name} {ddl}')
        await db.execute(
            'CREATE INDEX IF NOT EXISTS idx_users_tgfree_uuid ON users(tgfree_uuid) WHERE tgfree_uuid IS NOT NULL'
        )
        await db.commit()
    _columns_ready = True


async def read_settings() -> dict[str, str]:
    """Свежие значения из БД, мимо кэша app_conf: задачи планировщика должны видеть последние правки."""
    rows = await async_query_db("SELECT key, value FROM settings WHERE key LIKE 'tgfree\\_%' ESCAPE '\\'")
    out = dict(DEFAULTS)
    for row in rows or []:
        out[row['key']] = row['value'] if row['value'] is not None else ''
    return out


async def write_settings(values: dict[str, str]) -> None:
    from db_helpers import async_update_setting

    for key, value in values.items():
        await async_update_setting(key, value)
    try:
        from app_config import app_conf
        await app_conf.load_settings()
    except Exception:
        pass


def _json(raw: str | None, default):
    try:
        data = json.loads(raw or '')
    except (TypeError, ValueError):
        return default
    return data if isinstance(data, type(default)) else default


async def get_json(key: str, default=None):
    cfg = await read_settings()
    return _json(cfg.get(key), {} if default is None else default)


async def put_json(key: str, value) -> None:
    await write_settings({key: json.dumps(value, ensure_ascii=False, separators=(',', ':'))})


async def get_node() -> dict[str, Any]:
    """Запись ноды: ключ подключения + имя, ядро, дата добавления, данные SSH (без пароля)."""
    return await get_json(SETTING_NODE)


async def get_node_key() -> ConnKey | None:
    node = await get_node()
    key = node.get('key')
    if not isinstance(key, dict) or not key.get('host'):
        return None
    return ConnKey.from_json(key)


async def get_profile() -> dict[str, Any]:
    return await get_json(SETTING_PROFILE)


async def get_state() -> dict[str, Any]:
    return await get_json(SETTING_STATE)


UPSERT_SETTING = (
    'INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value'
)

_state_lock = asyncio.Lock()


async def update_state(**changes) -> dict[str, Any]:
    """Чтение-правка-запись под замком: синхронизация и сбор трафика не затирают поля друг друга."""
    async with _state_lock:
        state = await get_state()
        state.update(changes)
        async with get_db_connection() as db:
            await db.execute(UPSERT_SETTING, (SETTING_STATE, json.dumps(state, ensure_ascii=False, separators=(',', ':'))))
            await db.commit()
    return state


async def get_ack_batch() -> str:
    """Последняя пачка CollectStats, записанная в базу. Раньше лежала в tgfree_state."""
    cfg = await read_settings()
    return cfg.get(SETTING_ACK) or str(_json(cfg.get(SETTING_STATE), {}).get('ack_batch') or '')


def add_traffic(raw: str | None, up: int, down: int, now) -> str:
    """Общий трафик ноды: сумма с начала учёта и по дням (UTC). Возвращает новый JSON для settings."""
    data = _json(raw, {})
    day = now.strftime('%Y-%m-%d')
    days = data.get('days') if isinstance(data.get('days'), dict) else {}
    cur = days.get(day) if isinstance(days.get(day), list) and len(days.get(day)) == 2 else [0, 0]
    days[day] = [int(cur[0]) + up, int(cur[1]) + down]
    for old in sorted(days)[:-TRAFFIC_KEEP_DAYS]:
        days.pop(old, None)
    out = {
        'up': int(data.get('up') or 0) + up,
        'down': int(data.get('down') or 0) + down,
        'since': data.get('since') or now.isoformat(),
        'updated_at': now.isoformat(),
        'days': days,
    }
    return json.dumps(out, separators=(',', ':'))


async def overwrite_user_limits(limit_bytes: int) -> int:
    """Смена общего лимита перезаписывает лимит у всех, кто уже был на ноде."""
    await ensure_columns()
    async with get_db_connection() as db:
        cur = await db.execute(
            'UPDATE users SET tgfree_limit_bytes = ? WHERE tgfree_uuid IS NOT NULL', (int(limit_bytes),)
        )
        await db.commit()
        count = int(cur.rowcount or 0)
    logger.info(f'[TGFREE] лимит {limit_bytes} байт записан {count} клиентам')
    return count
