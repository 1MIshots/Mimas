"""Сканирование активных IP-сессий Remnawave и поиск нарушителей limit_ip."""
from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import re
import secrets
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple
from zoneinfo import ZoneInfo

from loguru import logger

from app_config import app_conf
from db_helpers import is_subscription_end_active

DEFAULT_ACTIVE_WINDOW_SEC = 300
DEFAULT_TOLERANCE = 1.5
DEFAULT_CACHE_TTL_SEC = 120
DEFAULT_TASK_INTERVAL_MIN = 10
DEFAULT_TASK_ACTIVE_WINDOW_SEC = 60
DEFAULT_TASK_TOLERANCE = 2.0

_SETTING_KEYS = {
    'active_window_sec': 'ip_control_active_window_sec',
    'tolerance': 'ip_control_tolerance',
    'cache_ttl_sec': 'ip_control_cache_ttl_sec',
    'ignore_project_ips': 'ip_control_ignore_project_ips',
}

_TASK_SETTING_KEYS = {
    'enabled': 'ip_control_task_enabled',
    'interval_min': 'ip_control_task_interval_min',
    'active_window_sec': 'ip_control_task_active_window_sec',
    'tolerance': 'ip_control_task_tolerance',
    'ignore_subnets': 'ip_control_task_ignore_subnets',
    'ignore_same_asn': 'ip_control_task_ignore_same_asn',
    'ignore_ipv6': 'ip_control_task_ignore_ipv6',
    'ignore_project_ips': 'ip_control_ignore_project_ips',
    'ignore_tg_ids': 'ip_control_task_ignore_tg_ids',
    'notify_tg_ids': 'ip_control_task_notify_tg_ids',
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

_cache: Dict[str, Any] = {
    'payload': None,
    'fetched_at': 0.0,
    'params_hash': '',
}

_scan_jobs: Dict[str, Dict[str, Any]] = {}
_SCAN_JOB_TTL_SEC = 900
_SCAN_HARD_TIMEOUT_SEC = 15 * 60
_scan_lock = asyncio.Lock()


def _remnawave_enabled() -> bool:
    val = app_conf.get('remnawave_enabled', '0')
    return str(val).strip().lower() in ('1', 'true', 'yes', 'on')


def parse_last_seen_utc(raw: str) -> Optional[datetime]:
    if not raw or not str(raw).strip():
        return None
    try:
        s = str(raw).strip().replace('Z', '+00:00')
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        return dt
    except Exception:
        return None


def _subnet_key(ip: str) -> str:
    """Ключ подсети для IPv4 /24 и IPv6 /64."""
    try:
        addr = ipaddress.ip_address(str(ip).strip())
        if addr.version == 4:
            octets = str(addr).split('.')
            return f'{octets[0]}.{octets[1]}.{octets[2]}.0/24'
        net = ipaddress.ip_network(f'{addr}/64', strict=False)
        return str(net)
    except ValueError:
        return str(ip).strip()


def _is_ipv6(ip: str) -> bool:
    try:
        return ipaddress.ip_address(str(ip).strip()).version == 6
    except ValueError:
        return False


def _ip_lookup_key(ip: str) -> Optional[str]:
    try:
        return str(ipaddress.ip_address(str(ip).strip()))
    except ValueError:
        return None


def _count_active_ips(
    ip_map: Dict[str, str],
    *,
    cutoff: datetime,
    ignore_subnets: bool = False,
    ignore_ipv6: bool = False,
    exclude_ips: Optional[Set[str]] = None,
) -> tuple[int, List[Dict[str, str]], int, int]:
    active: List[Dict[str, str]] = []
    excluded_project = 0
    for ip, seen_raw in (ip_map or {}).items():
        seen_dt = parse_last_seen_utc(seen_raw)
        # Без lastSeen считаем активным — как на карточке клиента.
        # Иначе 25 уникальных IP без метки времени задача полностью пропускает.
        if seen_dt is not None and seen_dt < cutoff:
            continue
        if ignore_ipv6 and _is_ipv6(ip):
            continue
        if exclude_ips:
            key = _ip_lookup_key(ip)
            if key and key in exclude_ips:
                excluded_project += 1
                continue
        active.append({
            'ip': ip,
            'last_seen': seen_raw or '',
            'last_seen_utc': seen_dt.isoformat() if seen_dt else '',
        })
    active.sort(key=lambda x: x.get('last_seen') or '', reverse=True)
    raw_count = len(active)
    if ignore_subnets and active:
        seen_subnets: set[str] = set()
        deduped: List[Dict[str, str]] = []
        for item in active:
            key = _subnet_key(item['ip'])
            if key in seen_subnets:
                continue
            seen_subnets.add(key)
            deduped.append(item)
        return len(deduped), deduped, raw_count, excluded_project
    return raw_count, active, raw_count, excluded_project


async def _dedupe_ips_by_asn(active_ips: List[Dict[str, str]]) -> List[Dict[str, str]]:
    """Один IP на ASN (локальная MMDB, через asyncio.to_thread в lookup_ip_geo)."""
    from web_admin.core.ip_geo_lookup import lookup_ip_geo

    if not active_ips:
        return []

    async def _asn_key(item: Dict[str, str]) -> tuple[str, Dict[str, str]]:
        ip = str(item.get('ip') or '').strip()
        geo = await lookup_ip_geo(ip)
        if not geo.get('ok'):
            return (f'unknown:{ip}', item)
        key = str(geo.get('asn_id') or geo.get('asn_name') or '').strip()
        return (key or f'unknown:{ip}', item)

    pairs = await asyncio.gather(*[_asn_key(item) for item in active_ips])
    seen: set[str] = set()
    out: List[Dict[str, str]] = []
    for key, item in pairs:
        if key.startswith('unknown:'):
            out.append(item)
            continue
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


async def ensure_ip_control_settings() -> None:
    """Создаёт ключи настроек IP Control, если их ещё нет."""
    from web_admin.async_db import async_execute_db

    defaults = [
        (_SETTING_KEYS['active_window_sec'], str(DEFAULT_ACTIVE_WINDOW_SEC),
         'IP Control: окно активности IP (сек), по умолчанию 300'),
        (_SETTING_KEYS['tolerance'], str(DEFAULT_TOLERANCE),
         'IP Control: коэффициент допуска (активные IP <= limit * coef)'),
        (_SETTING_KEYS['cache_ttl_sec'], str(DEFAULT_CACHE_TTL_SEC),
         'IP Control: TTL кэша сканирования (сек)'),
        (_SETTING_KEYS['ignore_project_ips'], '1',
         'IP Control: не учитывать IP нод/хостов/профилей из агрегации (1/0)'),
    ]
    for key, value, desc in defaults:
        await async_execute_db(
            'INSERT OR IGNORE INTO settings (key, value, description) VALUES (?, ?, ?)',
            (key, value, desc),
        )


async def load_ip_control_settings() -> Dict[str, Any]:
    await app_conf.load_settings()
    await ensure_ip_control_settings()
    await app_conf.load_settings()

    def _int(key: str, default: int) -> int:
        try:
            return max(1, int(float(app_conf.get(key, default) or default)))
        except (TypeError, ValueError):
            return default

    def _float(key: str, default: float) -> float:
        try:
            val = float(app_conf.get(key, default) or default)
            return max(1.0, min(val, 10.0))
        except (TypeError, ValueError):
            return default

    return {
        'active_window_sec': _int(_SETTING_KEYS['active_window_sec'], DEFAULT_ACTIVE_WINDOW_SEC),
        'tolerance': _float(_SETTING_KEYS['tolerance'], DEFAULT_TOLERANCE),
        'cache_ttl_sec': _int(_SETTING_KEYS['cache_ttl_sec'], DEFAULT_CACHE_TTL_SEC),
        'ignore_project_ips': _parse_bool_setting(
            app_conf.get(_SETTING_KEYS['ignore_project_ips'], '1'), default=True,
        ),
    }


def _params_hash(settings: Dict[str, float | int]) -> str:
    raw = json.dumps(settings, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def get_cached_scan(settings: Dict[str, float | int]) -> Optional[Dict[str, Any]]:
    ph = _params_hash(settings)
    ttl = int(settings.get('cache_ttl_sec') or DEFAULT_CACHE_TTL_SEC)
    if (
        _cache.get('payload')
        and _cache.get('params_hash') == ph
        and (time.time() - float(_cache.get('fetched_at') or 0)) < ttl
    ):
        out = dict(_cache['payload'])
        out['from_cache'] = True
        out['cache_age_sec'] = int(time.time() - float(_cache['fetched_at']))
        return out
    return None


def store_scan_cache(settings: Dict[str, float | int], payload: Dict[str, Any]) -> None:
    _cache['payload'] = payload
    _cache['fetched_at'] = time.time()
    _cache['params_hash'] = _params_hash(settings)


def _cleanup_scan_jobs() -> None:
    now = time.time()
    stale = [
        jid for jid, job in _scan_jobs.items()
        if now - float(job.get('created_at') or 0) > _SCAN_JOB_TTL_SEC
    ]
    for jid in stale:
        _scan_jobs.pop(jid, None)


async def _load_active_users() -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """Активные подписчики: by telegram_id и by remnawave_user_id."""
    from web_admin.async_db import async_query_db

    rows = await async_query_db(
        '''
        SELECT telegram_id, username, limit_ip, xui_client_uuid, remnawave_user_id,
               REDACTED_CONFIG_VALUE_end_date, total_bytes, total_total_bytes, online_at, created_at
        FROM users
        WHERE COALESCE(is_blocked, 0) = 0
          AND REDACTED_CONFIG_VALUE_end_date IS NOT NULL
          AND TRIM(REDACTED_CONFIG_VALUE_end_date) != ''
        ORDER BY telegram_id
        '''
    ) or []
    by_telegram_id: Dict[str, Dict[str, Any]] = {}
    by_remnawave_user_id: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, dict):
            row = dict(row)
        if not is_subscription_end_active(row.get('REDACTED_CONFIG_VALUE_end_date')):
            continue
        tid = row.get('telegram_id')
        if tid is None:
            continue
        by_telegram_id[str(int(tid))] = row
        rw_id = row.get('remnawave_user_id')
        if rw_id is not None:
            try:
                by_remnawave_user_id[str(int(rw_id))] = row
            except (TypeError, ValueError):
                pass
    return by_telegram_id, by_remnawave_user_id


def _resolve_node_user(
    node_uid: str,
    *,
    users_by_remnawave_user_id: Dict[str, Dict[str, Any]],
    users_by_telegram_id: Dict[str, Dict[str, Any]],
) -> tuple[Optional[Dict[str, Any]], Optional[int]]:
    """Сопоставление userId с ноды (Remnawave numeric id) с клиентом бота."""
    key = str(node_uid).strip()
    if not key.isdigit():
        return None, None

    user_row = users_by_remnawave_user_id.get(key)
    if user_row is not None:
        return user_row, int(user_row['telegram_id'])

    # Legacy: на некоторых панелях userId совпадал с telegram_id
    user_row = users_by_telegram_id.get(key)
    if user_row is not None:
        return user_row, int(key)

    return None, None


def _resolve_user_limit(user_row: Optional[Dict[str, Any]]) -> tuple[Optional[int], str]:
    """Лимит IP из БД бота."""
    if user_row:
        db_limit = int(user_row.get('limit_ip') or 0)
        if db_limit > 0:
            return db_limit, 'bot_db'
    return None, 'none'


def _make_violator_entry(
    *,
    telegram_id: Optional[int],
    user_row: Optional[Dict[str, Any]],
    active_count: int,
    active_ips_raw: int,
    active_ips: List[Dict[str, str]],
    limit_ip: int,
    limit_source: str,
    tolerance: float,
    nodes_data: Dict[str, Any],
) -> Dict[str, Any]:
    allowed = limit_ip * tolerance
    excess = active_count - limit_ip
    username = ''
    if user_row and user_row.get('username'):
        username = str(user_row.get('username') or '').strip()
    today_bytes = int(user_row.get('total_bytes') or 0) if user_row else 0
    total_bytes_all = int(user_row.get('total_total_bytes') or 0) if user_row else 0
    online_at = str((user_row.get('online_at') if user_row else None) or '')
    created_at = str((user_row.get('created_at') if user_row else None) or '')
    last_active_seen = active_ips[0].get('last_seen_utc') if active_ips else ''
    return {
        'telegram_id': telegram_id,
        'remnawave_user_id': user_row.get('remnawave_user_id') if user_row else None,
        'username': username,
        'limit_ip': limit_ip,
        'limit_source': limit_source,
        'tolerance': tolerance,
        'allowed_ips': round(allowed, 2),
        'active_ips': active_count,
        'active_ips_raw': active_ips_raw,
        'excess_over_limit': round(excess, 2),
        'today_bytes': today_bytes,
        'total_bytes_all': total_bytes_all,
        'online_at': online_at,
        'created_at': created_at,
        'last_active_seen': last_active_seen,
        'ips': active_ips,
        'nodes_count': len(nodes_data.get('nodes') or []),
    }


async def _build_scan_payload(
    *,
    raw: Dict[str, Any],
    users_by_telegram_id: Dict[str, Dict[str, Any]],
    users_by_remnawave_user_id: Dict[str, Dict[str, Any]],
    cfg: Dict[str, float | int],
    t0: float,
) -> Dict[str, Any]:
    window_sec = int(cfg['active_window_sec'])
    tolerance = float(cfg['tolerance'])
    ignore_subnets = bool(cfg.get('ignore_subnets'))
    ignore_same_asn = bool(cfg.get('ignore_same_asn'))
    ignore_ipv6 = bool(cfg.get('ignore_ipv6'))
    ignore_project_ips = bool(cfg.get('ignore_project_ips', True))
    exclude_ips: Set[str] = set()
    if ignore_project_ips:
        from web_admin.core.project_ips import project_ip_set
        exclude_ips = project_ip_set()
    cutoff_dt = datetime.fromtimestamp(
        datetime.now(timezone.utc).timestamp() - window_sec,
        tz=timezone.utc,
    )

    by_user_id = raw.get('by_user_id') or {}
    violators: List[Dict[str, Any]] = []
    checked_on_nodes = 0
    skipped_unresolved = 0
    skipped_no_limit = 0
    with_active_ips = 0
    ignored_project_ips = 0

    for node_uid, data in by_user_id.items():
        ip_map = data.get('ips') or {}
        active_count, active_ips, raw_ip_count, excluded_n = _count_active_ips(
            ip_map,
            cutoff=cutoff_dt,
            ignore_subnets=ignore_subnets,
            ignore_ipv6=ignore_ipv6,
            exclude_ips=exclude_ips or None,
        )
        ignored_project_ips += excluded_n
        if ignore_same_asn and len(active_ips) > 1:
            active_ips = await _dedupe_ips_by_asn(active_ips)
            active_count = len(active_ips)
        if active_count <= 0:
            continue
        with_active_ips += 1

        user_row, telegram_id = _resolve_node_user(
            str(node_uid),
            users_by_remnawave_user_id=users_by_remnawave_user_id,
            users_by_telegram_id=users_by_telegram_id,
        )
        if user_row is None:
            skipped_unresolved += 1
            continue

        limit_ip, limit_source = _resolve_user_limit(user_row)
        if limit_ip is None:
            skipped_no_limit += 1
            continue

        checked_on_nodes += 1
        allowed = limit_ip * tolerance
        if active_count <= allowed:
            continue

        entry = _make_violator_entry(
            telegram_id=telegram_id,
            user_row=user_row,
            active_count=active_count,
            active_ips_raw=raw_ip_count,
            active_ips=active_ips,
            limit_ip=limit_ip,
            limit_source=limit_source,
            tolerance=tolerance,
            nodes_data=data,
        )
        violators.append(entry)

    violators.sort(key=lambda x: (-x['active_ips'], -x['excess_over_limit']))

    nodes = raw.get('nodes') or []
    nodes_ok = sum(1 for n in nodes if n.get('ok'))
    nodes_total = len(nodes)

    logger.info(
        f"[IP_CONTROL] nodes={nodes_ok}/{nodes_total}, on_nodes={len(by_user_id)}, "
        f"active_ips={with_active_ips}, checked={checked_on_nodes}, "
        f"violators={len(violators)}, unresolved={skipped_unresolved}, no_limit={skipped_no_limit}, "
        f"ignored_project_ips={ignored_project_ips}, rw_id_index={len(users_by_remnawave_user_id)}"
    )

    payload: Dict[str, Any] = {
        'ok': True,
        'from_cache': False,
        'scanned_at': datetime.now(timezone.utc).isoformat(),
        'duration_sec': round(time.time() - t0, 1),
        'settings': cfg,
        'nodes': nodes,
        'nodes_ok': nodes_ok,
        'nodes_total': nodes_total,
        'users_with_rw_id': len(users_by_remnawave_user_id),
        'users_active_in_db': len(users_by_telegram_id),
        'node_users_total': len(by_user_id),
        'node_users_with_active_ips': with_active_ips,
        'users_checked_on_nodes': checked_on_nodes,
        'skipped_unresolved': skipped_unresolved,
        'skipped_no_limit': skipped_no_limit,
        'ignored_project_ips': ignored_project_ips,
        'ignore_project_ips': ignore_project_ips,
        'project_ips_count': len(exclude_ips),
        'violators': violators,
        'violators_count': len(violators),
    }

    if nodes_total == 0:
        payload['ok'] = False
        payload['error'] = 'no_nodes'
        payload['message'] = 'Нет подключённых нод Remnawave для опроса.'
    elif nodes_ok == 0:
        payload['ok'] = False
        payload['error'] = 'nodes_failed'
        forbidden = sum(1 for n in nodes if n.get('error') == 'forbidden')
        if forbidden == nodes_total:
            payload['message'] = (
                'Нет доступа к опросу нод. Проверьте scope API-токена: '
                'connections:by-node, connections:by-node-result '
                '(или connections:* / connections:read).'
            )
        else:
            sample = next((n.get('message') for n in nodes if n.get('message')), None)
            payload['message'] = sample or (
                'Не удалось получить IP ни с одной ноды. '
                'Проверьте scopes connections:by-node и connections:by-node-result, '
                'а также доступность нод.'
            )

    return payload


async def run_ip_control_scan(
    *,
    force: bool = False,
    settings: Optional[Dict[str, float | int]] = None,
    on_progress: Optional[Any] = None,
) -> Dict[str, Any]:
    """Полное сканирование: клиенты из БД (remnawave_user_id) → ноды → limit_ip."""
    from remnawave_manager import remnawave_manager_instance

    def _progress(msg: str) -> None:
        if on_progress:
            try:
                on_progress(msg)
            except Exception:
                pass

    await app_conf.load_settings()
    cfg = settings or await load_ip_control_settings()
    if not force:
        cached = get_cached_scan(cfg)
        if cached:
            return cached

    if not _remnawave_enabled():
        return {
            'ok': False,
            'error': 'remnawave_disabled',
            'message': 'Remnawave отключён в настройках.',
        }
    if not app_conf.get('remnawave_base_url') or not app_conf.get('remnawave_api_token'):
        return {
            'ok': False,
            'error': 'remnawave_not_configured',
            'message': 'Укажите Remnawave Base URL и API Token.',
        }

    t0 = time.time()
    try:
        _progress('Клиенты из БД и опрос нод (параллельно)…')
        async with _scan_lock:
            (users_by_telegram_id, users_by_remnawave_user_id), raw = await asyncio.wait_for(
                asyncio.gather(
                    _load_active_users(),
                    remnawave_manager_instance.fetch_all_nodes_users_ips(),
                ),
                timeout=_SCAN_HARD_TIMEOUT_SEC,
            )
    except asyncio.TimeoutError:
        logger.error(f"[IP_CONTROL] scan timed out after {_SCAN_HARD_TIMEOUT_SEC}s")
        return {
            'ok': False,
            'error': 'scan_timeout',
            'message': f'Опрос нод не завершился за {_SCAN_HARD_TIMEOUT_SEC // 60} мин.',
        }
    except Exception as e:
        logger.error(f"[IP_CONTROL] scan failed: {type(e).__name__}: {e}")
        return {'ok': False, 'error': 'scan_failed', 'message': str(e)}

    _progress('Поиск нарушителей…')
    payload = await _build_scan_payload(
        raw=raw,
        users_by_telegram_id=users_by_telegram_id,
        users_by_remnawave_user_id=users_by_remnawave_user_id,
        cfg=cfg,
        t0=t0,
    )
    if payload.get('ok'):
        store_scan_cache(cfg, payload)
    return payload


async def start_ip_control_scan_job(*, force: bool = False) -> Dict[str, Any]:
    """Запускает фоновое сканирование (для долгого опроса многих нод)."""
    _cleanup_scan_jobs()
    cfg = await load_ip_control_settings()
    if not force:
        cached = get_cached_scan(cfg)
        if cached:
            return {'ok': True, 'ready': True, 'result': cached}

    job_id = secrets.token_hex(8)
    _scan_jobs[job_id] = {
        'status': 'running',
        'created_at': time.time(),
        'progress': 'Подготовка…',
        'nodes_done': 0,
        'nodes_total': 0,
    }

    async def _worker() -> None:
        job = _scan_jobs.get(job_id)
        if not job:
            return
        try:
            def _set_progress(msg: str) -> None:
                job['progress'] = msg

            result = await run_ip_control_scan(
                force=True,
                settings=cfg,
                on_progress=_set_progress,
            )
            job['status'] = 'done'
            job['result'] = result
            job['finished_at'] = time.time()
            job['progress'] = 'Готово'
        except Exception as e:
            logger.error(f"[IP_CONTROL] job {job_id}: {type(e).__name__}: {e}")
            job['status'] = 'error'
            job['message'] = str(e)

    asyncio.create_task(_worker())
    return {
        'ok': True,
        'pending': True,
        'job_id': job_id,
        'message': 'Сканирование запущено…',
    }


def get_ip_control_scan_job(job_id: str) -> Optional[Dict[str, Any]]:
    _cleanup_scan_jobs()
    job = _scan_jobs.get(job_id)
    if not job:
        return None
    out = {
        'ok': True,
        'job_id': job_id,
        'status': job.get('status'),
        'progress': job.get('progress'),
    }
    if job.get('status') == 'done':
        out['result'] = job.get('result')
    elif job.get('status') == 'error':
        out['ok'] = False
        out['message'] = job.get('message') or 'Ошибка сканирования'
    return out


async def save_ip_control_settings(
    *,
    active_window_sec: int,
    tolerance: float,
    cache_ttl_sec: int,
) -> Dict[str, float | int]:
    from web_admin.async_db import async_execute_db

    await ensure_ip_control_settings()
    active_window_sec = max(60, min(int(active_window_sec), 3600))
    tolerance = max(1.0, min(float(tolerance), 10.0))
    cache_ttl_sec = max(30, min(int(cache_ttl_sec), 600))

    for key, val in (
        (_SETTING_KEYS['active_window_sec'], str(active_window_sec)),
        (_SETTING_KEYS['tolerance'], str(tolerance)),
        (_SETTING_KEYS['cache_ttl_sec'], str(cache_ttl_sec)),
    ):
        await async_execute_db(
            'UPDATE settings SET value = ? WHERE key = ?',
            (val, key),
        )
    await app_conf.load_settings()
    _cache['payload'] = None
    return await load_ip_control_settings()


def bind_ip_control_scheduler(scheduler: Any) -> None:
    """Привязка APScheduler из run.py для перенастройки фоновой задачи."""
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


async def ensure_ip_control_task_settings() -> None:
    from web_admin.async_db import async_execute_db

    defaults = [
        (_TASK_SETTING_KEYS['enabled'], '0', 'IP Control задача: включена (1/0)'),
        (_TASK_SETTING_KEYS['interval_min'], str(DEFAULT_TASK_INTERVAL_MIN),
         'IP Control задача: интервал сканирования (мин, 5–20)'),
        (_TASK_SETTING_KEYS['active_window_sec'], str(DEFAULT_TASK_ACTIVE_WINDOW_SEC),
         'IP Control задача: окно активности IP (сек)'),
        (_TASK_SETTING_KEYS['tolerance'], str(DEFAULT_TASK_TOLERANCE),
         'IP Control задача: коэффициент допуска'),
        (_TASK_SETTING_KEYS['ignore_subnets'], '0',
         'IP Control задача: не учитывать одинаковые подсети (1/0)'),
        (_TASK_SETTING_KEYS['ignore_same_asn'], '0',
         'IP Control задача: не учитывать одинаковые ASN (1/0)'),
        (_TASK_SETTING_KEYS['ignore_ipv6'], '0',
         'IP Control задача: не учитывать IPv6 (1/0)'),
        (_TASK_SETTING_KEYS['ignore_project_ips'], '1',
         'IP Control: не учитывать IP нод/хостов/профилей из агрегации (1/0)'),
        (_TASK_SETTING_KEYS['ignore_tg_ids'], '',
         'IP Control задача: TG ID через запятую — игнорировать'),
        (_TASK_SETTING_KEYS['notify_tg_ids'], '',
         'IP Control задача: TG ID через запятую — уведомлять о нарушениях'),
    ]
    for key, value, desc in defaults:
        await async_execute_db(
            'INSERT OR IGNORE INTO settings (key, value, description) VALUES (?, ?, ?)',
            (key, value, desc),
        )


async def load_ip_control_task_settings() -> Dict[str, Any]:
    await app_conf.load_settings()
    await ensure_ip_control_task_settings()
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

    ignore_raw = app_conf.get(_TASK_SETTING_KEYS['ignore_tg_ids'], '') or ''
    notify_raw = app_conf.get(_TASK_SETTING_KEYS['notify_tg_ids'], '') or ''

    return {
        'enabled': _parse_bool_setting(app_conf.get(_TASK_SETTING_KEYS['enabled'], '0')),
        'interval_min': _int(_TASK_SETTING_KEYS['interval_min'], DEFAULT_TASK_INTERVAL_MIN, 5, 20),
        'active_window_sec': _int(
            _TASK_SETTING_KEYS['active_window_sec'], DEFAULT_TASK_ACTIVE_WINDOW_SEC, 60, 3600,
        ),
        'tolerance': _float(_TASK_SETTING_KEYS['tolerance'], DEFAULT_TASK_TOLERANCE),
        'ignore_subnets': _parse_bool_setting(app_conf.get(_TASK_SETTING_KEYS['ignore_subnets'], '0')),
        'ignore_same_asn': _parse_bool_setting(app_conf.get(_TASK_SETTING_KEYS['ignore_same_asn'], '0')),
        'ignore_ipv6': _parse_bool_setting(app_conf.get(_TASK_SETTING_KEYS['ignore_ipv6'], '0')),
        'ignore_project_ips': _parse_bool_setting(
            app_conf.get(_TASK_SETTING_KEYS['ignore_project_ips'], '1'), default=True,
        ),
        'ignore_tg_ids': str(ignore_raw).strip(),
        'notify_tg_ids': str(notify_raw).strip(),
    }


async def save_ip_control_task_settings(
    *,
    enabled: bool,
    interval_min: int,
    active_window_sec: int,
    tolerance: float,
    ignore_subnets: bool,
    ignore_same_asn: bool,
    ignore_ipv6: bool,
    ignore_project_ips: bool,
    ignore_tg_ids: str,
    notify_tg_ids: str,
) -> Dict[str, Any]:
    from web_admin.async_db import async_execute_db

    await ensure_ip_control_task_settings()
    interval_min = max(5, min(int(interval_min), 20))
    active_window_sec = max(60, min(int(active_window_sec), 3600))
    tolerance = max(1.0, min(float(tolerance), 10.0))
    ignore_tg_ids = str(ignore_tg_ids or '').strip()
    notify_tg_ids = str(notify_tg_ids or '').strip()

    updates = (
        (_TASK_SETTING_KEYS['enabled'], '1' if enabled else '0'),
        (_TASK_SETTING_KEYS['interval_min'], str(interval_min)),
        (_TASK_SETTING_KEYS['active_window_sec'], str(active_window_sec)),
        (_TASK_SETTING_KEYS['tolerance'], str(tolerance)),
        (_TASK_SETTING_KEYS['ignore_subnets'], '1' if ignore_subnets else '0'),
        (_TASK_SETTING_KEYS['ignore_same_asn'], '1' if ignore_same_asn else '0'),
        (_TASK_SETTING_KEYS['ignore_ipv6'], '1' if ignore_ipv6 else '0'),
        (_TASK_SETTING_KEYS['ignore_project_ips'], '1' if ignore_project_ips else '0'),
        (_TASK_SETTING_KEYS['ignore_tg_ids'], ignore_tg_ids),
        (_TASK_SETTING_KEYS['notify_tg_ids'], notify_tg_ids),
    )
    for key, val in updates:
        await async_execute_db(
            'UPDATE settings SET value = ? WHERE key = ?',
            (val, key),
        )
    await app_conf.load_settings()
    _cache['payload'] = None
    await sync_ip_control_task_scheduler(_scheduler_ref)
    return await load_ip_control_task_settings()


def get_ip_control_task_status() -> Dict[str, Any]:
    out = dict(_task_state)
    job = None
    if _scheduler_ref is not None:
        try:
            job = _scheduler_ref.get_job('ip_control_task')
        except Exception:
            job = None
    if job is not None:
        out['next_run_at'] = job.next_run_time.isoformat() if job.next_run_time else None
        out['scheduler_paused'] = bool(getattr(job, 'next_run_time', None) is None and not _task_state.get('running'))
    else:
        out['next_run_at'] = None
        out['scheduler_paused'] = True
    return out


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


def _build_violator_alert_message(v: Dict[str, Any], *, ips_section: str = '') -> str:
    tid = v.get('telegram_id')
    tid_line = f'<code>{tid}</code>' if tid else '—'
    ip_count = int(v.get('active_ips') or 0)
    ip_note = ''
    raw_count = v.get('active_ips_raw')
    if raw_count and int(raw_count) != ip_count:
        ip_note = f' <i>(всего IP: {raw_count}, после фильтрации)</i>'
    total_b = _format_bytes_short(int(v.get('total_bytes_all') or 0))
    today_b = _format_bytes_short(int(v.get('today_bytes') or 0))
    reg = _format_created_at_msk(v.get('created_at') or '')
    limit = v.get('limit_ip', '—')
    parts = [
        '⚠️ <b>Найден возможный нарушитель</b>',
        '',
        f'👤 <b>TG ID:</b> {tid_line}',
        f'📱 <b>Лимит устройств:</b> {limit}',
        f'📅 <b>Дата регистрации:</b> {reg}',
        f'🌐 <b>IP в нарушении:</b> {ip_count}{ip_note}',
    ]
    if ips_section:
        parts.extend(['', ips_section])
    parts.extend([
        '',
        f'📊 <b>Трафик общий:</b> {total_b}',
        f'📈 <b>Трафик за сутки:</b> {today_b}',
    ])
    return '\n'.join(parts)


async def _notify_ip_control_violators(
    violators: List[Dict[str, Any]],
    *,
    ignore_tg_ids: Set[int],
) -> Tuple[int, Set[int]]:
    if not violators:
        return 0, set()
    from web_admin.core.ip_geo_lookup import build_violator_ips_alert_section
    from web_admin.core.notify_bot import has_recipients, send_notify

    if not await has_recipients('ip'):
        logger.warning('[IP_CONTROL] бот уведомлений не готов — алерты пропущены')
        return 0, set()

    sent = 0
    notified_violators: Set[int] = set()
    for v in violators:
        tid = v.get('telegram_id')
        if tid is None:
            continue
        if int(tid) in ignore_tg_ids:
            continue
        ips_section = await build_violator_ips_alert_section(
            v.get('ips') or [],
            total_count=int(v.get('active_ips_raw') or v.get('active_ips') or 0),
        )
        msg = _build_violator_alert_message(v, ips_section=ips_section)
        try:
            n = await send_notify('ip', msg)
        except Exception as e:
            logger.error(f"[IP_CONTROL] notify tg={tid}: {e}")
            n = 0
        if n:
            sent += n
            notified_violators.add(int(tid))
    return sent, notified_violators


def _task_running_stale() -> bool:
    """True, если флаг running завис дольше жёсткого таймаута скана."""
    if not _task_state.get('running'):
        return False
    raw = _task_state.get('last_run_at')
    if not raw:
        return True
    try:
        dt = datetime.fromisoformat(str(raw).replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds()
        return age > _SCAN_HARD_TIMEOUT_SEC
    except Exception:
        return True


async def run_ip_control_task_tick() -> None:
    """Периодический тик фоновой задачи IP Control."""
    from src.rwa_admin import connected as _rwa_admin_connected
    if _rwa_admin_connected():
        return  # контроль ведёт Remnawave Admin
    if _task_state.get('running'):
        if _task_running_stale():
            logger.warning('[IP_CONTROL] task tick: предыдущий прогон завис — сбрасываем флаг')
            _task_state['running'] = False
        else:
            logger.warning('[IP_CONTROL] task tick skipped — already running')
            return

    task_cfg = await load_ip_control_task_settings()
    if not task_cfg.get('enabled'):
        return

    from web_admin.core.ip_control_journal import (
        get_already_journaled_telegram_ids,
        new_run_id,
        save_task_run_journal,
        split_violators_by_cooldown,
    )

    _task_state['running'] = True
    t0 = time.time()
    started_at = datetime.now(timezone.utc).isoformat()
    _task_state['last_run_at'] = started_at
    run_id = new_run_id()
    scan_result: Optional[Dict[str, Any]] = None
    all_violators: List[Dict[str, Any]] = []
    new_violators: List[Dict[str, Any]] = []
    skipped_violators: List[Dict[str, Any]] = []
    notified = 0
    notified_violator_ids: Set[int] = set()
    run_ok = False
    run_error: Optional[str] = None

    try:
        scan_cfg = {
            'active_window_sec': int(task_cfg['active_window_sec']),
            'tolerance': float(task_cfg['tolerance']),
            'cache_ttl_sec': DEFAULT_CACHE_TTL_SEC,
            'ignore_subnets': bool(task_cfg.get('ignore_subnets')),
            'ignore_same_asn': bool(task_cfg.get('ignore_same_asn')),
            'ignore_ipv6': bool(task_cfg.get('ignore_ipv6')),
            'ignore_project_ips': bool(task_cfg.get('ignore_project_ips', True)),
        }
        try:
            result = await asyncio.wait_for(
                run_ip_control_scan(force=True, settings=scan_cfg),
                timeout=_SCAN_HARD_TIMEOUT_SEC,
            )
        except asyncio.TimeoutError:
            run_error = f'scan_timeout ({_SCAN_HARD_TIMEOUT_SEC}s)'
            _task_state['last_run_ok'] = False
            _task_state['last_error'] = run_error
            _task_state['last_violators_count'] = 0
            _task_state['last_duration_sec'] = round(time.time() - t0, 1)
            logger.error(f"[IP_CONTROL] task scan timed out after {_SCAN_HARD_TIMEOUT_SEC}s")
            return
        scan_result = result
        _task_state['last_duration_sec'] = round(time.time() - t0, 1)

        if not result.get('ok'):
            run_error = result.get('message') or result.get('error') or 'scan_failed'
            _task_state['last_run_ok'] = False
            _task_state['last_error'] = run_error
            _task_state['last_violators_count'] = 0
            logger.warning(f"[IP_CONTROL] task scan failed: {run_error}")
            return

        run_ok = True
        _task_state['last_run_ok'] = True
        _task_state['last_error'] = None
        nodes_ok = int(result.get('nodes_ok') or 0)
        nodes_total = int(result.get('nodes_total') or 0)
        if nodes_total and nodes_ok < nodes_total:
            logger.warning(
                f"[IP_CONTROL] частичный опрос нод: {nodes_ok}/{nodes_total} — "
                f"нарушители на недоступных нодах в этом прогоне не видны"
            )
        violators = result.get('violators') or []
        ignore_ids = _parse_tg_ids_csv(task_cfg.get('ignore_tg_ids'))
        if ignore_ids:
            violators = [
                v for v in violators
                if v.get('telegram_id') is not None and int(v['telegram_id']) not in ignore_ids
            ]
        all_violators = violators

        tg_ids = [int(v['telegram_id']) for v in violators if v.get('telegram_id') is not None]
        journaled_ids = await get_already_journaled_telegram_ids(tg_ids)
        new_violators, skipped_violators = split_violators_by_cooldown(violators, journaled_ids)

        _task_state['last_violators_count'] = len(all_violators)
        _task_state['last_violators_new'] = len(new_violators)
        _task_state['last_violators_skipped'] = len(skipped_violators)
        notified, notified_violator_ids = await _notify_ip_control_violators(
            new_violators,
            ignore_tg_ids=ignore_ids,
        )
        _task_state['last_notified_count'] = notified
        logger.info(
            f"[IP_CONTROL] task done: found={len(all_violators)}, new={len(new_violators)}, "
            f"cooldown_12h={len(skipped_violators)}, notified={notified}, "
            f"duration={_task_state['last_duration_sec']}s"
        )
    except Exception as e:
        run_error = str(e)
        _task_state['last_run_at'] = started_at
        _task_state['last_run_ok'] = False
        _task_state['last_error'] = run_error
        logger.error(f"[IP_CONTROL] task tick error: {type(e).__name__}: {e}", exc_info=True)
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
                notified_tg_ids=notified_violator_ids,
            )
        except Exception as je:
            logger.error(f"[IP_CONTROL] journal save failed: {type(je).__name__}: {je}")
        _task_state['running'] = False


async def sync_ip_control_task_scheduler(scheduler: Any) -> None:
    """Включить/выключить и перенастроить интервал фоновой задачи."""
    if scheduler is None:
        return
    try:
        from apscheduler.triggers.interval import IntervalTrigger
    except ImportError:
        logger.warning('[IP_CONTROL] APScheduler недоступен — фоновая задача не настроена')
        return

    settings = await load_ip_control_task_settings()
    job_id = 'ip_control_task'
    job = scheduler.get_job(job_id)
    interval = int(settings.get('interval_min') or DEFAULT_TASK_INTERVAL_MIN)

    if not settings.get('enabled'):
        if job is not None:
            try:
                scheduler.pause_job(job_id)
            except Exception as e:
                logger.warning(f"[IP_CONTROL] pause job: {e}")
        logger.info('[IP_CONTROL] фоновая задача выключена')
        return

    trigger = IntervalTrigger(minutes=interval)
    if job is None:
        scheduler.add_job(
            run_ip_control_task_tick,
            trigger,
            id=job_id,
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        logger.info(f'[IP_CONTROL] фоновая задача добавлена, интервал {interval} мин')
    else:
        try:
            scheduler.resume_job(job_id)
        except Exception:
            pass
        scheduler.reschedule_job(job_id, trigger=trigger)
        logger.info(f'[IP_CONTROL] фоновая задача перенастроена, интервал {interval} мин')
