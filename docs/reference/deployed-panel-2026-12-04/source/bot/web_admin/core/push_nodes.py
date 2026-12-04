"""Недоступность нод Remnawave: опрос панели и сообщение в бот уведомлений.

Выключенные ноды не проверяем. Повторное уведомление по той же ноде —
не раньше кулдауна (по умолчанию 24 ч), журнал хранит время обнаружения.
"""
from __future__ import annotations

import html
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

import pytz

from web_admin.async_db import async_execute_db, async_query_db

logger = logging.getLogger(__name__)

DEFAULT_INTERVAL_MIN = 10
DEFAULT_COOLDOWN_HOURS = 24
MIN_INTERVAL_MIN = 5
MAX_INTERVAL_MIN = 120
MIN_COOLDOWN_HOURS = 1
MAX_COOLDOWN_HOURS = 168
JOURNAL_PAGE_LIMIT = 50
JOB_ID = 'pwa_push_nodes'

SETTING_ENABLED = 'pwa_event_nodes_enabled'
SETTING_INTERVAL = 'pwa_nodes_check_interval_min'
SETTING_COOLDOWN = 'pwa_nodes_notify_cooldown_hours'
SETTING_NOTIFY_BOT = 'pwa_nodes_notify_bot'
NOTIFY_BOT_TOPIC = 'nodes'
_MSK = pytz.timezone('Europe/Moscow')

_scheduler_ref: Any = None
_task_state: dict[str, Any] = {
    'running': False,
    'last_run_at': None,
    'last_run_ok': None,
    'last_checked': 0,
    'last_down': 0,
    'last_notified': 0,
    'last_error': None,
}


def bind_nodes_push_scheduler(scheduler: Any) -> None:
    global _scheduler_ref
    _scheduler_ref = scheduler


def _parse_bool(raw: Any, *, default: bool = False) -> bool:
    if raw is None:
        return default
    return str(raw).strip().lower() in ('1', 'true', 'yes', 'on')


def _clamp_int(raw: Any, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(int(float(raw)), hi))
    except (TypeError, ValueError):
        return default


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


async def ensure_nodes_push_schema() -> None:
    await async_execute_db(
        '''
        CREATE TABLE IF NOT EXISTS pwa_node_down_journal (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            node_uuid TEXT NOT NULL,
            node_name TEXT,
            node_address TEXT,
            detected_at TEXT NOT NULL
        )
        '''
    )
    await async_execute_db(
        'CREATE INDEX IF NOT EXISTS idx_pwa_node_down_uuid ON pwa_node_down_journal(node_uuid, detected_at)'
    )
    await async_execute_db(
        'CREATE INDEX IF NOT EXISTS idx_pwa_node_down_detected ON pwa_node_down_journal(detected_at)'
    )


async def ensure_nodes_push_settings() -> None:
    defaults = (
        (SETTING_ENABLED, '0', 'PWA push: уведомлять о недоступных нодах (0/1)'),
        (SETTING_INTERVAL, str(DEFAULT_INTERVAL_MIN),
         'PWA push: интервал проверки нод (мин)'),
        (SETTING_COOLDOWN, str(DEFAULT_COOLDOWN_HOURS),
         'PWA push: повторное уведомление по уже проверенной ноде (часы)'),
        (SETTING_NOTIFY_BOT, '1',
         'PWA push: слать недоступность нод в бот уведомлений (0/1)'),
    )
    for key, value, desc in defaults:
        await async_execute_db(
            'INSERT OR IGNORE INTO settings (key, value, description) VALUES (?, ?, ?)',
            (key, value, desc),
        )


async def load_nodes_push_settings() -> dict[str, Any]:
    from app_config import app_conf

    await ensure_nodes_push_settings()
    await app_conf.load_settings()
    return {
        'enabled': _parse_bool(app_conf.get(SETTING_ENABLED, '0')),
        'interval_min': _clamp_int(
            app_conf.get(SETTING_INTERVAL, DEFAULT_INTERVAL_MIN),
            DEFAULT_INTERVAL_MIN, MIN_INTERVAL_MIN, MAX_INTERVAL_MIN,
        ),
        'cooldown_hours': _clamp_int(
            app_conf.get(SETTING_COOLDOWN, DEFAULT_COOLDOWN_HOURS),
            DEFAULT_COOLDOWN_HOURS, MIN_COOLDOWN_HOURS, MAX_COOLDOWN_HOURS,
        ),
        'notify_bot': _parse_bool(app_conf.get(SETTING_NOTIFY_BOT, '1'), default=True),
    }


