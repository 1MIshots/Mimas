"""Текстовые ключи подписки одного клиента. JSON-массив URI в user_text_keys."""
import json
import re
from typing import Any

from db_helpers import utc_now_iso
from web_admin.async_db import async_execute_db, async_query_db, get_db_connection

# Имя после # может быть с пробелами, флагами и эмодзи: «#🇩🇪 Германия Naive UDP».
_KEY_RE = re.compile(r'^[A-Za-z][A-Za-z0-9+.-]{0,31}://[^\s#]+(?:#.*)?$')
MAX_KEYS = 30
MAX_LEN = 8000

_ENSURED = False


async def ensure_user_text_keys_table() -> None:
    global _ENSURED
    if _ENSURED:
        return
    async with get_db_connection() as db:
        await db.execute(
            '''
            CREATE TABLE IF NOT EXISTS user_text_keys (
                telegram_id INTEGER PRIMARY KEY,
                keys_json TEXT NOT NULL DEFAULT '[]',
                updated_at TEXT
            )
            '''
        )
        await db.commit()
    _ENSURED = True


def parse_text_key(raw: str) -> str:
    text = str(raw or '').strip()
    if not text or any(ch in text for ch in '\r\n\t'):
        raise ValueError('Ключ должен быть одной строкой вида REDACTED_SUBSCRIPTION_URI')
    if len(text) > MAX_LEN:
        raise ValueError('Ключ слишком длинный')
    if text.startswith('{') or text.startswith('['):
        raise ValueError('Нужна текстовая ссылка, не JSON')
    if not _KEY_RE.match(text):
        raise ValueError('Нужна ссылка вида REDACTED_SUBSCRIPTION_URI REDACTED_SUBSCRIPTION_URI ss:// и другие')
    return text


def parse_text_keys(raw_list: Any) -> list[str]:
    if not isinstance(raw_list, list):
        raise ValueError('Ожидается список ключей')
    out: list[str] = []
    seen: set[str] = set()
    for item in raw_list:
        key = parse_text_key(str(item))
        if key in seen:
            continue
        seen.add(key)
        out.append(key)
    if len(out) > MAX_KEYS:
        raise ValueError(f'Не больше {MAX_KEYS} ключей')
    return out


def _loads(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    out: list[str] = []
    for item in parsed:
        try:
            out.append(parse_text_key(str(item)))
        except ValueError:
            continue
    return out


async def get_user_text_keys(telegram_id: int) -> list[str]:
    await ensure_user_text_keys_table()
    row = await async_query_db(
        'SELECT keys_json FROM user_text_keys WHERE telegram_id = ?',
        (telegram_id,),
        one=True,
    )
    if not row:
        return []
    return _loads(row.get('keys_json') if isinstance(row, dict) else row['keys_json'])


async def save_user_text_keys(telegram_id: int, keys: list[str]) -> list[str]:
    await ensure_user_text_keys_table()
    clean = parse_text_keys(keys)
    if not clean:
        await async_execute_db('DELETE FROM user_text_keys WHERE telegram_id = ?', (telegram_id,))
        return []
    payload = json.dumps(clean, ensure_ascii=False)
    await async_execute_db(
        '''
        INSERT INTO user_text_keys (telegram_id, keys_json, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(telegram_id) DO UPDATE SET
            keys_json = excluded.keys_json,
            updated_at = excluded.updated_at
        ''',
        (telegram_id, payload, utc_now_iso()),
    )
    return clean


async def delete_user_text_keys(telegram_id: int) -> None:
    await ensure_user_text_keys_table()
    await async_execute_db('DELETE FROM user_text_keys WHERE telegram_id = ?', (telegram_id,))


async def merge_user_text_keys(db, keep_tg: int, drop_tg: int) -> None:
    """Склеивает JSON-списки при объединении аккаунтов. Ошибку таблицы глотает вызывающий."""
    await db.execute(
        '''
        CREATE TABLE IF NOT EXISTS user_text_keys (
            telegram_id INTEGER PRIMARY KEY,
            keys_json TEXT NOT NULL DEFAULT '[]',
            updated_at TEXT
        )
        '''
    )
    cur = await db.execute(
        'SELECT telegram_id, keys_json FROM user_text_keys WHERE telegram_id IN (?, ?)',
        (keep_tg, drop_tg),
    )
    rows = await cur.fetchall()
    by_id = {int(row[0]): _loads(row[1]) for row in rows}
    merged: list[str] = []
    seen: set[str] = set()
    for tg in (keep_tg, drop_tg):
        for key in by_id.get(tg, []):
            if key in seen:
                continue
            seen.add(key)
            merged.append(key)
    merged = merged[:MAX_KEYS]
    await db.execute('DELETE FROM user_text_keys WHERE telegram_id = ?', (drop_tg,))
    if not merged:
        await db.execute('DELETE FROM user_text_keys WHERE telegram_id = ?', (keep_tg,))
        return
    await db.execute(
        '''
        INSERT INTO user_text_keys (telegram_id, keys_json, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(telegram_id) DO UPDATE SET
            keys_json = excluded.keys_json,
            updated_at = excluded.updated_at
        ''',
        (keep_tg, json.dumps(merged, ensure_ascii=False), utc_now_iso()),
    )
