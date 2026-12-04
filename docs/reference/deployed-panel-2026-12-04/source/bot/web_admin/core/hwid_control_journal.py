"""Журнал фоновых проверок HWID Control.

Повторный алерт по HWID не шлётся, пока запись есть в журнале.
Очистка журнала снова разрешает уведомления.
"""
from __future__ import annotations

import json
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from loguru import logger

from db_helpers import utc_now_iso

COOLDOWN_HOURS = 12
JOURNAL_DEFAULT_LIMIT = 30


async def ensure_hwid_control_journal_schema() -> None:
    from web_admin.async_db import async_execute_db

    await async_execute_db(
        '''
        CREATE TABLE IF NOT EXISTS hwid_control_task_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL UNIQUE,
            source TEXT NOT NULL DEFAULT 'task',
            started_at TEXT NOT NULL,
            finished_at TEXT,
            duration_sec REAL,
            ok INTEGER NOT NULL DEFAULT 0,
            error_message TEXT,
            hwids_checked INTEGER DEFAULT 0,
            violators_found INTEGER DEFAULT 0,
            violators_new INTEGER DEFAULT 0,
            violators_skipped INTEGER DEFAULT 0,
            notified_count INTEGER DEFAULT 0,
            settings_json TEXT
        )
        '''
    )
    await async_execute_db(
        '''
        CREATE TABLE IF NOT EXISTS hwid_control_journal_violators (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL,
            hwid TEXT NOT NULL,
            account_count INTEGER DEFAULT 0,
            min_accounts INTEGER DEFAULT 0,
            tolerance REAL,
            total_bytes_all INTEGER DEFAULT 0,
            today_bytes INTEGER DEFAULT 0,
            earliest_created_at TEXT,
            accounts_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'new',
            notified INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )
        '''
    )
    await async_execute_db(
        'CREATE INDEX IF NOT EXISTS idx_hwc_journal_run ON hwid_control_journal_violators(run_id)'
    )
    await async_execute_db(
        'CREATE INDEX IF NOT EXISTS idx_hwc_journal_hwid ON hwid_control_journal_violators(hwid)'
    )
    await async_execute_db(
        'CREATE INDEX IF NOT EXISTS idx_hwc_journal_created ON hwid_control_journal_violators(created_at)'
    )
    await async_execute_db(
        '''
        CREATE TABLE IF NOT EXISTS hwid_control_violator_cooldown (
            hwid TEXT PRIMARY KEY,
            run_id TEXT,
            checked_at TEXT NOT NULL,
            cooldown_until TEXT NOT NULL
        )
        '''
    )
    await async_execute_db(
        'CREATE INDEX IF NOT EXISTS idx_hwc_cooldown_until ON hwid_control_violator_cooldown(cooldown_until)'
    )


def new_run_id() -> str:
    return secrets.token_hex(12)


def _normalize_hwid_key(hwid: str) -> str:
    return (hwid or '').strip().lower()


def _cooldown_until_iso(from_dt: Optional[datetime] = None) -> str:
    base = from_dt or datetime.now(timezone.utc)
    if base.tzinfo is None:
        base = base.replace(tzinfo=timezone.utc)
    return (base + timedelta(hours=COOLDOWN_HOURS)).astimezone(timezone.utc).isoformat()


async def get_already_journaled_hwids(hwids: Optional[List[str]] = None) -> Set[str]:
    """HWID, которые уже есть в журнале алертов — повторно не пишем и не уведомляем."""
    from web_admin.async_db import async_query_db

    await ensure_hwid_control_journal_schema()
    keys = [_normalize_hwid_key(h) for h in (hwids or []) if _normalize_hwid_key(h)]
    if not keys:
        return set()
    placeholders = ','.join('?' * len(keys))
    rows = await async_query_db(
        f'''
        SELECT DISTINCT LOWER(TRIM(hwid)) AS hwid
        FROM hwid_control_journal_violators
        WHERE LOWER(TRIM(hwid)) IN ({placeholders})
        ''',
        tuple(keys),
    ) or []
    return {_normalize_hwid_key(r.get('hwid') if isinstance(r, dict) else r[0]) for r in rows}


