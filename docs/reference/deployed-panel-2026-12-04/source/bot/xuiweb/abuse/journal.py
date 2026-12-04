"""Журнал срабатываний абуза триала по HWID.

Одна запись на HWID: повторные обновления подписки не пишут дубль.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Sequence

_log = logging.getLogger('xuiweb.abuse.journal')

TABLE = 'trial_hwid_abuse_log'
DEFAULT_LIMIT = 80
MAX_LIMIT = 200


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _db_path() -> str:
    from config import DATABASE_NAME
    return DATABASE_NAME


def _hwid_key(hwid: str) -> str:
    return (hwid or '').strip().lower()


def _search_blob(hwid: str, accounts: Sequence[dict[str, Any]]) -> str:
    parts = [_hwid_key(hwid), (hwid or '').strip()]
    for acc in accounts:
        parts.append(str(acc.get('telegram_id') or ''))
        parts.append(str(acc.get('uuid') or '').strip())
        parts.append(str(acc.get('username') or '').strip())
    return ' '.join(p for p in parts if p).lower()


async def _connect_rw():
    import aiosqlite

    conn = await aiosqlite.connect(_db_path(), timeout=30)
    await conn.execute('PRAGMA journal_mode=WAL;')
    await conn.execute('PRAGMA busy_timeout=30000;')
    await conn.execute('PRAGMA foreign_keys=ON;')
    return conn


async def ensure_trial_hwid_abuse_log_schema() -> None:
    conn = await _connect_rw()
    try:
        await conn.execute(
            f'''
            CREATE TABLE IF NOT EXISTS {TABLE} (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                hwid TEXT NOT NULL,
                hwid_key TEXT NOT NULL UNIQUE,
                account_count INTEGER NOT NULL DEFAULT 0,
                threshold INTEGER,
                window_days INTEGER,
                accounts_json TEXT NOT NULL DEFAULT '[]',
                search_text TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            )
            '''
        )
        await conn.execute(
            f'CREATE INDEX IF NOT EXISTS idx_trial_abuse_log_created ON {TABLE}(created_at)'
        )
        await conn.commit()
    finally:
        await conn.close()


async def record_trial_hwid_abuse_hit(
    *,
    hwid: str,
    accounts: Sequence[dict[str, Any]],
    threshold: int,
    window_days: int,
) -> bool:
    """Пишет снимок, если этого HWID ещё нет в журнале. True — вставлена новая строка."""
    key = _hwid_key(hwid)
    if not key:
        return False
    snapshot = []
    for acc in accounts or []:
        tid = acc.get('telegram_id')
        try:
            telegram_id = int(tid) if tid is not None else 0
        except (TypeError, ValueError):
            telegram_id = 0
        snapshot.append({
            'telegram_id': telegram_id or None,
            'username': str(acc.get('username') or '').strip(),
            'uuid': str(acc.get('uuid') or '').strip(),
            'created_at': str(acc.get('created_at') or '').strip(),
        })
    payload = json.dumps(snapshot, ensure_ascii=False)
    search_text = _search_blob(hwid, snapshot)
    now = _utc_now_iso()
    await ensure_trial_hwid_abuse_log_schema()
    conn = await _connect_rw()
    try:
        cursor = await conn.execute(
            f'SELECT 1 FROM {TABLE} WHERE hwid_key = ? LIMIT 1',
            (key,),
        )
        if await cursor.fetchone():
            return False
        cursor = await conn.execute(
            f'''
            INSERT OR IGNORE INTO {TABLE} (
                hwid, hwid_key, account_count, threshold, window_days,
                accounts_json, search_text, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ''',
            (
                (hwid or '').strip(),
                key,
                len(snapshot),
                int(threshold or 0),
                int(window_days or 0),
                payload,
                search_text,
                now,
            ),
        )
        await conn.commit()
        inserted = bool(cursor.rowcount)
        if inserted:
            _log.info(
                '[trial-hwid-abuse] journal hwid=%s… accounts=%s',
                key[:16],
                len(snapshot),
            )
        return inserted
    except Exception as e:
        _log.warning('trial hwid abuse journal write failed: %s', e)
        return False
    finally:
        await conn.close()


def _parse_accounts(raw: Any) -> List[dict[str, Any]]:
    if isinstance(raw, list):
        return raw
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return []
    return data if isinstance(data, list) else []


async def list_trial_hwid_abuse_log(
    *,
    search: str = '',
    limit: int = DEFAULT_LIMIT,
) -> Dict[str, Any]:
    await ensure_trial_hwid_abuse_log_schema()
    limit = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))
    q = (search or '').strip().lower()
    conn = await _connect_rw()
    conn.row_factory = None
    try:
        if q:
            like = f'%{q}%'
            cursor = await conn.execute(
                f'''
                SELECT COUNT(*) FROM {TABLE}
                WHERE search_text LIKE ? OR LOWER(hwid) LIKE ? OR hwid_key LIKE ?
                ''',
                (like, like, like),
            )
            total = int((await cursor.fetchone())[0] or 0)
            cursor = await conn.execute(
                f'''
                SELECT hwid, account_count, threshold, window_days,
                       accounts_json, created_at
                FROM {TABLE}
                WHERE search_text LIKE ? OR LOWER(hwid) LIKE ? OR hwid_key LIKE ?
                ORDER BY datetime(created_at) DESC, id DESC
                LIMIT ?
                ''',
                (like, like, like, limit),
            )
        else:
            cursor = await conn.execute(f'SELECT COUNT(*) FROM {TABLE}')
            total = int((await cursor.fetchone())[0] or 0)
            cursor = await conn.execute(
                f'''
                SELECT hwid, account_count, threshold, window_days,
                       accounts_json, created_at
                FROM {TABLE}
                ORDER BY datetime(created_at) DESC, id DESC
                LIMIT ?
                ''',
                (limit,),
            )
        rows = await cursor.fetchall()
    finally:
        await conn.close()

    items = []
    for row in rows:
        items.append({
            'hwid': row[0],
            'account_count': int(row[1] or 0),
            'threshold': int(row[2] or 0),
            'window_days': int(row[3] or 0),
            'accounts': _parse_accounts(row[4]),
            'created_at': row[5],
        })
    return {'items': items, 'total': total, 'limit': limit, 'search': search}


async def purge_trial_hwid_abuse_log() -> int:
    await ensure_trial_hwid_abuse_log_schema()
    conn = await _connect_rw()
    try:
        cursor = await conn.execute(f'DELETE FROM {TABLE}')
        await conn.commit()
        deleted = int(cursor.rowcount or 0)
        _log.info('trial hwid abuse journal purged deleted=%s', deleted)
        return deleted
    finally:
        await conn.close()