async def save_nodes_push_settings(
    *,
    enabled: bool | None = None,
    interval_min: int | None = None,
    cooldown_hours: int | None = None,
    notify_bot: bool | None = None,
) -> dict[str, Any]:
    from app_config import app_conf

    current = await load_nodes_push_settings()
    if enabled is not None:
        current['enabled'] = bool(enabled)
    if interval_min is not None:
        current['interval_min'] = _clamp_int(
            interval_min, DEFAULT_INTERVAL_MIN, MIN_INTERVAL_MIN, MAX_INTERVAL_MIN,
        )
    if cooldown_hours is not None:
        current['cooldown_hours'] = _clamp_int(
            cooldown_hours, DEFAULT_COOLDOWN_HOURS, MIN_COOLDOWN_HOURS, MAX_COOLDOWN_HOURS,
        )
    if notify_bot is not None:
        current['notify_bot'] = bool(notify_bot)

    updates = (
        (SETTING_ENABLED, '1' if current['enabled'] else '0'),
        (SETTING_INTERVAL, str(current['interval_min'])),
        (SETTING_COOLDOWN, str(current['cooldown_hours'])),
        (SETTING_NOTIFY_BOT, '1' if current['notify_bot'] else '0'),
    )
    for key, val in updates:
        await async_execute_db(
            'INSERT INTO settings (key, value) VALUES (?, ?) '
            'ON CONFLICT(key) DO UPDATE SET value = excluded.value',
            (key, val),
        )
    await app_conf.load_settings()
    await sync_nodes_push_scheduler(_scheduler_ref)
    return current


def get_nodes_push_status() -> dict[str, Any]:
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


async def purge_old_node_down_journal(cooldown_hours: int | None = None) -> int:
    """Удалить записи старше интервала повторных уведомлений."""
    await ensure_nodes_push_schema()
    if cooldown_hours is None:
        settings = await load_nodes_push_settings()
        cooldown_hours = int(settings['cooldown_hours'])
    hours = _clamp_int(
        cooldown_hours, DEFAULT_COOLDOWN_HOURS, MIN_COOLDOWN_HOURS, MAX_COOLDOWN_HOURS,
    )
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    await async_execute_db(
        'DELETE FROM pwa_node_down_journal WHERE detected_at < ?',
        (cutoff,),
    )
    # sqlite rowcount через execute wrapper может быть недоступен — не критично
    return 0


async def list_node_down_journal(limit: int = JOURNAL_PAGE_LIMIT) -> list[dict]:
    await ensure_nodes_push_schema()
    await purge_old_node_down_journal()
    lim = max(1, min(int(limit or JOURNAL_PAGE_LIMIT), 200))
    rows = await async_query_db(
        'SELECT id, node_uuid, node_name, node_address, detected_at '
        'FROM pwa_node_down_journal ORDER BY detected_at DESC, id DESC LIMIT ?',
        (lim,),
    )
    return [dict(r) for r in (rows or [])]


async def _last_detected_map(uuids: list[str]) -> dict[str, datetime]:
    if not uuids:
        return {}
    placeholders = ','.join('?' * len(uuids))
    rows = await async_query_db(
        f'SELECT node_uuid, MAX(detected_at) AS last_at '
        f'FROM pwa_node_down_journal WHERE node_uuid IN ({placeholders}) '
        f'GROUP BY node_uuid',
        tuple(uuids),
    )
    out: dict[str, datetime] = {}
    for row in rows or []:
        r = dict(row)
        dt = _parse_iso(r.get('last_at'))
        uid = (r.get('node_uuid') or '').strip()
        if uid and dt:
            out[uid] = dt
    return out


