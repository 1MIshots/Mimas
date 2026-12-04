"""Журнал фоновых проверок IP Control.

Повторный алерт по telegram_id не шлётся 12 часов после последней записи.
Если спустя 12 часов клиент снова нарушает лимит, пишем новую строку и шлём уведомление.
Полная очистка журнала разрешает уведомление сразу.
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


async def ensure_ip_control_journal_schema() -> None:
    from web_admin.async_db import async_execute_db

    await async_execute_db(
        '''
        CREATE TABLE IF NOT EXISTS ip_control_task_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL UNIQUE,
            source TEXT NOT NULL DEFAULT 'task',
            started_at TEXT NOT NULL,
            finished_at TEXT,
            duration_sec REAL,
            ok INTEGER NOT NULL DEFAULT 0,
            error_message TEXT,
            nodes_ok INTEGER DEFAULT 0,
            nodes_total INTEGER DEFAULT 0,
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
        CREATE TABLE IF NOT EXISTS ip_control_journal_violators (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL,
            telegram_id INTEGER NOT NULL,
            username TEXT,
            limit_ip INTEGER,
            active_ips INTEGER,
            active_ips_raw INTEGER,
            tolerance REAL,
            today_bytes INTEGER DEFAULT 0,
            total_bytes_all INTEGER DEFAULT 0,
            user_created_at TEXT,
            ips_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'new',
            notified INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )
        '''
    )
    await async_execute_db(
        'CREATE INDEX IF NOT EXISTS idx_ipc_journal_run ON ip_control_journal_violators(run_id)'
    )
    await async_execute_db(
        'CREATE INDEX IF NOT EXISTS idx_ipc_journal_tid ON ip_control_journal_violators(telegram_id)'
    )
    await async_execute_db(
        'CREATE INDEX IF NOT EXISTS idx_ipc_journal_created ON ip_control_journal_violators(created_at)'
    )
    await async_execute_db(
        '''
        CREATE TABLE IF NOT EXISTS ip_control_violator_cooldown (
            telegram_id INTEGER PRIMARY KEY,
            run_id TEXT,
            checked_at TEXT NOT NULL,
            cooldown_until TEXT NOT NULL
        )
        '''
    )
    await async_execute_db(
        'CREATE INDEX IF NOT EXISTS idx_ipc_cooldown_until ON ip_control_violator_cooldown(cooldown_until)'
    )


def new_run_id() -> str:
    return secrets.token_hex(12)


def _cooldown_until_iso(from_dt: Optional[datetime] = None) -> str:
    base = from_dt or datetime.now(timezone.utc)
    if base.tzinfo is None:
        base = base.replace(tzinfo=timezone.utc)
    return (base + timedelta(hours=COOLDOWN_HOURS)).astimezone(timezone.utc).isoformat()


def _parse_utc(raw: Any) -> Optional[datetime]:
    text = str(raw or '').strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _within_alert_cooldown(created_at: Any, *, now: Optional[datetime] = None) -> bool:
    """True, если с этой записи журнала ещё не прошло 12 часов."""
    dt = _parse_utc(created_at)
    if dt is None:
        return False
    base = now or datetime.now(timezone.utc)
    if base.tzinfo is None:
        base = base.replace(tzinfo=timezone.utc)
    return dt >= base.astimezone(timezone.utc) - timedelta(hours=COOLDOWN_HOURS)


async def get_already_journaled_telegram_ids(tg_ids: Optional[List[int]] = None) -> Set[int]:
    """TG ID, по которым алерт уже был меньше 12 часов назад."""
    from web_admin.async_db import async_query_db

    await ensure_ip_control_journal_schema()
    ids = [int(t) for t in (tg_ids or []) if t is not None]
    if not ids:
        return set()
    placeholders = ','.join('?' * len(ids))
    rows = await async_query_db(
        f'''
        SELECT telegram_id, MAX(created_at) AS last_at
        FROM ip_control_journal_violators
        WHERE telegram_id IN ({placeholders})
        GROUP BY telegram_id
        ''',
        tuple(ids),
    ) or []
    out: Set[int] = set()
    for row in rows:
        if isinstance(row, dict):
            tid = row.get('telegram_id')
            last_at = row.get('last_at')
        else:
            tid = row[0]
            last_at = row[1] if len(row) > 1 else None
        if tid is not None and _within_alert_cooldown(last_at):
            out.add(int(tid))
    return out


async def get_active_cooldown_telegram_ids(tg_ids: Optional[List[int]] = None) -> Set[int]:
    """TG ID внутри окна 12 часов после последнего алерта."""
    return await get_already_journaled_telegram_ids(tg_ids)


def split_violators_by_cooldown(
    violators: List[Dict[str, Any]],
    cooldown_ids: Set[int],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    new_list: List[Dict[str, Any]] = []
    skipped_list: List[Dict[str, Any]] = []
    for v in violators or []:
        tid = v.get('telegram_id')
        if tid is None:
            continue
        if int(tid) in cooldown_ids:
            skipped_list.append(v)
        else:
            new_list.append(v)
    return new_list, skipped_list


def _violator_ips_json(v: Dict[str, Any]) -> str:
    ips = []
    for item in v.get('ips') or []:
        if not isinstance(item, dict):
            continue
        ips.append({
            'ip': item.get('ip') or '',
            'last_seen': item.get('last_seen') or '',
            'last_seen_utc': item.get('last_seen_utc') or '',
        })
    return json.dumps(ips, ensure_ascii=False)


async def set_violators_cooldown(
    violators: List[Dict[str, Any]],
    *,
    run_id: str,
) -> None:
    """Совместимость: таблица cooldown больше не используется для алертов."""
    from web_admin.async_db import async_execute_db

    if not violators:
        return
    await ensure_ip_control_journal_schema()
    now = utc_now_iso()
    until = _cooldown_until_iso()
    for v in violators:
        tid = v.get('telegram_id')
        if tid is None:
            continue
        await async_execute_db(
            '''
            INSERT INTO ip_control_violator_cooldown (telegram_id, run_id, checked_at, cooldown_until)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(telegram_id) DO UPDATE SET
                run_id = excluded.run_id,
                checked_at = excluded.checked_at,
                cooldown_until = excluded.cooldown_until
            ''',
            (int(tid), run_id, now, until),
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
    notified_tg_ids: Set[int],
) -> None:
    if not new_violators:
        return

    from web_admin.async_db import async_execute_db, async_query_db

    await ensure_ip_control_journal_schema()
    nodes_ok = int((scan_result or {}).get('nodes_ok') or 0)
    nodes_total = int((scan_result or {}).get('nodes_total') or 0)
    settings_json = json.dumps(task_settings or {}, ensure_ascii=False, sort_keys=True)

    await async_execute_db(
        '''
        INSERT INTO ip_control_task_runs (
            run_id, source, started_at, finished_at, duration_sec, ok, error_message,
            nodes_ok, nodes_total, violators_found, violators_new, violators_skipped,
            notified_count, settings_json
        ) VALUES (?, 'task', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''',
        (
            run_id,
            started_at,
            finished_at,
            duration_sec,
            1 if ok else 0,
            error_message or '',
            nodes_ok,
            nodes_total,
            len(new_violators),
            len(new_violators),
            len(skipped_violators),
            notified_count,
            settings_json,
        ),
    )

    now = utc_now_iso()

    async def _insert_row(v: Dict[str, Any], *, status: str, notified: bool) -> None:
        tid = v.get('telegram_id')
        if tid is None:
            return
        last = await async_query_db(
            '''
            SELECT created_at FROM ip_control_journal_violators
            WHERE telegram_id = ?
            ORDER BY created_at DESC
            LIMIT 1
            ''',
            (int(tid),),
            one=True,
        )
        last_at = None
        if isinstance(last, dict):
            last_at = last.get('created_at')
        elif last:
            last_at = last[0]
        if _within_alert_cooldown(last_at):
            return
        await async_execute_db(
            '''
            INSERT INTO ip_control_journal_violators (
                run_id, telegram_id, username, limit_ip, active_ips, active_ips_raw,
                tolerance, today_bytes, total_bytes_all, user_created_at, ips_json,
                status, notified, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''',
            (
                run_id,
                int(tid),
                str(v.get('username') or '').strip(),
                int(v.get('limit_ip') or 0),
                int(v.get('active_ips') or 0),
                int(v.get('active_ips_raw') or v.get('active_ips') or 0),
                float(v.get('tolerance') or 0),
                int(v.get('today_bytes') or 0),
                int(v.get('total_bytes_all') or 0),
                str(v.get('created_at') or ''),
                _violator_ips_json(v),
                status,
                1 if notified else 0,
                now,
            ),
        )

    for v in new_violators:
        tid = v.get('telegram_id')
        was_notified = tid is not None and int(tid) in notified_tg_ids
        await _insert_row(v, status='new', notified=was_notified)


async def list_journal_runs(
    *,
    page: int = 1,
    limit: int = JOURNAL_DEFAULT_LIMIT,
    telegram_id: Optional[int] = None,
) -> Dict[str, Any]:
    from web_admin.async_db import async_query_db

    await ensure_ip_control_journal_schema()
    page = max(1, int(page))
    limit = max(1, min(int(limit), 100))
    offset = (page - 1) * limit

    where = ['COALESCE(violators_found, 0) > 0']
    args: List[Any] = []
    if telegram_id is not None:
        where.append(
            'run_id IN (SELECT DISTINCT run_id FROM ip_control_journal_violators WHERE telegram_id = ?)'
        )
        args.append(int(telegram_id))
    where_sql = ' WHERE ' + ' AND '.join(where)

    total_row = await async_query_db(
        f'SELECT COUNT(*) AS cnt FROM ip_control_task_runs{where_sql}',
        tuple(args),
        one=True,
    )
    total = int((total_row or {}).get('cnt') or 0)

    rows = await async_query_db(
        f'''
        SELECT run_id, source, started_at, finished_at, duration_sec, ok, error_message,
               nodes_ok, nodes_total, violators_found, violators_new, violators_skipped,
               notified_count
        FROM ip_control_task_runs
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
            'nodes_ok': row.get('nodes_ok'),
            'nodes_total': row.get('nodes_total'),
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
        'telegram_id': telegram_id,
    }


async def get_journal_run(
    run_id: str,
    *,
    telegram_id: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    from web_admin.async_db import async_query_db

    await ensure_ip_control_journal_schema()
    run = await async_query_db(
        '''
        SELECT run_id, source, started_at, finished_at, duration_sec, ok, error_message,
               nodes_ok, nodes_total, violators_found, violators_new, violators_skipped,
               notified_count, settings_json
        FROM ip_control_task_runs
        WHERE run_id = ? AND COALESCE(violators_found, 0) > 0
        ''',
        (run_id,),
        one=True,
    )
    if not run:
        return None

    v_args: List[Any] = [run_id]
    v_where = 'WHERE run_id = ?'
    if telegram_id is not None:
        v_where += ' AND telegram_id = ?'
        v_args.append(int(telegram_id))

    violators = await async_query_db(
        f'''
        SELECT telegram_id, username, limit_ip, active_ips, active_ips_raw, tolerance,
               today_bytes, total_bytes_all, user_created_at, ips_json, status, notified, created_at
        FROM ip_control_journal_violators
        {v_where}
        ORDER BY status ASC, active_ips DESC, telegram_id ASC
        ''',
        tuple(v_args),
    ) or []

    vlist = []
    for row in violators:
        if not isinstance(row, dict):
            continue
        ips_raw = row.get('ips_json') or '[]'
        try:
            ips = json.loads(ips_raw) if isinstance(ips_raw, str) else []
        except json.JSONDecodeError:
            ips = []
        vlist.append({
            'telegram_id': row.get('telegram_id'),
            'username': row.get('username') or '',
            'limit_ip': row.get('limit_ip'),
            'active_ips': row.get('active_ips'),
            'active_ips_raw': row.get('active_ips_raw'),
            'tolerance': row.get('tolerance'),
            'today_bytes': row.get('today_bytes'),
            'total_bytes_all': row.get('total_bytes_all'),
            'user_created_at': row.get('user_created_at') or '',
            'ips': ips,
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
            'nodes_ok': run.get('nodes_ok'),
            'nodes_total': run.get('nodes_total'),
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

    await ensure_ip_control_journal_schema()
    mode = (mode or '').strip().lower()
    if mode not in ('all', 'keep_24h'):
        raise ValueError('invalid_mode')

    deleted_cooldown = 0
    deleted_empty_runs = await async_execute_db(
        'DELETE FROM ip_control_task_runs WHERE COALESCE(violators_found, 0) = 0',
        (),
    )
    if mode == 'all':
        deleted_violators = await async_execute_db(
            'DELETE FROM ip_control_journal_violators',
            (),
        )
        deleted_runs = await async_execute_db(
            'DELETE FROM ip_control_task_runs',
            (),
        )
        deleted_cooldown = await async_execute_db(
            'DELETE FROM ip_control_violator_cooldown',
            (),
        )
    else:
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        now = utc_now_iso()
        deleted_violators = await async_execute_db(
            '''
            DELETE FROM ip_control_journal_violators
            WHERE run_id IN (
                SELECT run_id FROM ip_control_task_runs WHERE started_at < ?
            )
            ''',
            (cutoff,),
        )
        deleted_runs = await async_execute_db(
            'DELETE FROM ip_control_task_runs WHERE started_at < ?',
            (cutoff,),
        )
        deleted_cooldown = await async_execute_db(
            'DELETE FROM ip_control_violator_cooldown WHERE cooldown_until <= ?',
            (now,),
        )

    logger.info(
        f'ip_control journal purge mode={mode} runs={deleted_runs} '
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
