"""Фоновая задача: автоотправка «Помощь клиенту» новым trial без подключения."""
from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import httpx
from loguru import logger

from app_config import app_conf
from db_helpers import utc_now_iso
from web_admin.core.client_help_sender import send_client_help_to_user

DEFAULT_TASK_INTERVAL_MIN = 5
DEFAULT_GRACE_MINUTES = 20
DEFAULT_REGISTRATION_HOURS = 1
DEFAULT_MAX_TRIAL_AGE_HOURS = 24

_TASK_SETTING_KEYS = {
    'enabled': 'trial_help_task_enabled',
    'interval_min': 'trial_help_task_interval_min',
    'grace_minutes': 'trial_help_grace_minutes',
    'registration_hours': 'trial_help_registration_hours',
    'max_trial_age_hours': 'trial_help_max_trial_age_hours',
}

_scheduler_ref: Any = None
_task_state: Dict[str, Any] = {
    'running': False,
    'last_run_at': None,
    'last_run_ok': None,
    'last_checked_count': 0,
    'last_sent_count': 0,
    'last_skipped_connected': 0,
    'last_error': None,
    'last_duration_sec': None,
}


def bind_trial_help_scheduler(scheduler: Any) -> None:
    global _scheduler_ref
    _scheduler_ref = scheduler


def _parse_bool_setting(raw: Any, *, default: bool = False) -> bool:
    if raw is None:
        return default
    return str(raw).strip().lower() in ('1', 'true', 'yes', 'on')


def _parse_int_setting(raw: Any, default: int, *, min_val: int, max_val: int) -> int:
    try:
        val = int(float(str(raw).strip()))
    except (TypeError, ValueError):
        val = default
    return max(min_val, min(max_val, val))


def _parse_iso_dt(raw: str | None) -> Optional[datetime]:
    if not raw or not str(raw).strip():
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def _resolve_sub_uuid(row: dict) -> str:
    return (row.get('xui_client_uuid') or row.get('remnawave_short_uuid') or '').strip()


def _xuiweb_base() -> str:
    return (
        os.getenv('XUIWEB_INTERNAL_URL')
        or app_conf.get('xuiweb_internal_url', '')
        or 'REDACTED_CONFIG_VALUE'
    ).rstrip('/')


async def ensure_trial_help_task_settings() -> None:
    from web_admin.async_db import async_execute_db

    defaults = [
        (_TASK_SETTING_KEYS['enabled'], '0', 'Trial help: задача включена (1/0)'),
        (_TASK_SETTING_KEYS['interval_min'], str(DEFAULT_TASK_INTERVAL_MIN),
         'Trial help: интервал проверки (мин)'),
        (_TASK_SETTING_KEYS['grace_minutes'], str(DEFAULT_GRACE_MINUTES),
         'Trial help: минут после trial до отправки помощи'),
        (_TASK_SETTING_KEYS['registration_hours'], str(DEFAULT_REGISTRATION_HOURS),
         'Trial help: окно регистрации (ч) — только недавние клиенты'),
        (_TASK_SETTING_KEYS['max_trial_age_hours'], str(DEFAULT_MAX_TRIAL_AGE_HOURS),
         'Trial help: макс. возраст trial (ч)'),
    ]
    for key, value, desc in defaults:
        await async_execute_db(
            "INSERT INTO settings (key, value, description) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO NOTHING",
            (key, value, desc),
        )


async def load_trial_help_task_settings() -> Dict[str, Any]:
    from web_admin.async_db import async_query_db

    await ensure_trial_help_task_settings()
    keys = list(_TASK_SETTING_KEYS.values())
    placeholders = ','.join('?' for _ in keys)
    rows = await async_query_db(
        f"SELECT key, value FROM settings WHERE key IN ({placeholders})",
        keys,
    )
    by_key = {r['key']: r.get('value') for r in (rows or [])}

    return {
        'enabled': _parse_bool_setting(by_key.get(_TASK_SETTING_KEYS['enabled']), default=False),
        'interval_min': _parse_int_setting(
            by_key.get(_TASK_SETTING_KEYS['interval_min']),
            DEFAULT_TASK_INTERVAL_MIN, min_val=1, max_val=60,
        ),
        'grace_minutes': _parse_int_setting(
            by_key.get(_TASK_SETTING_KEYS['grace_minutes']),
            DEFAULT_GRACE_MINUTES, min_val=5, max_val=120,
        ),
        'registration_hours': _parse_int_setting(
            by_key.get(_TASK_SETTING_KEYS['registration_hours']),
            DEFAULT_REGISTRATION_HOURS, min_val=1, max_val=48,
        ),
        'max_trial_age_hours': _parse_int_setting(
            by_key.get(_TASK_SETTING_KEYS['max_trial_age_hours']),
            DEFAULT_MAX_TRIAL_AGE_HOURS, min_val=1, max_val=72,
        ),
    }