async def _append_journal(nodes: list[dict], detected_at: str) -> None:
    for node in nodes:
        await async_execute_db(
            'INSERT INTO pwa_node_down_journal '
            '(node_uuid, node_name, node_address, detected_at) VALUES (?, ?, ?, ?)',
            (
                node['uuid'],
                node.get('name') or '',
                node.get('address') or '',
                detected_at,
            ),
        )


def _node_label(node: dict) -> str:
    name = (node.get('name') or '').strip()
    if name:
        return name
    addr = (node.get('address') or '').strip()
    if addr:
        return addr
    uid = (node.get('uuid') or '').strip()
    return uid[:8] if uid else 'без имени'


def _is_disabled(node: dict) -> bool:
    val = node.get('is_disabled')
    if val is None:
        val = node.get('isDisabled')
    return bool(val)


def _is_connected(node: dict) -> bool:
    val = node.get('is_connected')
    if val is None:
        val = node.get('isConnected')
    return bool(val)


def _build_nodes_bot_message(
    to_notify: list[dict],
    *,
    checked: int,
    down_total: int,
) -> str:
    n = len(to_notify)
    title = '🔴 <b>Упала нода</b>' if n == 1 else '🔴 <b>Упали ноды</b>'
    list_hdr = '📋 <b>По списку:</b>'
    ts = datetime.now(_MSK).strftime('%d.%m.%Y %H:%M')
    lines = [
        title,
        '',
        f'🕐 <b>{ts}</b> (МСК)',
        '',
        list_hdr,
    ]
    for i, node in enumerate(to_notify, 1):
        name = _node_label(node)
        addr = (node.get('address') or '').strip()
        name_h = html.escape(name)
        if addr and addr != name:
            lines.append(f'{i}. <b>{name_h}</b> — <code>{html.escape(addr)}</code>')
        else:
            lines.append(f'{i}. <b>{name_h}</b>')
    lines.extend([
        '',
        f'📡 Проверено включённых: <b>{checked}</b>',
        f'⚠️ Сейчас недоступно: <b>{down_total}</b>',
    ])
    return '\n'.join(lines)