async def get_active_cooldown_hwids(hwids: Optional[List[str]] = None) -> Set[str]:
    """Совместимость: раньше cooldown 12 ч. Теперь источник — журнал алертов."""
    return await get_already_journaled_hwids(hwids)


def split_violators_by_cooldown(
    violators: List[Dict[str, Any]],
    cooldown_hwids: Set[str],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    new_list: List[Dict[str, Any]] = []
    skipped_list: List[Dict[str, Any]] = []
    for v in violators or []:
        key = _normalize_hwid_key(v.get('hwid') or '')
        if not key:
            continue
        if key in cooldown_hwids:
            skipped_list.append(v)
        else:
            new_list.append(v)
    return new_list, skipped_list


def _violator_accounts_json(v: Dict[str, Any]) -> str:
    accounts = v.get('accounts') or []
    try:
        return json.dumps(accounts, ensure_ascii=False)
    except Exception:
        return '[]'


async def set_violators_cooldown(
    violators: List[Dict[str, Any]],
    *,
    run_id: str,
) -> None:
    """Поставить cooldown 12 ч для новых нарушений по HWID."""
    from web_admin.async_db import async_execute_db

    if not violators:
        return
    await ensure_hwid_control_journal_schema()
    now = utc_now_iso()
    until = _cooldown_until_iso()
    for v in violators:
        hwid = str(v.get('hwid') or '').strip()
        if not hwid:
            continue
        await async_execute_db(
            '''
            INSERT INTO hwid_control_violator_cooldown (hwid, run_id, checked_at, cooldown_until)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(hwid) DO UPDATE SET
                run_id = excluded.run_id,
                checked_at = excluded.checked_at,
                cooldown_until = excluded.cooldown_until
            ''',
            (hwid, run_id, now, until),
        )


async def save_task_run_journal(
    *,
    run_id: str,
    started_at: str,
    finished_at: str,
    duration_sec: float,
    ok: bool,
    error_message: Optional[str],
    scan_result: Optional[Dict[str, Any]],
    task_settings: Dict[str, Any],
    all_violators: List[Dict[str, Any]],
    new_violators: List[Dict[str, Any]],
    skipped_violators: List[Dict[str, Any]],
    notified_count: int,
    notified_hwids: Set[str],
) -> None:
    if not new_violators:
        return

    from web_admin.async_db import async_execute_db, async_query_db

    await ensure_hwid_control_journal_schema()
    hwids_checked = int((scan_result or {}).get('hwids_checked') or 0)
    settings_json = json.dumps(task_settings or {}, ensure_ascii=False, sort_keys=True)

    await async_execute_db(
        '''
        INSERT INTO hwid_control_task_runs (
            run_id, source, started_at, finished_at, duration_sec, ok, error_message,
            hwids_checked, violators_found, violators_new, violators_skipped,
            notified_count, settings_json
        ) VALUES (?, 'task', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''',
        (
            run_id,
            started_at,
            finished_at,
            duration_sec,
            1 if ok else 0,
            error_message or '',
            hwids_checked,
            len(new_violators),
            len(new_violators),
            0,
            notified_count,
            settings_json,
        ),
    )

    now = utc_now_iso()

    async def _insert_row(v: Dict[str, Any], *, status: str, notified: bool) -> None:
        hwid = str(v.get('hwid') or '').strip()
        if not hwid:
            return
        exists = await async_query_db(
            '''
            SELECT 1 AS ok FROM hwid_control_journal_violators
            WHERE LOWER(TRIM(hwid)) = ?
            LIMIT 1
            ''',
            (_normalize_hwid_key(hwid),),
            one=True,
        )
        if exists:
            return
        await async_execute_db(
            '''
            INSERT INTO hwid_control_journal_violators (
                run_id, hwid, account_count, min_accounts, tolerance,
                total_bytes_all, today_bytes, earliest_created_at, accounts_json,
                status, notified, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''',
            (
                run_id,
                hwid,
                int(v.get('account_count') or 0),
                int(v.get('min_accounts') or 0),
                float(v.get('tolerance') or 0),
                int(v.get('total_bytes_all') or 0),
                int(v.get('today_bytes') or 0),
                str(v.get('earliest_created_at') or ''),
                _violator_accounts_json(v),
                status,
                1 if notified else 0,
                now,
            ),
        )

    for v in new_violators:
        key = _normalize_hwid_key(v.get('hwid') or '')
        was_notified = key in notified_hwids
        await _insert_row(v, status='new', notified=was_notified)


async def list_journal_runs(
    *,
    page: int = 1,
    limit: int = JOURNAL_DEFAULT_LIMIT,
    hwid: Optional[str] = None,
) -> Dict[str, Any]:
    from web_admin.async_db import async_query_db

    await ensure_hwid_control_journal_schema()
    page = max(1, int(page))
    limit = max(1, min(int(limit), 100))
    offset = (page - 1) * limit

    where = ['COALESCE(violators_found, 0) > 0']
    args: List[Any] = []
    if hwid:
        q = _normalize_hwid_key(hwid)
        needle = str(hwid).strip()
        where.append(
            'run_id IN (SELECT DISTINCT run_id FROM hwid_control_journal_violators '
            'WHERE LOWER(TRIM(hwid)) LIKE ? OR accounts_json LIKE ?)'
        )
        args.append(f'%{q}%')
        args.append(f'%{needle}%')

    where_sql = ' WHERE ' + ' AND '.join(where)
    total_row = await async_query_db(
        f'SELECT COUNT(*) AS cnt FROM hwid_control_task_runs{where_sql}',
        tuple(args),
        one=True,
    )
    total = int((total_row or {}).get('cnt') or 0)

    rows = await async_query_db(
        f'''
        SELECT run_id, source, started_at, finished_at, duration_sec, ok, error_message,
               hwids_checked, violators_found, violators_new, violators_skipped, notified_count
        FROM hwid_control_task_runs
        {where_sql}
        ORDER BY datetime(started_at) DESC, id DESC
        LIMIT ? OFFSET ?
        ''',
        (*args, limit, offset),
    ) or []

    items = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        items.append({
            'run_id': row.get('run_id'),
            'source': row.get('source') or 'task',
            'started_at': row.get('started_at'),
            'finished_at': row.get('finished_at'),
            'duration_sec': row.get('duration_sec'),
            'ok': bool(row.get('ok')),
            'error_message': row.get('error_message') or '',
            'hwids_checked': row.get('hwids_checked'),
            'violators_found': row.get('violators_found'),
            'violators_new': row.get('violators_new'),
            'violators_skipped': row.get('violators_skipped'),
            'notified_count': row.get('notified_count'),
        })

    return {
        'ok': True,
        'page': page,
        'limit': limit,
        'total': total,
        'pages': max(1, (total + limit - 1) // limit) if total else 1,
        'items': items,
        'hwid': hwid,
    }


async def get_journal_run(
    run_id: str,
    *,
    hwid: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    from web_admin.async_db import async_query_db

    await ensure_hwid_control_journal_schema()
    run = await async_query_db(
        '''
        SELECT run_id, source, started_at, finished_at, duration_sec, ok, error_message,
               hwids_checked, violators_found, violators_new, violators_skipped,
               notified_count, settings_json
        FROM hwid_control_task_runs
        WHERE run_id = ? AND COALESCE(violators_found, 0) > 0
        ''',
        (run_id,),
        one=True,
    )
    if not run:
        return None

    v_args: List[Any] = [run_id]
    v_where = 'WHERE run_id = ?'
    if hwid:
        needle = str(hwid).strip()
        v_where += ' AND (LOWER(TRIM(hwid)) LIKE ? OR accounts_json LIKE ?)'
        v_args.append(f'%{_normalize_hwid_key(hwid)}%')
        v_args.append(f'%{needle}%')

    violators = await async_query_db(
        f'''
        SELECT hwid, account_count, min_accounts, tolerance, total_bytes_all, today_bytes,
               earliest_created_at, accounts_json, status, notified, created_at
        FROM hwid_control_journal_violators
        {v_where}
        ORDER BY status ASC, account_count DESC, hwid ASC
        ''',
        tuple(v_args),
    ) or []

    vlist = []
    for row in violators:
        if not isinstance(row, dict):
            continue
        raw = row.get('accounts_json') or '[]'
        try:
            accounts = json.loads(raw) if isinstance(raw, str) else []
        except json.JSONDecodeError:
            accounts = []
        vlist.append({
            'hwid': row.get('hwid'),
            'account_count': row.get('account_count'),
            'min_accounts': row.get('min_accounts'),
            'tolerance': row.get('tolerance'),
            'total_bytes_all': row.get('total_bytes_all'),
            'today_bytes': row.get('today_bytes'),
            'earliest_created_at': row.get('earliest_created_at') or '',
            'accounts': accounts,
            'status': row.get('status') or 'new',
            'notified': bool(row.get('notified')),
            'created_at': row.get('created_at'),
        })

    settings = {}
    try:
        settings = json.loads(run.get('settings_json') or '{}')
    except json.JSONDecodeError:
        settings = {}

    return {
        'ok': True,
        'run': {
            'run_id': run.get('run_id'),
            'source': run.get('source') or 'task',
            'started_at': run.get('started_at'),
            'finished_at': run.get('finished_at'),
            'duration_sec': run.get('duration_sec'),
            'ok': bool(run.get('ok')),
            'error_message': run.get('error_message') or '',
            'hwids_checked': run.get('hwids_checked'),
            'violators_found': run.get('violators_found'),
            'violators_new': run.get('violators_new'),
            'violators_skipped': run.get('violators_skipped'),
            'notified_count': run.get('notified_count'),
            'settings': settings,
            'violators': vlist,
        },
    }


async def purge_journal(*, mode: str) -> Dict[str, Any]:
    """Очистка журнала: all — полностью; keep_24h — старше 24 ч."""
    from web_admin.async_db import async_execute_db

    await ensure_hwid_control_journal_schema()
    mode = (mode or '').strip().lower()
    if mode not in ('all', 'keep_24h'):
        raise ValueError('invalid_mode')

    deleted_cooldown = 0
    deleted_empty_runs = await async_execute_db(
        'DELETE FROM hwid_control_task_runs WHERE COALESCE(violators_found, 0) = 0',
        (),
    )
    if mode == 'all':
        deleted_violators = await async_execute_db(
            'DELETE FROM hwid_control_journal_violators', (),
        )
        deleted_runs = await async_execute_db(
            'DELETE FROM hwid_control_task_runs', (),
        )
        deleted_cooldown = await async_execute_db(
            'DELETE FROM hwid_control_violator_cooldown', (),
        )
    else:
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        now = utc_now_iso()
        deleted_violators = await async_execute_db(
            '''
            DELETE FROM hwid_control_journal_violators
            WHERE run_id IN (
                SELECT run_id FROM hwid_control_task_runs WHERE started_at < ?
            )
            ''',
            (cutoff,),
        )
        deleted_runs = await async_execute_db(
            'DELETE FROM hwid_control_task_runs WHERE started_at < ?',
            (cutoff,),
        )
        deleted_cooldown = await async_execute_db(
            'DELETE FROM hwid_control_violator_cooldown WHERE cooldown_until <= ?',
            (now,),
        )

    logger.info(
        f'hwid_control journal purge mode={mode} runs={deleted_runs} '
        f'violators={deleted_violators} cooldown={deleted_cooldown} empty={deleted_empty_runs}'
    )
    return {
        'ok': True,
        'mode': mode,
        'deleted_runs': int(deleted_runs or 0),
        'deleted_violators': int(deleted_violators or 0),
        'deleted_cooldown': int(deleted_cooldown or 0),
        'deleted_empty_runs': int(deleted_empty_runs or 0),
    }
