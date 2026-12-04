"""Фоновое сканирование мультиаккаунтов по HWID и Telegram-алерты."""
from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set
from zoneinfo import ZoneInfo

from loguru import logger

from app_config import app_conf

DEFAULT_TASK_INTERVAL_MIN = 10
DEFAULT_TASK_MIN_ACCOUNTS = 2
DEFAULT_TASK_TOLERANCE = 1.5

_TASK_SETTING_KEYS = {
    'enabled': 'hwid_control_task_enabled',
    'interval_min': 'hwid_control_task_interval_min',
    'min_accounts': 'hwid_control_task_min_accounts',
    'tolerance': 'hwid_control_task_tolerance',
    'trial_abuse_only': 'hwid_control_task_trial_abuse_only',
    'include_blocked': 'hwid_control_task_include_blocked',
    'ignore_hwids': 'hwid_control_task_ignore_hwids',
    'notify_tg_ids': 'hwid_control_task_notify_tg_ids',
}

_MSK = ZoneInfo('Europe/Moscow')
_scheduler_ref: Any = None

_task_state: Dict[str, Any] = {
    'running': False,
    'last_run_at': None,
    'last_run_ok': None,
    'last_violators_count': 0,
    'last_notified_count': 0,
    'last_error': None,
    'last_duration_sec': None,
}


def bind_hwid_control_scheduler(scheduler: Any) -> None:
    global _scheduler_ref
    _scheduler_ref = scheduler


def _parse_bool_setting(raw: Any, *, default: bool = False) -> bool:
    if raw is None:
        return default
    return str(raw).strip().lower() in ('1', 'true', 'yes', 'on')


def _parse_tg_ids_csv(raw: Any) -> Set[int]:
    out: Set[int] = set()
    if raw is None:
        return out
    for part in re.split(r'[,;\s]+', str(raw).strip()):
        p = part.strip()
        if p.isdigit():
            out.add(int(p))
    return out


def _parse_hwids_csv(raw: Any) -> Set[str]:
    out: Set[str] = set()
    if raw is None:
        return out
    for part in re.split(r'[,;\s]+', str(raw).strip()):
        p = part.strip().lower()
        if p and p not in ('-', '—'):
            out.add(p)
    return out


def _normalize_hwid(hwid: str) -> str:
    return (hwid or '').strip().lower()


def _format_bytes_short(n: int) -> str:
    n = int(n or 0)
    if n <= 0:
        return '0 Б'
    units = ['Б', 'КБ', 'МБ', 'ГБ', 'ТБ']
    i = 0
    val = float(n)
    while val >= 1024 and i < len(units) - 1:
        val /= 1024
        i += 1
    if i >= 3:
        s = f'{val:.2f}'
    elif i >= 2:
        s = f'{val:.1f}'
    else:
        s = str(int(round(val)))
    return f'{s} {units[i]}'