async def poll_and_notify_nodes() -> dict[str, int]:
    """Опросить ноды Remnawave и при необходимости написать в бот уведомлений."""
    stats = {'checked': 0, 'down': 0, 'notified': 0, 'sent': 0, 'sent_bot': 0, 'skipped': 0}
    settings = await load_nodes_push_settings()
    if not settings['enabled']:
        return stats

    from app_config import app_conf
    await app_conf.load_settings()
    if not _parse_bool(app_conf.get('remnawave_enabled', '0')):
        logger.debug('[PWA-NODES] Remnawave выключен — пропуск')
        return stats
    if not (app_conf.get('remnawave_base_url') or '').strip() or not (
        app_conf.get('remnawave_api_token') or ''
    ).strip():
        logger.debug('[PWA-NODES] Remnawave не настроен — пропуск')
        return stats

    await ensure_nodes_push_schema()
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    await purge_old_node_down_journal(settings['cooldown_hours'])

    try:
        from remnawave_manager import remnawave_manager_instance
        nodes = await remnawave_manager_instance.get_all_nodes()
    except Exception as e:
        logger.warning(f'[PWA-NODES] не удалось получить список нод: {e}')
        _task_state['last_error'] = str(e)[:300]
        _task_state['last_run_ok'] = False
        _task_state['last_run_at'] = now_iso
        return stats

    if not nodes:
        logger.warning('[PWA-NODES] пустой или ошибочный ответ /nodes — пропуск')
        _task_state['last_error'] = 'empty_nodes'
        _task_state['last_run_ok'] = False
        _task_state['last_run_at'] = now_iso
        return stats

    enabled_nodes = [n for n in nodes if isinstance(n, dict) and not _is_disabled(n)]
    down_nodes: list[dict] = []
    for n in enabled_nodes:
        uid = str(n.get('uuid') or '').strip()
        if not uid:
            continue
        if not _is_connected(n):
            down_nodes.append({
                'uuid': uid,
                'name': (n.get('name') or '').strip(),
                'address': str(n.get('address') or '').strip(),
            })

    stats['checked'] = len(enabled_nodes)
    stats['down'] = len(down_nodes)
    _task_state['last_checked'] = stats['checked']
    _task_state['last_down'] = stats['down']
    _task_state['last_error'] = None
    _task_state['last_run_ok'] = True
    _task_state['last_run_at'] = now_iso

    if not down_nodes:
        logger.debug('[PWA-NODES] все включённые ноды доступны (%s)', stats['checked'])
        return stats

    last_map = await _last_detected_map([n['uuid'] for n in down_nodes])
    cooldown = timedelta(hours=int(settings['cooldown_hours']))
    to_notify: list[dict] = []
    for node in down_nodes:
        last = last_map.get(node['uuid'])
        if last is None or (now - last) >= cooldown:
            to_notify.append(node)
        else:
            stats['skipped'] += 1

    if not to_notify:
        logger.debug(
            '[PWA-NODES] %s недоступны, все в кулдауне %s ч',
            stats['down'], settings['cooldown_hours'],
        )
        return stats

    bot_sent = 0
    try:
        from web_admin.core.notify_bot import send_notify

        msg = _build_nodes_bot_message(
            to_notify,
            checked=stats['checked'],
            down_total=stats['down'],
        )
        bot_sent = await send_notify(NOTIFY_BOT_TOPIC, msg)
    except Exception as e:
        logger.warning(f'[PWA-NODES] notify-bot: {e}')
    stats['sent_bot'] = bot_sent
    if not bot_sent:
        logger.info('[PWA-NODES] бот не доставил сообщение — без журнала')
        return stats

    await _append_journal(to_notify, now_iso)
    stats['notified'] = len(to_notify)
    _task_state['last_notified'] = stats['notified']
    logger.info(
        '[PWA-NODES] checked=%s down=%s notify=%s sent_bot=%s skipped=%s',
        stats['checked'], stats['down'], stats['notified'],
        stats.get('sent_bot', 0), stats['skipped'],
    )
    return stats


async def run_nodes_push_tick() -> None:
    if _task_state.get('running'):
        return
    _task_state['running'] = True
    try:
        await poll_and_notify_nodes()
    except Exception as e:
        logger.warning(f'[PWA-NODES] ошибка проверки: {e}')
        _task_state['last_error'] = str(e)[:300]
        _task_state['last_run_ok'] = False
        _task_state['last_run_at'] = datetime.now(timezone.utc).isoformat()
    finally:
        _task_state['running'] = False


async def sync_nodes_push_scheduler(scheduler: Any) -> None:
    if scheduler is None:
        return
    try:
        from apscheduler.triggers.interval import IntervalTrigger
        from datetime import datetime as dt
        from datetime import timedelta
    except ImportError:
        logger.warning('[PWA-NODES] APScheduler недоступен')
        return

    settings = await load_nodes_push_settings()
    job = scheduler.get_job(JOB_ID)
    interval = int(settings.get('interval_min') or DEFAULT_INTERVAL_MIN)

    if not settings.get('enabled'):
        if job is not None:
            try:
                scheduler.pause_job(JOB_ID)
            except Exception as e:
                logger.warning(f'[PWA-NODES] pause job: {e}')
        logger.info('[PWA-NODES] задача выключена')
        return

    trigger = IntervalTrigger(minutes=interval)
    next_run = dt.now() + timedelta(seconds=20)
    if job is None:
        scheduler.add_job(
            run_nodes_push_tick,
            trigger,
            id=JOB_ID,
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            next_run_time=next_run,
        )
        logger.info(f'[PWA-NODES] задача добавлена, интервал {interval} мин')
    else:
        try:
            scheduler.resume_job(JOB_ID)
        except Exception:
            pass
        scheduler.reschedule_job(JOB_ID, trigger=trigger)
        try:
            scheduler.modify_job(JOB_ID, next_run_time=dt.now() + timedelta(seconds=20))
        except Exception:
            pass
        logger.info(f'[PWA-NODES] задача перенастроена, интервал {interval} мин')
