"""Traffic Control: суточный трафик из users и уведомления в бот.

Порог считается как ГБ на 1 устройство × limit_ip.
Журнал по каждому виду живёт 24 часа с момента записи (UTC), затем клиент снова проверяется.
Отключение — только disable в Remnawave по remnawave_user_id, без блокировки в боте.
"""
from __future__ import annotations

import html
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from web_admin.async_db import async_execute_db, async_query_db

logger = logging.getLogger(__name__)

KIND_ANOMALY = 'anomaly'
KIND_DISABLE = 'disable'
COOLDOWN_HOURS = 24
DEFAULT_INTERVAL_MIN = 12
MIN_INTERVAL_MIN = 5
MAX_INTERVAL_MIN = 20
DEFAULT_ANOMALY_GB = 100
DEFAULT_DISABLE_GB = 200
MIN_GB = 1
MAX_GB = 100000
JOURNAL_LIMIT = 200
JOB_ID = 'traffic_control'
NOTIFY_TOPIC = 'traffic'
_GIB = 1024 ** 3

SETTING_ENABLED = 'traffic_control_enabled'
SETTING_INTERVAL = 'traffic_control_interval_min'
SETTING_ANOMALY_ON = 'traffic_control_anomaly_enabled'
SETTING_ANOMALY_GB = 'traffic_control_anomaly_gb'
SETTING_DISABLE_ON = 'traffic_control_disable_enabled'
SETTING_DISABLE_GB = 'traffic_control_disable_gb'
SETTING_IGNORE_TG = 'traffic_control_ignore_tg_ids'

_scheduler_ref: Any = None
_task_state: dict[str, Any] = {
    'running': False,
    'last_run_at': None,
    'last_run_ok': None,
    'last_checked': 0,
    'last_anomaly': 0,
    'last_disabled': 0,
    'last_error': None,
}


def bind_traffic_control_scheduler(scheduler: Any) -> None:
    global _scheduler_ref
    _scheduler_ref = scheduler


def _parse_bool(raw: Any, *, default: bool = False) -> bool:
    if raw is None:
        return default
    return str(raw).strip().lower() in ('1', 'true', 'yes', 'on')


def _parse_tg_ids_csv(raw: Any) -> set[int]:
    out: set[int] = set()
    if raw is None:
        return out
    for part in re.split(r'[,;\s]+', str(raw).strip()):
        if part.isdigit():
            out.add(int(part))
    return out


def _normalize_tg_ids_csv(raw: Any) -> str:
    return ', '.join(str(n) for n in sorted(_parse_tg_ids_csv(raw)))


def _clamp_int(raw: Any, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(int(float(raw)), hi))
    except (TypeError, ValueError):
        return default


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_iso(dt: datetime | None = None) -> str:
    return (dt or _utc_now()).astimezone(timezone.utc).isoformat()