def _format_created_at_msk(raw: str) -> str:
    if not raw or not str(raw).strip():
        return '—'
    try:
        dt = datetime.fromisoformat(str(raw).replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(_MSK).strftime('%d.%m.%Y %H:%M')
    except Exception:
        return str(raw).strip()


async def ensure_hwid_control_task_settings() -> None:
    from web_admin.async_db import async_execute_db

    defaults = [
        (_TASK_SETTING_KEYS['enabled'], '0', 'HWID Control задача: включена (1/0)'),
        (_TASK_SETTING_KEYS['interval_min'], str(DEFAULT_TASK_INTERVAL_MIN),
         'HWID Control задача: интервал сканирования (мин, 5–20)'),
        (_TASK_SETTING_KEYS['min_accounts'], str(DEFAULT_TASK_MIN_ACCOUNTS),
         'HWID Control задача: мин. аккаунтов на HWID'),
        (_TASK_SETTING_KEYS['tolerance'], str(DEFAULT_TASK_TOLERANCE),
         'HWID Control задача: коэффициент превышения'),
        (_TASK_SETTING_KEYS['trial_abuse_only'], '1',
         'HWID Control задача: только триал абуз (без успешных оплат)'),
        (_TASK_SETTING_KEYS['include_blocked'], '0',
         'HWID Control задача: учитывать заблокированных клиентов (is_blocked)'),
        (_TASK_SETTING_KEYS['ignore_hwids'], '',
         'HWID Control задача: HWID через запятую — игнорировать'),
        (_TASK_SETTING_KEYS['notify_tg_ids'], '',
         'HWID Control задача: TG ID через запятую — уведомлять'),
    ]
    for key, value, desc in defaults:
        await async_execute_db(
            'INSERT OR IGNORE INTO settings (key, value, description) VALUES (?, ?, ?)',
            (key, value, desc),
        )


async def load_hwid_control_task_settings() -> Dict[str, Any]:
    await app_conf.load_settings()
    await ensure_hwid_control_task_settings()
    await app_conf.load_settings()

    def _int(key: str, default: int, lo: int, hi: int) -> int:
        try:
            return max(lo, min(int(float(app_conf.get(key, default) or default)), hi))
        except (TypeError, ValueError):
            return default

    def _float(key: str, default: float) -> float:
        try:
            val = float(app_conf.get(key, default) or default)
            return max(1.0, min(val, 10.0))
        except (TypeError, ValueError):
            return default

    return {
        'enabled': _parse_bool_setting(app_conf.get(_TASK_SETTING_KEYS['enabled'], '0')),
        'interval_min': _int(_TASK_SETTING_KEYS['interval_min'], DEFAULT_TASK_INTERVAL_MIN, 5, 20),
        'min_accounts': _int(_TASK_SETTING_KEYS['min_accounts'], DEFAULT_TASK_MIN_ACCOUNTS, 2, 50),
        'tolerance': _float(_TASK_SETTING_KEYS['tolerance'], DEFAULT_TASK_TOLERANCE),
        'trial_abuse_only': _parse_bool_setting(
            app_conf.get(_TASK_SETTING_KEYS['trial_abuse_only'], '1'), default=True,
        ),
        'include_blocked': _parse_bool_setting(
            app_conf.get(_TASK_SETTING_KEYS['include_blocked'], '0'), default=False,
        ),
        'ignore_hwids': str(app_conf.get(_TASK_SETTING_KEYS['ignore_hwids'], '') or '').strip(),
        'notify_tg_ids': str(app_conf.get(_TASK_SETTING_KEYS['notify_tg_ids'], '') or '').strip(),
    }


async def save_hwid_control_task_settings(
    *,
    enabled: bool,
    interval_min: int,
    min_accounts: int,
    tolerance: float,
    trial_abuse_only: bool,
    include_blocked: bool,
    ignore_hwids: str,
    notify_tg_ids: str,
) -> Dict[str, Any]:
    from web_admin.async_db import async_execute_db

    await ensure_hwid_control_task_settings()
    interval_min = max(5, min(int(interval_min), 20))
    min_accounts = max(2, min(int(min_accounts), 50))
    tolerance = max(1.0, min(float(tolerance), 10.0))
    ignore_hwids = str(ignore_hwids or '').strip()
    notify_tg_ids = str(notify_tg_ids or '').strip()

    updates = (
        (_TASK_SETTING_KEYS['enabled'], '1' if enabled else '0'),
        (_TASK_SETTING_KEYS['interval_min'], str(interval_min)),
        (_TASK_SETTING_KEYS['min_accounts'], str(min_accounts)),
        (_TASK_SETTING_KEYS['tolerance'], str(tolerance)),
        (_TASK_SETTING_KEYS['trial_abuse_only'], '1' if trial_abuse_only else '0'),
        (_TASK_SETTING_KEYS['include_blocked'], '1' if include_blocked else '0'),
        (_TASK_SETTING_KEYS['ignore_hwids'], ignore_hwids),
        (_TASK_SETTING_KEYS['notify_tg_ids'], notify_tg_ids),
    )
    for key, val in updates:
        await async_execute_db(
            'UPDATE settings SET value = ? WHERE key = ?',
            (val, key),
        )
    await app_conf.load_settings()
    await sync_hwid_control_task_scheduler(_scheduler_ref)
    return await load_hwid_control_task_settings()


def get_hwid_control_task_status() -> Dict[str, Any]:
    out = dict(_task_state)
    job = None
    if _scheduler_ref is not None:
        try:
            job = _scheduler_ref.get_job('hwid_control_task')
        except Exception:
            job = None
    if job is not None:
        out['next_run_at'] = job.next_run_time.isoformat() if job.next_run_time else None
        out['scheduler_paused'] = bool(
            getattr(job, 'next_run_time', None) is None and not _task_state.get('running')
        )
    else:
        out['next_run_at'] = None
        out['scheduler_paused'] = True
    return out


async def run_hwid_control_scan(
    *,
    min_accounts: int = DEFAULT_TASK_MIN_ACCOUNTS,
    tolerance: float = DEFAULT_TASK_TOLERANCE,
    trial_abuse_only: bool = True,
    include_blocked_users: bool = False,
    ignore_hwids: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    """Скан devices.db: HWID с превышением числа аккаунтов."""
    from web_admin.core.hwid_control_accounts import (
        enrich_hwid_clients,
        hwid_has_active_account,
        is_hwid_violation,
        normalize_hwid_scan_params,
    )
    from devices.database import get_blocked_hwid_set, get_hwids_multi_accounts, init_database
    from web_admin.async_db import async_query_db, get_table_columns_cached

    t0 = time.time()
    min_accounts, tolerance, threshold = normalize_hwid_scan_params(min_accounts, tolerance)
    ignore_set = ignore_hwids or set()

    try:
        await init_database()
        multi_data = await get_hwids_multi_accounts(min_accounts)
        if not multi_data:
            return {
                'ok': True,
                'violators': [],
                'hwids_checked': 0,
                'duration_sec': round(time.time() - t0, 1),
            }

        blocklist_set = await get_blocked_hwid_set([
            str(item.get('hwid') or '') for item in multi_data if item.get('hwid')
        ])

        uuids: Set[str] = set()
        for item in multi_data:
            for client in item.get('clients') or []:
                uuid_val = client.get('uuid')
                if uuid_val:
                    uuids.add(uuid_val)

        column_names = await get_table_columns_cached('users')
        has_is_blocked = 'is_blocked' in column_names
        blocked_col = ', COALESCE(is_blocked, 0) AS is_blocked' if has_is_blocked else ', 0 AS is_blocked'
        traffic_cols = ''
        if 'total_bytes' in column_names:
            traffic_cols += ', COALESCE(total_bytes, 0) AS total_bytes'
        else:
            traffic_cols += ', 0 AS total_bytes'
        if 'total_total_bytes' in column_names:
            traffic_cols += ', COALESCE(total_total_bytes, 0) AS total_total_bytes'
        else:
            traffic_cols += ', 0 AS total_total_bytes'

        users_by_uuid: Dict[str, Dict[str, Any]] = {}
        if uuids:
            placeholders = ','.join(['?'] * len(uuids))
            users_data = await async_query_db(
                f"""SELECT telegram_id, username, xui_client_email, xui_client_uuid,
                           REDACTED_CONFIG_VALUE_end_date, is_trial_used, created_at
                           {blocked_col} {traffic_cols}
                    FROM users WHERE xui_client_uuid IN ({placeholders})""",
                tuple(uuids),
            ) or []
            for user in users_data:
                if not isinstance(user, dict):
                    user = dict(user)
                uk = user.get('xui_client_uuid')
                if uk:
                    users_by_uuid[uk] = user

        telegram_ids = {
            int(u['telegram_id'])
            for u in users_by_uuid.values()
            if u.get('telegram_id') is not None and not bool(u.get('is_blocked', 0))
        }
        paid_telegram_ids: Set[int] = set()
        if telegram_ids:
            tid_placeholders = ','.join(['?'] * len(telegram_ids))
            paid_rows = await async_query_db(
                f"""
                SELECT DISTINCT telegram_id
                FROM payments
                WHERE status = 'succeeded' AND telegram_id IN ({tid_placeholders})
                """,
                tuple(telegram_ids),
            ) or []
            for row in paid_rows:
                if not isinstance(row, dict):
                    row = dict(row)
                tid = row.get('telegram_id')
                if tid is not None:
                    try:
                        paid_telegram_ids.add(int(tid))
                    except (TypeError, ValueError):
                        pass


        violators: List[Dict[str, Any]] = []
        for item in multi_data:
            hwid_val = str(item.get('hwid') or '').strip()
            hwid_key = _normalize_hwid(hwid_val)
            if not hwid_key or hwid_key in ignore_set or hwid_key in blocklist_set:
                continue

            accounts_out = enrich_hwid_clients(
                item.get('clients') or [],
                users_by_uuid,
                paid_telegram_ids,
                include_blocked=include_blocked_users,
                include_orphans=False,
                extra_user_fields={
                    'created_at': 'created_at',
                    'today_bytes': 'total_bytes',
                    'total_bytes_all': 'total_total_bytes',
                },
            )
            # total_bytes — числа, не строки из users
            for acc in accounts_out:
                acc['today_bytes'] = int(acc.get('today_bytes') or 0)
                acc['total_bytes_all'] = int(acc.get('total_bytes_all') or 0)

            account_count = len(accounts_out)
            # Все истекли — не нарушение. Есть живой + истёкшие — порог по всем (абуз новых аккаунтов).
            if not hwid_has_active_account(accounts_out):
                continue
            if not is_hwid_violation(account_count, min_accounts, tolerance):
                continue

            has_any_payment = any(a.get('has_payment') for a in accounts_out)
            if trial_abuse_only and has_any_payment:
                continue

            total_bytes_all = sum(int(a.get('total_bytes_all') or 0) for a in accounts_out)
            today_bytes = sum(int(a.get('today_bytes') or 0) for a in accounts_out)
            created_dates = [a.get('created_at') for a in accounts_out if a.get('created_at')]
            earliest_created = min(created_dates) if created_dates else ''

            violators.append({
                'hwid': hwid_val,
                'account_count': account_count,
                'min_accounts': min_accounts,
                'tolerance': tolerance,
                'threshold': round(threshold, 2),
                'accounts': accounts_out,
                'telegram_ids': [
                    int(a['telegram_id']) for a in accounts_out
                    if a.get('telegram_id') is not None
                ],
                'total_bytes_all': total_bytes_all,
                'today_bytes': today_bytes,
                'earliest_created_at': earliest_created,
                'has_any_payment': has_any_payment,
                'trial_abuse': not has_any_payment,
            })

        violators.sort(key=lambda x: (-x['account_count'], x.get('hwid') or ''))
        duration = round(time.time() - t0, 1)
        logger.info(
            f"[HWID_CONTROL] scan done: checked={len(multi_data)}, "
            f"violators={len(violators)}, duration={duration}s"
        )
        return {
            'ok': True,
            'violators': violators,
            'hwids_checked': len(multi_data),
            'duration_sec': duration,
            'min_accounts': min_accounts,
            'tolerance': tolerance,
            'threshold': round(threshold, 2),
        }
    except Exception as e:
        logger.error(f"[HWID_CONTROL] scan error: {type(e).__name__}: {e}", exc_info=True)
        return {
            'ok': False,
            'error': str(e),
            'message': str(e),
            'violators': [],
            'hwids_checked': 0,
            'duration_sec': round(time.time() - t0, 1),
        }


def _build_hwid_alert_message(v: Dict[str, Any]) -> str:
    hwid = str(v.get('hwid') or '').strip()
    hwid_line = f'<code>{hwid}</code>' if hwid else '—'
    tg_lines: List[str] = []
    for acc in v.get('accounts') or []:
        tid = acc.get('telegram_id')
        if tid is None:
            continue
        uname = str(acc.get('username') or '').strip().lstrip('@')
        line = f'<code>{tid}</code>'
        if uname:
            line += f' · @{uname}'
        tg_lines.append(line)
    if not tg_lines:
        for tid in v.get('telegram_ids') or []:
            tg_lines.append(f'<code>{tid}</code>')
    tg_block = '\n'.join(tg_lines) if tg_lines else '—'
    reg = _format_created_at_msk(v.get('earliest_created_at') or '')
    total_b = _format_bytes_short(int(v.get('total_bytes_all') or 0))
    account_count = int(v.get('account_count') or 0)
    trial_note = ''
    if v.get('trial_abuse'):
        trial_note = '\n🏷 <b>Триал абуз</b> — успешных оплат нет'

    parts = [
        '⚠️ <b>HWID Нарушение</b>',
        '',
        '👤 <b>TG ID:</b>',
        tg_block,
        '',
        f'📱 <b>HWID устройства:</b> {hwid_line}',
        f'📅 <b>Дата регистрации:</b> {reg}',
        f'🙎‍♂️ <b>Аккаунтов в нарушении:</b> {account_count}',
        f'📊 <b>Трафик общий ALL:</b> {total_b}',
    ]
    if trial_note:
        parts.append(trial_note)
    return '\n'.join(parts)


async def _notify_hwid_control_violators(
    violators: List[Dict[str, Any]],
) -> tuple[int, Set[str]]:
    if not violators:
        return 0, set()
    from web_admin.core.notify_bot import has_recipients, send_notify

    if not await has_recipients('hwid'):
        logger.warning('[HWID_CONTROL] бот уведомлений не готов — алерты пропущены')
        return 0, set()

    sent = 0
    notified_hwids: Set[str] = set()
    for v in violators:
        hwid_key = _normalize_hwid(v.get('hwid') or '')
        if not hwid_key:
            continue
        msg = _build_hwid_alert_message(v)
        try:
            n = await send_notify('hwid', msg)
        except Exception as e:
            logger.error(f"[HWID_CONTROL] notify hwid={hwid_key[:16]}: {e}")
            n = 0
        if n:
            sent += n
            notified_hwids.add(hwid_key)
    return sent, notified_hwids


async def run_hwid_control_task_tick() -> None:
    """Периодический тик фоновой задачи HWID Control."""
    from src.rwa_admin import connected as _rwa_admin_connected
    if _rwa_admin_connected():
        return  # контроль ведёт Remnawave Admin
    if _task_state.get('running'):
        logger.debug('[HWID_CONTROL] task tick skipped — already running')
        return

    task_cfg = await load_hwid_control_task_settings()
    if not task_cfg.get('enabled'):
        return

    from web_admin.core.hwid_control_journal import (
        get_already_journaled_hwids,
        new_run_id,
        save_task_run_journal,
        split_violators_by_cooldown,
    )

    _task_state['running'] = True
    t0 = time.time()
    started_at = datetime.now(timezone.utc).isoformat()
    run_id = new_run_id()
    scan_result: Optional[Dict[str, Any]] = None
    all_violators: List[Dict[str, Any]] = []
    new_violators: List[Dict[str, Any]] = []
    skipped_violators: List[Dict[str, Any]] = []
    notified = 0
    notified_hwids: Set[str] = set()
    run_ok = False
    run_error: Optional[str] = None

    try:
        ignore_hwids = _parse_hwids_csv(task_cfg.get('ignore_hwids'))
        result = await run_hwid_control_scan(
            min_accounts=int(task_cfg['min_accounts']),
            tolerance=float(task_cfg['tolerance']),
            trial_abuse_only=bool(task_cfg.get('trial_abuse_only')),
            include_blocked_users=bool(task_cfg.get('include_blocked')),
            ignore_hwids=ignore_hwids,
        )
        scan_result = result
        _task_state['last_run_at'] = started_at
        _task_state['last_duration_sec'] = round(time.time() - t0, 1)

        if not result.get('ok'):
            run_error = result.get('message') or result.get('error') or 'scan_failed'
            _task_state['last_run_ok'] = False
            _task_state['last_error'] = run_error
            _task_state['last_violators_count'] = 0
            logger.warning(f"[HWID_CONTROL] task scan failed: {run_error}")
            return

        run_ok = True
        _task_state['last_run_ok'] = True
        _task_state['last_error'] = None
        all_violators = result.get('violators') or []

        hwid_keys = [_normalize_hwid(v.get('hwid') or '') for v in all_violators]
        journaled_hwids = await get_already_journaled_hwids(hwid_keys)
        new_violators, skipped_violators = split_violators_by_cooldown(
            all_violators, journaled_hwids,
        )

        _task_state['last_violators_count'] = len(all_violators)
        notified, notified_hwids = await _notify_hwid_control_violators(
            new_violators,
        )
        _task_state['last_notified_count'] = notified
        logger.info(
            f"[HWID_CONTROL] task done: found={len(all_violators)}, new={len(new_violators)}, "
            f"already_in_journal={len(skipped_violators)}, notified={notified}, "
            f"duration={_task_state['last_duration_sec']}s"
        )
    except Exception as e:
        run_error = str(e)
        _task_state['last_run_at'] = started_at
        _task_state['last_run_ok'] = False
        _task_state['last_error'] = run_error
        logger.error(f"[HWID_CONTROL] task tick error: {type(e).__name__}: {e}", exc_info=True)
    finally:
        finished_at = datetime.now(timezone.utc).isoformat()
        duration_sec = round(time.time() - t0, 1)
        try:
            await save_task_run_journal(
                run_id=run_id,
                started_at=started_at,
                finished_at=finished_at,
                duration_sec=duration_sec,
                ok=run_ok,
                error_message=run_error,
                scan_result=scan_result,
                task_settings=task_cfg,
                all_violators=all_violators,
                new_violators=new_violators,
                skipped_violators=skipped_violators,
                notified_count=notified,
                notified_hwids=notified_hwids,
            )
        except Exception as je:
            logger.error(f"[HWID_CONTROL] journal save failed: {type(je).__name__}: {je}")
        _task_state['running'] = False


async def sync_hwid_control_task_scheduler(scheduler: Any) -> None:
    if scheduler is None:
        return
    try:
        from apscheduler.triggers.interval import IntervalTrigger
    except ImportError:
        logger.warning('[HWID_CONTROL] APScheduler недоступен — фоновая задача не настроена')
        return

    settings = await load_hwid_control_task_settings()
    job_id = 'hwid_control_task'
    job = scheduler.get_job(job_id)
    interval = int(settings.get('interval_min') or DEFAULT_TASK_INTERVAL_MIN)

    if not settings.get('enabled'):
        if job is not None:
            try:
                scheduler.pause_job(job_id)
            except Exception as e:
                logger.warning(f"[HWID_CONTROL] pause job: {e}")
        logger.info('[HWID_CONTROL] фоновая задача выключена')
        return

    trigger = IntervalTrigger(minutes=interval)
    if job is None:
        scheduler.add_job(
            run_hwid_control_task_tick,
            trigger,
            id=job_id,
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
    else:
        scheduler.reschedule_job(job_id, trigger=trigger)
        try:
            scheduler.resume_job(job_id)
        except Exception:
            pass
    logger.info(f'[HWID_CONTROL] фоновая задача: interval={interval} min')