async def save_trial_help_task_settings(
    *,
    enabled: bool,
    interval_min: int,
    grace_minutes: int,
    registration_hours: int,
    max_trial_age_hours: int,
) -> Dict[str, Any]:
    from web_admin.async_db import async_execute_db

    await ensure_trial_help_task_settings()
    pairs = [
        (_TASK_SETTING_KEYS['enabled'], '1' if enabled else '0'),
        (_TASK_SETTING_KEYS['interval_min'], str(interval_min)),
        (_TASK_SETTING_KEYS['grace_minutes'], str(grace_minutes)),
        (_TASK_SETTING_KEYS['registration_hours'], str(registration_hours)),
        (_TASK_SETTING_KEYS['max_trial_age_hours'], str(max_trial_age_hours)),
    ]
    for key, value in pairs:
        await async_execute_db(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
    await app_conf.load_settings()
    await sync_trial_help_task_scheduler(_scheduler_ref)
    return await load_trial_help_task_settings()


def get_trial_help_task_status() -> Dict[str, Any]:
    status = dict(_task_state)
    if _scheduler_ref is not None:
        try:
            job = _scheduler_ref.get_job('trial_help_task')
            if job and job.next_run_time:
                status['next_run_at'] = job.next_run_time.astimezone(timezone.utc).isoformat()
        except Exception:
            pass
    return status


def _device_counts_as_app_connection(dev: dict) -> bool:
    """Запись REDACTED_CONFIG_VALUE_access считается подключением приложения, не браузером."""
    hwid = (dev.get('hwid') or '').strip()
    if hwid and hwid != '-':
        return True

    app = (dev.get('app') or '').strip()
    if app and app != 'Браузер':
        return True

    ua = (dev.get('user_agent') or '').strip()
    if ua:
        try:
            from devices.database import _is_vpn_client_user_agent
            return _is_vpn_client_user_agent(ua)
        except Exception:
            pass
    return False


async def user_has_app_connection(uuid: str) -> bool:
    """True если в devices.db есть обращение из VPN-приложения (с HWID или без)."""
    if not uuid:
        return False
    url = f"{_xuiweb_base()}/devices/{uuid}/all"
    try:
        async with httpx.AsyncClient(timeout=8, verify=False) as client:
            resp = await client.get(url)
        if resp.status_code != 200:
            logger.warning(f"[TRIAL_HELP] xuiweb {resp.status_code} for uuid={uuid[:8]}…")
            return False
        data = resp.json()
        for dev in data.get('devices') or []:
            if _device_counts_as_app_connection(dev):
                return True
        return False
    except Exception as e:
        logger.warning(f"[TRIAL_HELP] devices check failed uuid={uuid[:8]}…: {e}")
        return False


async def _fetch_trial_help_candidates() -> List[dict]:
    from web_admin.async_db import async_query_db, get_table_columns_cached

    cfg = await load_trial_help_task_settings()
    now = datetime.now(timezone.utc)
    reg_cutoff = now - timedelta(hours=int(cfg['registration_hours']))
    trial_age_cutoff = now - timedelta(hours=int(cfg['max_trial_age_hours']))
    grace_cutoff = now - timedelta(minutes=int(cfg['grace_minutes']))

    cols = await get_table_columns_cached('users')
    has_blocked = 'is_blocked' in cols
    has_help_sent = 'trial_help_sent' in cols
    has_started = 'REDACTED_CONFIG_VALUE_started_at' in cols

    if not has_help_sent or not has_started:
        return []

    blocked_sql = 'AND COALESCE(is_blocked, 0) = 0' if has_blocked else ''
    rows = await async_query_db(
        f"""
        SELECT telegram_id, xui_client_uuid, remnawave_short_uuid,
               created_at, REDACTED_CONFIG_VALUE_started_at, COALESCE(trial_help_sent, 0) AS trial_help_sent
        FROM users
        WHERE COALESCE(trial_help_sent, 0) = 0
          AND COALESCE(is_trial_used, 0) = 1
          {blocked_sql}
          AND REDACTED_CONFIG_VALUE_started_at IS NOT NULL
          AND TRIM(REDACTED_CONFIG_VALUE_started_at) != ''
          AND (
              (xui_client_uuid IS NOT NULL AND TRIM(xui_client_uuid) != '')
              OR (remnawave_short_uuid IS NOT NULL AND TRIM(remnawave_short_uuid) != '')
          )
        """,
        (),
    ) or []

    out: List[dict] = []
    for row in rows:
        created = _parse_iso_dt(row.get('created_at'))
        started = _parse_iso_dt(row.get('REDACTED_CONFIG_VALUE_started_at'))
        if not created or not started:
            continue
        if created < reg_cutoff:
            continue
        if started < trial_age_cutoff:
            continue
        if started > grace_cutoff:
            continue
        uuid = _resolve_sub_uuid(row)
        if not uuid:
            continue
        out.append(dict(row))
    return out


async def run_trial_help_task_tick() -> None:
    if _task_state.get('running'):
        logger.debug('[TRIAL_HELP] tick skipped — already running')
        return

    cfg = await load_trial_help_task_settings()
    if not cfg.get('enabled'):
        return

    _task_state['running'] = True
    t0 = time.time()
    started_at = utc_now_iso()
    sent = 0
    skipped_connected = 0
    checked = 0

    try:
        candidates = await _fetch_trial_help_candidates()
        checked = len(candidates)
        from web_admin.async_db import async_execute_db

        for row in candidates:
            tid = int(row['telegram_id'])
            uuid = _resolve_sub_uuid(row)
            if await user_has_app_connection(uuid):
                skipped_connected += 1
                continue
            ok = await send_client_help_to_user(tid, uuid=uuid)
            if ok:
                await async_execute_db(
                    "UPDATE users SET trial_help_sent = 1 WHERE telegram_id = ?",
                    (tid,),
                )
                sent += 1
                logger.info(f"[TRIAL_HELP] help sent to {tid}")
            else:
                logger.warning(f"[TRIAL_HELP] help NOT sent to {tid}")

        _task_state['last_run_at'] = started_at
        _task_state['last_run_ok'] = True
        _task_state['last_error'] = None
        _task_state['last_checked_count'] = checked
        _task_state['last_sent_count'] = sent
        _task_state['last_skipped_connected'] = skipped_connected
        logger.info(
            f"[TRIAL_HELP] tick done: checked={checked}, sent={sent}, "
            f"skipped_connected={skipped_connected}"
        )
    except Exception as e:
        _task_state['last_run_at'] = started_at
        _task_state['last_run_ok'] = False
        _task_state['last_error'] = str(e)
        logger.error(f"[TRIAL_HELP] tick error: {e}", exc_info=True)
    finally:
        _task_state['last_duration_sec'] = round(time.time() - t0, 1)
        _task_state['running'] = False


async def sync_trial_help_task_scheduler(scheduler: Any) -> None:
    if scheduler is None:
        return
    try:
        from apscheduler.triggers.interval import IntervalTrigger
    except ImportError:
        logger.warning('[TRIAL_HELP] APScheduler недоступен')
        return

    settings = await load_trial_help_task_settings()
    job_id = 'trial_help_task'
    job = scheduler.get_job(job_id)
    interval = int(settings.get('interval_min') or DEFAULT_TASK_INTERVAL_MIN)

    if not settings.get('enabled'):
        if job is not None:
            try:
                scheduler.pause_job(job_id)
            except Exception as e:
                logger.warning(f"[TRIAL_HELP] pause job: {e}")
        return

    trigger = IntervalTrigger(minutes=interval)
    if job is None:
        scheduler.add_job(
            run_trial_help_task_tick,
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
    logger.info(f'[TRIAL_HELP] scheduler interval={interval} min')