def _parse_iso(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def format_utc_label(raw: str | None) -> str:
    dt = _parse_iso(raw)
    if dt is None:
        return '—'
    return dt.strftime('%d.%m.%Y %H:%M UTC')


def format_bytes(num: int) -> str:
    n = float(num or 0)
    if n <= 0:
        return '0 B'
    units = ['B', 'KB', 'MB', 'GB', 'TB', 'PB']
    i = 0
    while n >= 1024 and i < len(units) - 1:
        n /= 1024
        i += 1
    digits = 2 if i >= 3 else (1 if i >= 2 else 0)
    return f'{n:.{digits}f} {units[i]}'


def _display_name(row: dict) -> str:
    name = (row.get('username') or '').strip()
    if not name:
        name = (row.get('real_username') or '').strip().lstrip('@')
    if not name:
        name = str(row.get('telegram_id') or '')
    return name or 'без имени'


async def ensure_traffic_control_schema() -> None:
    await async_execute_db(
        '''
        CREATE TABLE IF NOT EXISTS traffic_control_journal (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            telegram_id INTEGER NOT NULL,
            kind TEXT NOT NULL,
            display_name TEXT,
            daily_bytes INTEGER NOT NULL DEFAULT 0,
            lifetime_bytes INTEGER NOT NULL DEFAULT 0,
            limit_ip INTEGER NOT NULL DEFAULT 0,
            threshold_bytes INTEGER NOT NULL DEFAULT 0,
            detected_at TEXT NOT NULL
        )
        '''
    )
    await async_execute_db(
        'CREATE INDEX IF NOT EXISTS idx_traffic_control_user_kind '
        'ON traffic_control_journal(telegram_id, kind, detected_at)'
    )
    await async_execute_db(
        'CREATE INDEX IF NOT EXISTS idx_traffic_control_detected '
        'ON traffic_control_journal(detected_at)'
    )


async def ensure_traffic_control_settings() -> None:
    defaults = (
        (SETTING_ENABLED, '0', 'Traffic Control: задача включена (0/1)'),
        (SETTING_INTERVAL, str(DEFAULT_INTERVAL_MIN),
         'Traffic Control: интервал проверки (мин, 5–20)'),
        (SETTING_ANOMALY_ON, '0', 'Traffic Control: предупреждение об аномалии (0/1)'),
        (SETTING_ANOMALY_GB, str(DEFAULT_ANOMALY_GB),
         'Traffic Control: порог аномалии, ГБ на 1 устройство в сутки'),
        (SETTING_DISABLE_ON, '0', 'Traffic Control: отключение по порогу (0/1)'),
        (SETTING_DISABLE_GB, str(DEFAULT_DISABLE_GB),
         'Traffic Control: порог отключения, ГБ на 1 устройство в сутки'),
        (SETTING_IGNORE_TG, '',
         'Traffic Control: TG ID через запятую — не проверять'),
    )
    for key, value, desc in defaults:
        await async_execute_db(
            'INSERT OR IGNORE INTO settings (key, value, description) VALUES (?, ?, ?)',
            (key, value, desc),
        )


async def load_traffic_control_settings() -> dict[str, Any]:
    from app_config import app_conf

    await ensure_traffic_control_settings()
    await app_conf.load_settings()
    return {
        'enabled': _parse_bool(app_conf.get(SETTING_ENABLED, '0')),
        'interval_min': _clamp_int(
            app_conf.get(SETTING_INTERVAL, DEFAULT_INTERVAL_MIN),
            DEFAULT_INTERVAL_MIN, MIN_INTERVAL_MIN, MAX_INTERVAL_MIN,
        ),
        'anomaly_enabled': _parse_bool(app_conf.get(SETTING_ANOMALY_ON, '0')),
        'anomaly_gb': _clamp_int(
            app_conf.get(SETTING_ANOMALY_GB, DEFAULT_ANOMALY_GB),
            DEFAULT_ANOMALY_GB, MIN_GB, MAX_GB,
        ),
        'disable_enabled': _parse_bool(app_conf.get(SETTING_DISABLE_ON, '0')),
        'disable_gb': _clamp_int(
            app_conf.get(SETTING_DISABLE_GB, DEFAULT_DISABLE_GB),
            DEFAULT_DISABLE_GB, MIN_GB, MAX_GB,
        ),
        'ignore_tg_ids': _normalize_tg_ids_csv(app_conf.get(SETTING_IGNORE_TG, '')),
    }


async def save_traffic_control_settings(
    *,
    enabled: bool | None = None,
    interval_min: int | None = None,
    anomaly_enabled: bool | None = None,
    anomaly_gb: int | None = None,
    disable_enabled: bool | None = None,
    disable_gb: int | None = None,
    ignore_tg_ids: str | None = None,
) -> dict[str, Any]:
    from app_config import app_conf

    current = await load_traffic_control_settings()
    if enabled is not None:
        current['enabled'] = bool(enabled)
    if interval_min is not None:
        current['interval_min'] = _clamp_int(
            interval_min, DEFAULT_INTERVAL_MIN, MIN_INTERVAL_MIN, MAX_INTERVAL_MIN,
        )
    if anomaly_enabled is not None:
        current['anomaly_enabled'] = bool(anomaly_enabled)
    if anomaly_gb is not None:
        current['anomaly_gb'] = _clamp_int(anomaly_gb, DEFAULT_ANOMALY_GB, MIN_GB, MAX_GB)
    if disable_enabled is not None:
        current['disable_enabled'] = bool(disable_enabled)
    if disable_gb is not None:
        current['disable_gb'] = _clamp_int(disable_gb, DEFAULT_DISABLE_GB, MIN_GB, MAX_GB)
    if ignore_tg_ids is not None:
        current['ignore_tg_ids'] = _normalize_tg_ids_csv(ignore_tg_ids)

    updates = (
        (SETTING_ENABLED, '1' if current['enabled'] else '0'),
        (SETTING_INTERVAL, str(current['interval_min'])),
        (SETTING_ANOMALY_ON, '1' if current['anomaly_enabled'] else '0'),
        (SETTING_ANOMALY_GB, str(current['anomaly_gb'])),
        (SETTING_DISABLE_ON, '1' if current['disable_enabled'] else '0'),
        (SETTING_DISABLE_GB, str(current['disable_gb'])),
        (SETTING_IGNORE_TG, current['ignore_tg_ids']),
    )
    for key, val in updates:
        await async_execute_db(
            'INSERT INTO settings (key, value) VALUES (?, ?) '
            'ON CONFLICT(key) DO UPDATE SET value = excluded.value',
            (key, val),
        )
    await app_conf.load_settings()
    await sync_traffic_control_scheduler(_scheduler_ref)
    return current


def get_traffic_control_status() -> dict[str, Any]:
    out = dict(_task_state)
    job = None
    if _scheduler_ref is not None:
        try:
            job = _scheduler_ref.get_job(JOB_ID)
        except Exception:
            job = None
    if job is not None and job.next_run_time:
        out['next_run_at'] = job.next_run_time.isoformat()
    else:
        out['next_run_at'] = None
    return out


async def purge_traffic_control_journal() -> None:
    await ensure_traffic_control_schema()
    cutoff = _utc_iso(_utc_now() - timedelta(hours=COOLDOWN_HOURS))
    await async_execute_db(
        'DELETE FROM traffic_control_journal WHERE detected_at < ?',
        (cutoff,),
    )


async def list_traffic_control_journal(limit: int = JOURNAL_LIMIT) -> list[dict]:
    await ensure_traffic_control_schema()
    await purge_traffic_control_journal()
    lim = max(1, min(int(limit or JOURNAL_LIMIT), 500))
    rows = await async_query_db(
        'SELECT id, telegram_id, kind, display_name, daily_bytes, lifetime_bytes, '
        'limit_ip, threshold_bytes, detected_at '
        'FROM traffic_control_journal ORDER BY detected_at DESC, id DESC LIMIT ?',
        (lim,),
    )
    out = []
    for row in rows or []:
        item = dict(row)
        item['detected_label'] = format_utc_label(item.get('detected_at'))
        item['daily_label'] = format_bytes(int(item.get('daily_bytes') or 0))
        item['lifetime_label'] = format_bytes(int(item.get('lifetime_bytes') or 0))
        item['threshold_label'] = format_bytes(int(item.get('threshold_bytes') or 0))
        out.append(item)
    return out


async def _active_journal_keys() -> set[tuple[int, str]]:
    cutoff = _utc_iso(_utc_now() - timedelta(hours=COOLDOWN_HOURS))
    rows = await async_query_db(
        'SELECT telegram_id, kind FROM traffic_control_journal WHERE detected_at >= ?',
        (cutoff,),
    )
    keys: set[tuple[int, str]] = set()
    for row in rows or []:
        r = dict(row)
        try:
            tid = int(r.get('telegram_id') or 0)
        except (TypeError, ValueError):
            continue
        kind = (r.get('kind') or '').strip()
        if tid and kind:
            keys.add((tid, kind))
    return keys


async def _append_journal(row: dict, kind: str, threshold_bytes: int, detected_at: str) -> None:
    await async_execute_db(
        'INSERT INTO traffic_control_journal '
        '(telegram_id, kind, display_name, daily_bytes, lifetime_bytes, limit_ip, '
        'threshold_bytes, detected_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
        (
            int(row['telegram_id']),
            kind,
            _display_name(row),
            int(row.get('daily_bytes') or 0),
            int(row.get('lifetime_bytes') or 0),
            int(row.get('limit_ip') or 0),
            int(threshold_bytes),
            detected_at,
        ),
    )


def _threshold_bytes(gb_per_device: int, limit_ip: int) -> int:
    return int(gb_per_device) * int(limit_ip) * _GIB


def _build_message(row: dict, kind: str, threshold_bytes: int, detected_at: str) -> str:
    name = html.escape(_display_name(row))
    tid = html.escape(str(row.get('telegram_id') or ''))
    limit_ip = int(row.get('limit_ip') or 0)
    ts = format_utc_label(detected_at)
    daily = html.escape(format_bytes(int(row.get('daily_bytes') or 0)))
    lifetime = html.escape(format_bytes(int(row.get('lifetime_bytes') or 0)))
    threshold = html.escape(format_bytes(threshold_bytes))
    if kind == KIND_DISABLE:
        title = '🚫 <b>Превышен порог — отключение</b>'
        threshold_line = f'📏 Порог отключения: <b>{threshold}</b>'
        tail = (
            '\n🔴 Статус клиента в Remnawave изменён на <b>DISABLED</b>.\n'
            'В боте клиент <b>не заблокирован</b>.'
        )
    else:
        title = '⚠️ <b>Возможная аномалия</b>'
        threshold_line = f'📏 Порог предупреждения: <b>{threshold}</b>'
        tail = ''
    return '\n'.join([
        title,
        '',
        f'🕐 <b>{html.escape(ts)}</b>',
        '',
        f'👤 <b>{name}</b>',
        f'🆔 <code>{tid}</code>',
        f'📱 Лимит устройств: <b>{limit_ip}</b>',
        threshold_line,
        '',
        f'📈 За сутки: <b>{daily}</b>',
        f'📦 Общий: <b>{lifetime}</b>',
        tail,
    ]).strip()


async def _load_candidates(min_bytes: int) -> list[dict]:
    cols = await async_query_db('PRAGMA table_info(users)', ())
    names = {dict(c).get('name') for c in (cols or [])}
    needed = {'telegram_id', 'total_bytes', 'limit_ip'}
    if not needed.issubset(names):
        logger.warning('[TRAFFIC] в users нет total_bytes или limit_ip — пропуск')
        return []
    blocked_sql = 'AND COALESCE(is_blocked, 0) = 0' if 'is_blocked' in names else ''
    lifetime_sql = 'COALESCE(total_total_bytes, 0)' if 'total_total_bytes' in names else '0'
    rw_sql = 'remnawave_user_id' if 'remnawave_user_id' in names else 'NULL'
    username_sql = 'username' if 'username' in names else "''"
    real_sql = 'real_username' if 'real_username' in names else "''"
    rows = await async_query_db(
        f'''
        SELECT telegram_id, {username_sql} AS username, {real_sql} AS real_username,
               COALESCE(limit_ip, 0) AS limit_ip,
               COALESCE(total_bytes, 0) AS daily_bytes,
               {lifetime_sql} AS lifetime_bytes,
               {rw_sql} AS remnawave_user_id
        FROM users
        WHERE COALESCE(total_bytes, 0) >= ?
          AND COALESCE(limit_ip, 0) > 0
          {blocked_sql}
        ''',
        (int(min_bytes),),
    )
    return [dict(r) for r in (rows or [])]


async def _notify(text: str) -> int:
    from web_admin.core.notify_bot import send_notify
    return int(await send_notify(NOTIFY_TOPIC, text) or 0)


async def _disable_in_remnawave(remnawave_user_id: int) -> bool:
    from remnawave_manager import remnawave_manager_instance

    await remnawave_manager_instance._ensure_initialized()
    sdk = remnawave_manager_instance._sdk
    if sdk is None:
        return False
    await sdk.users.disable_user(int(remnawave_user_id))
    return True


async def _remnawave_ready() -> bool:
    from app_config import app_conf

    await app_conf.load_settings()
    if not _parse_bool(app_conf.get('remnawave_enabled', '0')):
        return False
    if not (app_conf.get('remnawave_base_url') or '').strip():
        return False
    if not (app_conf.get('remnawave_api_token') or '').strip():
        return False
    return True


async def poll_traffic_control() -> dict[str, int]:
    stats = {'checked': 0, 'anomaly': 0, 'disabled': 0, 'skipped': 0}
    settings = await load_traffic_control_settings()
    now_iso = _utc_iso()
    if not settings['enabled']:
        return stats
    if not settings['anomaly_enabled'] and not settings['disable_enabled']:
        _task_state['last_run_at'] = now_iso
        _task_state['last_run_ok'] = True
        _task_state['last_error'] = None
        return stats

    await ensure_traffic_control_schema()
    await purge_traffic_control_journal()

    floors = []
    if settings['anomaly_enabled']:
        floors.append(int(settings['anomaly_gb']) * _GIB)
    if settings['disable_enabled']:
        floors.append(int(settings['disable_gb']) * _GIB)
    min_bytes = min(floors) if floors else _GIB

    try:
        rows = await _load_candidates(min_bytes)
    except Exception as e:
        logger.warning(f'[TRAFFIC] чтение users: {e}')
        _task_state['last_error'] = str(e)[:300]
        _task_state['last_run_ok'] = False
        _task_state['last_run_at'] = now_iso
        return stats

    ignore_ids = _parse_tg_ids_csv(settings.get('ignore_tg_ids'))
    active = await _active_journal_keys()
    can_disable = settings['disable_enabled'] and await _remnawave_ready()
    if settings['disable_enabled'] and not can_disable:
        logger.warning('[TRAFFIC] порог отключения включён, но Remnawave не настроена — отключение пропущено')

    stats['checked'] = len(rows)
    for row in rows:
        try:
            tid = int(row.get('telegram_id') or 0)
            limit_ip = int(row.get('limit_ip') or 0)
            daily = int(row.get('daily_bytes') or 0)
        except (TypeError, ValueError):
            continue
        if tid <= 0 or limit_ip <= 0 or tid in ignore_ids:
            continue

        if settings['anomaly_enabled'] and (tid, KIND_ANOMALY) not in active:
            threshold = _threshold_bytes(settings['anomaly_gb'], limit_ip)
            if daily >= threshold:
                try:
                    sent = await _notify(_build_message(row, KIND_ANOMALY, threshold, now_iso))
                except Exception as e:
                    logger.warning(f'[TRAFFIC] аномалия {tid}: {e}')
                    sent = 0
                if sent:
                    await _append_journal(row, KIND_ANOMALY, threshold, now_iso)
                    active.add((tid, KIND_ANOMALY))
                    stats['anomaly'] += 1
                else:
                    stats['skipped'] += 1

        if can_disable and (tid, KIND_DISABLE) not in active:
            threshold = _threshold_bytes(settings['disable_gb'], limit_ip)
            if daily < threshold:
                continue
            rw_id = row.get('remnawave_user_id')
            try:
                rw_id = int(rw_id) if rw_id is not None and str(rw_id).strip() != '' else 0
            except (TypeError, ValueError):
                rw_id = 0
            if rw_id <= 0:
                logger.info('[TRAFFIC] %s без remnawave_user_id — отключение пропущено', tid)
                continue
            try:
                ok = await _disable_in_remnawave(rw_id)
            except Exception as e:
                logger.warning(f'[TRAFFIC] disable {tid}/{rw_id}: {e}')
                ok = False
            if not ok:
                continue
            try:
                await _notify(_build_message(row, KIND_DISABLE, threshold, now_iso))
            except Exception as e:
                logger.warning(f'[TRAFFIC] уведомление об отключении {tid}: {e}')
            await _append_journal(row, KIND_DISABLE, threshold, now_iso)
            active.add((tid, KIND_DISABLE))
            stats['disabled'] += 1

    _task_state['last_checked'] = stats['checked']
    _task_state['last_anomaly'] = stats['anomaly']
    _task_state['last_disabled'] = stats['disabled']
    _task_state['last_error'] = None
    _task_state['last_run_ok'] = True
    _task_state['last_run_at'] = now_iso
    logger.info(
        '[TRAFFIC] checked=%s anomaly=%s disabled=%s skipped=%s',
        stats['checked'], stats['anomaly'], stats['disabled'], stats['skipped'],
    )
    return stats


async def run_traffic_control_tick() -> None:
    from src.rwa_admin import connected as _rwa_admin_connected
    if _rwa_admin_connected():
        return  # контроль ведёт Remnawave Admin
    if _task_state.get('running'):
        return
    _task_state['running'] = True
    try:
        await poll_traffic_control()
    except Exception as e:
        logger.warning(f'[TRAFFIC] ошибка проверки: {e}')
        _task_state['last_error'] = str(e)[:300]
        _task_state['last_run_ok'] = False
        _task_state['last_run_at'] = _utc_iso()
    finally:
        _task_state['running'] = False


async def sync_traffic_control_scheduler(scheduler: Any) -> None:
    if scheduler is None:
        return
    try:
        from apscheduler.triggers.interval import IntervalTrigger
        from datetime import datetime as dt
    except ImportError:
        logger.warning('[TRAFFIC] APScheduler недоступен')
        return

    settings = await load_traffic_control_settings()
    job = scheduler.get_job(JOB_ID)
    interval = int(settings.get('interval_min') or DEFAULT_INTERVAL_MIN)

    if not settings.get('enabled'):
        if job is not None:
            try:
                scheduler.pause_job(JOB_ID)
            except Exception as e:
                logger.warning(f'[TRAFFIC] pause job: {e}')
        logger.info('[TRAFFIC] задача выключена')
        return

    trigger = IntervalTrigger(minutes=interval)
    next_run = dt.now() + timedelta(seconds=25)
    if job is None:
        scheduler.add_job(
            run_traffic_control_tick,
            trigger,
            id=JOB_ID,
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            next_run_time=next_run,
        )
        logger.info(f'[TRAFFIC] задача добавлена, интервал {interval} мин')
    else:
        try:
            scheduler.resume_job(JOB_ID)
        except Exception:
            pass
        scheduler.reschedule_job(JOB_ID, trigger=trigger)
        try:
            scheduler.modify_job(JOB_ID, next_run_time=dt.now() + timedelta(seconds=25))
        except Exception:
            pass
        logger.info(f'[TRAFFIC] задача перенастроена, интервал {interval} мин')
